"""cf_f01 红测三 · 液位密度竞态（race_cf_f01_level）。

事故夹具：两个操作员对同一浮选运行同时记正式密度点。
修复前：两条请求都穿过无闸口/无互斥的写路径 → 双成功、正式册两个点。
修复后：互斥段「液位密度互斥」+ 每运行唯一正式点 + 共事务闸口，
       恰好一人成功，另一人收到明确拒绝，正式册只有一个密度点。

`race_cf_f01_level` 是题面指定的并发入口：每线程独立 SQLite 连接、
Barrier 齐发、真实文件库，返回双方结局与正式点计数。
"""
from __future__ import annotations

import threading
import tempfile
import uuid
from pathlib import Path
from typing import Any

import pytest

from backend import float_seal_flow, float_level
from backend.cf01 import MUTEX_SEGMENT
from backend.db import bootstrap, connect


def _prepare_race_db(path: Path, *, with_proof: bool = True) -> dict[str, Any]:
    """建临时库、冲坯、开浮选运行，并按需出具达线证明。"""
    conn = bootstrap(path)
    batch = f"BLK-RACE-{uuid.uuid4().hex[:8]}"
    conn.execute(
        """
        INSERT INTO cork_blanks(batch_code, forest_lot, grain_count, nominal_mm, status,
          float_sealed, note, created_at, operator, origin_year)
        VALUES (?,?,?,?, '待浮选', 0, 'race', '2026-12-05T11:00:00Z', 'race-setup', 2024)
        """,
        (batch, "竞态林班", 1200, 24.0),
    )
    conn.commit()
    blank_id = conn.execute("SELECT id FROM cork_blanks WHERE batch_code=?", (batch,)).fetchone()["id"]
    run = float_seal_flow.open_float_run(
        conn,
        run_code=f"FR-RACE-{uuid.uuid4().hex[:8]}",
        blank_id=blank_id,
        tank_id=1,
        operator="race-setup",
    )
    proof_code = None
    if with_proof:
        proof = float_level.issue_level_proof(
            conn,
            run_id=run["id"],
            level_mm=1620.0,
            line_mm=1500.0,
            operator="race-setup",
        )
        proof_code = proof["proof_code"]
    conn.close()
    return {"path": path, "run_id": run["id"], "blank_id": blank_id, "proof_code": proof_code}


def _race_worker(path: Path, run_id: int, seal_code: str, operator: str,
                barrier: threading.Barrier, results: list[dict[str, Any]]) -> None:
    barrier.wait()
    conn = connect(path)
    try:
        try:
            item = float_seal_flow.record_formal_density_point(
                conn,
                seal_code=seal_code,
                run_id=run_id,
                measured_rd=232.0,
                density_grade="中档",
                operator=operator,
            )
            results.append({"operator": operator, "ok": True, "seal_id": item["id"],
                            "seal_code": seal_code})
        except Exception as e:  # 竞态输家必须是干净的业务拒绝，而不是进程崩溃
            results.append({
                "operator": operator,
                "ok": False,
                "error_type": type(e).__name__,
                "message": str(e),
                "seal_code": seal_code,
            })
    finally:
        conn.close()


def race_cf_f01_level(
    db_path: str | Path | None = None,
    *,
    with_proof: bool = True,
    operators: tuple[str, str] = ("op-甲", "op-乙"),
) -> dict[str, Any]:
    """并发入口：双员同记同一运行的正式密度点。

    返回：
      path           数据库路径
      successes      成功人数（修复后必须为 1）
      failures       失败人数（修复后必须为 1）
      formal_points  该运行正式密度点数（修复后必须为 1）
      lock_left      互斥段是否残留持锁（必须为 0）
      outcomes       两人各自结局
    """
    if db_path is None:
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        path = Path(tmp.name)
    else:
        path = Path(db_path)

    prep = _prepare_race_db(path, with_proof=with_proof)
    run_id = prep["run_id"]
    suffix = uuid.uuid4().hex[:8]
    results: list[dict[str, Any]] = []
    barrier = threading.Barrier(2)
    threads = [
        threading.Thread(
            target=_race_worker,
            args=(path, run_id, f"FS-RACE-{suffix}-A", operators[0], barrier, results),
            name=f"cf01-race-{operators[0]}",
        ),
        threading.Thread(
            target=_race_worker,
            args=(path, run_id, f"FS-RACE-{suffix}-B", operators[1], barrier, results),
            name=f"cf01-race-{operators[1]}",
        ),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    alive = [t.name for t in threads if t.is_alive()]
    assert not alive, f"竞态线程未结束: {alive}"

    check = connect(path)
    try:
        formal_points = check.execute(
            "SELECT COUNT(*) AS c FROM float_seals WHERE run_id=? AND sealed=1", (run_id,)
        ).fetchone()["c"]
        lock_left = check.execute(
            "SELECT COUNT(*) AS c FROM flow_locks WHERE lock_key=?", (MUTEX_SEGMENT,)
        ).fetchone()["c"]
        all_seals = check.execute(
            "SELECT seal_code, sealed, operator FROM float_seals WHERE run_id=? ORDER BY id",
            (run_id,),
        ).fetchall()
        all_seals = [dict(r) for r in all_seals]
        blank = check.execute(
            "SELECT status, float_sealed FROM cork_blanks WHERE id=?", (prep["blank_id"],)
        ).fetchone()
        blank = dict(blank)
    finally:
        check.close()

    return {
        "path": str(path),
        "run_id": run_id,
        "proof_code": prep["proof_code"],
        "successes": sum(1 for r in results if r.get("ok")),
        "failures": sum(1 for r in results if not r.get("ok")),
        "formal_points": formal_points,
        "lock_left": lock_left,
        "outcomes": results,
        "seals": all_seals,
        "blank": blank,
    }


# ---------------------------------------------------------------------------
# 红测三：双员同记双成功 → 修复后必须一胜一拒、正式册仅一点
# ---------------------------------------------------------------------------


def test_red3_two_operators_race_one_formal_point(tmp_path):
    summary = race_cf_f01_level(tmp_path / "race_cf01.db")
    assert summary["successes"] == 1, summary["outcomes"]
    assert summary["failures"] == 1, summary["outcomes"]
    assert summary["formal_points"] == 1, summary["seals"]
    assert summary["lock_left"] == 0  # 互斥段用完即放
    # 两个操作员都留下了明确结局，输家是业务拒绝而非异常逃逸
    assert len(summary["outcomes"]) == 2
    loser = next(r for r in summary["outcomes"] if not r["ok"])
    assert loser["error_type"] in ("RuleError", "MirageRejected")
    assert summary["blank"]["float_sealed"] == 1
    assert summary["blank"]["status"] == "已封存"


@pytest.mark.parametrize("round_no", range(5))
def test_red3_race_repeated_rounds(tmp_path, round_no):
    """多轮重复压测，调度抖动下不变量始终成立。"""
    summary = race_cf_f01_level(tmp_path / f"race_{round_no}.db")
    assert summary["successes"] == 1, (round_no, summary["outcomes"])
    assert summary["formal_points"] == 1, (round_no, summary["seals"])
    assert summary["lock_left"] == 0


def test_red3_race_without_level_proof_both_blocked(tmp_path):
    """液位未达时双员竞记：谁都不能进正式册（红测一/三交叉不变量）。"""
    summary = race_cf_f01_level(tmp_path / "race_nolevel.db", with_proof=False)
    assert summary["successes"] == 0, summary["outcomes"]
    assert summary["failures"] == 2, summary["outcomes"]
    assert summary["formal_points"] == 0
    assert summary["lock_left"] == 0


def test_race_entry_is_callable_and_returns_contract():
    """题面指定入口名 race_cf_f01_level 可直接调用（默认自建临时库）。"""
    summary = race_cf_f01_level()
    try:
        assert set(("successes", "failures", "formal_points", "outcomes")).issubset(summary)
        assert summary["successes"] + summary["failures"] == 2
    finally:
        Path(summary["path"]).unlink(missing_ok=True)
