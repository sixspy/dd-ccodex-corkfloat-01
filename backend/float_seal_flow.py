"""密度浮选运行与封存（密度封存服务）。

corkfloat-01 写路径（题面二选一，本切口**只保留路径一·共事务**）：
``record_formal_density_point`` / ``finalize_seal`` 在互斥段
「液位密度互斥」内开启 ``BEGIN IMMEDIATE``，把
「液位达线证明校验（或同事务出具证明）」与「正式密度点插入/封存晋级」
放在同一事务提交；未达线或假证明一律回滚，密度正式表回滚到无新点。

路径二（观察袋/分段影子寄存 + 整袋晋升）按题面要求不实现。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend import cf01, float_level, mutex, policy
from backend.policy import audit, sync_blank_float_flag
from backend.rules import RuleError, assert_blank_exists, density_band_ok, float_window_for_grade


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_tanks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM float_tanks ORDER BY tank_code").fetchall()]


def list_runs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            """
            SELECT r.*, t.tank_code, b.batch_code
            FROM float_runs r
            LEFT JOIN float_tanks t ON t.id = r.tank_id
            LEFT JOIN cork_blanks b ON b.id = r.blank_id
            ORDER BY r.id DESC LIMIT 200
            """
        ).fetchall()
    ]


def open_float_run(
    conn: sqlite3.Connection,
    *,
    run_code: str,
    blank_id: int,
    tank_id: int,
    operator: str,
) -> dict[str, Any]:
    blank = conn.execute("SELECT * FROM cork_blanks WHERE id=?", (blank_id,)).fetchone()
    assert_blank_exists(dict(blank) if blank else None)
    if blank["status"] == "作废":
        raise RuleError("冲坯已作废")
    tank = conn.execute("SELECT * FROM float_tanks WHERE id=?", (tank_id,)).fetchone()
    if not tank:
        raise RuleError("浮选槽不存在")
    if tank["status"] != "待机":
        raise RuleError("浮选槽非待机")
    dup = conn.execute("SELECT id FROM float_runs WHERE run_code=?", (run_code,)).fetchone()
    if dup:
        raise RuleError("浮选运行号重复")
    other = conn.execute(
        "SELECT id FROM float_runs WHERE blank_id=? AND status='浮选中'", (blank_id,)
    ).fetchone()
    if other:
        raise RuleError("该冲坯已有浮选运行中")
    conn.execute(
        """
        INSERT INTO float_runs(run_code, blank_id, tank_id, status, started_at)
        VALUES(?, ?, ?, '浮选中', ?)
        """,
        (run_code, blank_id, tank_id, _now()),
    )
    conn.execute("UPDATE float_tanks SET status='占用' WHERE id=?", (tank_id,))
    conn.execute("UPDATE cork_blanks SET status='浮选中' WHERE id=?", (blank_id,))
    conn.commit()
    audit(conn, operator, "float_open", run_code, blank["batch_code"])
    return dict(conn.execute("SELECT * FROM float_runs WHERE run_code=?", (run_code,)).fetchone())


def record_seal_draft(
    conn: sqlite3.Connection,
    *,
    seal_code: str,
    run_id: int,
    measured_rd: float,
    density_grade: str,
    operator: str,
    note: str = "",
) -> dict[str, Any]:
    """登记密度封存**草稿**（sealed=0，尚未进入正式册）。

    草稿是班中测量记录，不构成正式密度点；进入正式册必须走
    ``finalize_seal`` 或 ``record_formal_density_point`` 的液位闸事务。
    """
    run = conn.execute("SELECT * FROM float_runs WHERE id=?", (run_id,)).fetchone()
    if not run:
        raise RuleError("浮选运行不存在")
    lo, hi = float_window_for_grade(density_grade)
    if not (lo <= measured_rd <= hi):
        raise RuleError(f"实测密度不在{density_grade}浮选窗内")
    dup = conn.execute("SELECT id FROM float_seals WHERE seal_code=?", (seal_code,)).fetchone()
    if dup:
        raise RuleError("封存单号重复")
    conn.execute(
        """
        INSERT INTO float_seals(seal_code, run_id, blank_id, measured_rd, density_grade, sealed, operator, note)
        VALUES(?,?,?,?,?,0,?,?)
        """,
        (seal_code, run_id, run["blank_id"], measured_rd, density_grade, operator, note),
    )
    conn.commit()
    audit(conn, operator, "float_seal_draft", seal_code, f"rd={measured_rd}")
    return dict(conn.execute("SELECT * FROM float_seals WHERE seal_code=?", (seal_code,)).fetchone())


def _check_density_against_tank(conn: sqlite3.Connection, run: dict[str, Any], measured_rd: float) -> None:
    tank = conn.execute("SELECT * FROM float_tanks WHERE id=?", (run["tank_id"],)).fetchone()
    if not tank:
        raise RuleError("浮选槽不存在")
    if not density_band_ok(float(measured_rd), float(tank["target_density"]), tol=22.0):
        raise RuleError("封存密度与槽目标偏离过大")


def _commit_formal_seal_tx(
    conn: sqlite3.Connection,
    *,
    seal_code: str,
    run: dict[str, Any],
    measured_rd: float,
    density_grade: str,
    operator: str,
    note: str,
    proof: dict[str, Any],
    seal_id: int | None = None,
) -> int:
    """在已开启的事务内写入正式密度点并推进运行/槽/批次状态（不提交）。"""
    ts = _now()
    if seal_id is None:
        cur = conn.execute(
            """
            INSERT INTO float_seals(seal_code, run_id, blank_id, measured_rd, density_grade,
                                    sealed, sealed_at, operator, note)
            VALUES(?,?,?,?,?,1,?,?,?)
            """,
            (seal_code, run["id"], run["blank_id"], float(measured_rd), density_grade,
             ts, operator, note),
        )
        seal_id = int(cur.lastrowid)
    else:
        conn.execute(
            "UPDATE float_seals SET sealed=1, sealed_at=? WHERE id=?", (ts, seal_id)
        )
    conn.execute(
        "UPDATE float_runs SET status='已封存', ended_at=? WHERE id=?", (ts, run["id"])
    )
    conn.execute(
        "UPDATE float_tanks SET status='待机' WHERE id=?", (run["tank_id"],)
    )
    conn.execute(
        "UPDATE cork_blanks SET status='已封存', float_sealed=1 WHERE id=?",
        (run["blank_id"],),
    )
    audit(
        conn,
        operator,
        "cf01_level_den_commit",
        seal_code,
        f"lock={cf01.MUTEX_SEGMENT} proof={proof['proof_code']} rd={measured_rd}",
        commit=False,
    )
    return seal_id


def _reject_with_red_light(
    conn: sqlite3.Connection,
    exc: Exception,
    *,
    operator: str,
    ref_key: str,
) -> RuleError:
    """事务回滚后，把幻影拒绝按灯码独立落账，并转成业务 RuleError。"""
    if isinstance(exc, cf01.MirageRejected):
        cf01.log_red_light(
            conn,
            light_code=exc.light_code,
            service=exc.service,
            ref_key=exc.ref_key or ref_key,
            actor=operator,
            detail=str(exc),
        )
        return RuleError(str(exc))
    return exc if isinstance(exc, RuleError) else RuleError(str(exc))


def record_formal_density_point(
    conn: sqlite3.Connection,
    *,
    seal_code: str,
    run_id: int,
    measured_rd: float,
    density_grade: str,
    operator: str,
    note: str = "",
    level_mm: float | None = None,
    line_mm: float | None = None,
    proof_code: str | None = None,
) -> dict[str, Any]:
    """corkfloat-01 唯一正式密度写路径（路径一·共事务）。

    - 传 ``level_mm`` 时，达线证明与密度点在**同一事务**内写入：
      未达线/假达线整体回滚，证明与密度点都不留；
    - 不传 ``level_mm`` 时，要求该运行已有有效达线证明（证明先到），
      闸口校验与密度点插入仍在同一事务；
    - 全程持有互斥段「液位密度互斥」，并受「每运行至多一个正式点」
      部分唯一索引兜底，双员竞记恰好一人成功。
    """
    run_row = conn.execute("SELECT * FROM float_runs WHERE id=?", (run_id,)).fetchone()
    if not run_row:
        raise RuleError("浮选运行不存在")
    run = dict(run_row)

    lo, hi = float_window_for_grade(density_grade)
    if not (lo <= float(measured_rd) <= hi):
        raise RuleError(f"实测密度不在{density_grade}浮选窗内")
    _check_density_against_tank(conn, run, measured_rd)

    if conn.execute("SELECT id FROM float_seals WHERE seal_code=?", (seal_code,)).fetchone():
        raise RuleError("封存单号重复")
    if conn.execute(
        "SELECT id FROM float_seals WHERE run_id=? AND sealed=1", (run_id,)
    ).fetchone():
        raise RuleError("该浮选运行已有正式密度点，液位密度互斥段拒绝重复记点")

    # 进入互斥段（抢锁本身是独立已提交事务，保证跨连接互斥）
    mutex.acquire_atomic(
        conn, cf01.MUTEX_SEGMENT, operator, f"{cf01.CUT_ID} 液位密度互斥段"
    )
    seal_id: int | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        if level_mm is not None:
            # 路径一：达线证明与密度点共事务（issue_level_proof commit=False）
            proof = float_level.issue_level_proof(
                conn,
                run_id=run_id,
                level_mm=level_mm,
                line_mm=line_mm,
                operator=operator,
                note=note,
                proof_code=proof_code,
                commit=False,
            )
        else:
            proof = policy.assert_density_recordable(conn, run_id)

        # 事务内二次确认唯一正式点（竞态兜底）
        if conn.execute(
            "SELECT id FROM float_seals WHERE run_id=? AND sealed=1", (run_id,)
        ).fetchone():
            raise RuleError("该浮选运行已有正式密度点，拒绝重复记点")

        seal_id = _commit_formal_seal_tx(
            conn,
            seal_code=seal_code,
            run=run,
            measured_rd=measured_rd,
            density_grade=density_grade,
            operator=operator,
            note=note,
            proof=proof,
        )
        conn.commit()
    except Exception as exc:  # 统一回滚到无新点，再分类落红灯/转业务错误
        conn.rollback()
        raise _reject_with_red_light(conn, exc, operator=operator, ref_key=seal_code) from exc
    finally:
        mutex.release_if_holder(conn, cf01.MUTEX_SEGMENT, operator)

    return dict(conn.execute("SELECT * FROM float_seals WHERE id=?", (seal_id,)).fetchone())


# 语义别名（不同入口可能使用的叫法，指向同一唯一写路径）。
record_density_point = record_formal_density_point
submit_density_point = record_formal_density_point


def finalize_seal(conn: sqlite3.Connection, seal_id: int, operator: str) -> dict[str, Any]:
    """既有草稿封存单晋级正式册：corkfloat-01 起同样过液位闸与互斥段。"""
    row = conn.execute("SELECT * FROM float_seals WHERE id=?", (seal_id,)).fetchone()
    if not row:
        raise RuleError("封存记录不存在")
    seal = dict(row)
    if seal["sealed"]:
        raise RuleError("已封存")
    run_row = conn.execute("SELECT * FROM float_runs WHERE id=?", (seal["run_id"],)).fetchone()
    if not run_row:
        raise RuleError("浮选运行不存在")
    run = dict(run_row)
    if not density_band_ok(
        float(seal["measured_rd"]),
        float(conn.execute("SELECT target_density FROM float_tanks WHERE id=?", (run["tank_id"],)).fetchone()["target_density"]),
        tol=22.0,
    ):
        raise RuleError("封存密度与槽目标偏离过大")
    if conn.execute(
        "SELECT id FROM float_seals WHERE run_id=? AND sealed=1 AND id<>?",
        (seal["run_id"], seal_id),
    ).fetchone():
        raise RuleError("该浮选运行已有正式密度点，禁止重复正式封存")

    mutex.acquire_atomic(
        conn, cf01.MUTEX_SEGMENT, operator, f"{cf01.CUT_ID} 既有封存单液位闸"
    )
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            proof = policy.assert_density_recordable(conn, int(seal["run_id"]))
        except cf01.MirageRejected as exc:
            conn.rollback()
            cf01.log_red_light(
                conn,
                light_code=exc.light_code,
                service=exc.service,
                ref_key=exc.ref_key or seal["seal_code"],
                actor=operator,
                detail=str(exc),
            )
            raise RuleError(str(exc)) from exc

        _commit_formal_seal_tx(
            conn,
            seal_code=seal["seal_code"],
            run=run,
            measured_rd=float(seal["measured_rd"]),
            density_grade=seal["density_grade"],
            operator=operator,
            note=seal.get("note") or "",
            proof=proof,
            seal_id=seal_id,
        )
        conn.commit()
    except RuleError:
        conn.rollback()
        raise
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise RuleError("密度点并发写入冲突（互斥段/唯一约束），请刷新后重试") from exc
    finally:
        mutex.release_if_holder(conn, cf01.MUTEX_SEGMENT, operator)

    sync_blank_float_flag(conn, int(seal["blank_id"]))
    audit(conn, operator, "float_seal_final", seal["seal_code"], seal["density_grade"])
    return dict(conn.execute("SELECT * FROM float_seals WHERE id=?", (seal_id,)).fetchone())


def list_seals(conn: sqlite3.Connection, blank_id: int | None = None) -> list[dict[str, Any]]:
    if blank_id:
        rows = conn.execute(
            "SELECT * FROM float_seals WHERE blank_id=? ORDER BY id DESC", (blank_id,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM float_seals ORDER BY id DESC LIMIT 100").fetchall()
    return [dict(r) for r in rows]
