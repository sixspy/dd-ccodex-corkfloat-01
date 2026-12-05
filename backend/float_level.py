"""浮选液位服务（corkfloat-01）。

职责：
- 液位采样（float_level_samples）与槽位达线线位（float_tanks.level_line_mm）；
- 出具「液位达线证明」（float_level_proofs）——密度点入正式册的前置凭证；
- 灯一「假达线」独立检测：矛盾达线标记、线下计器来源、无采样证据。

主链路不变量：**浮选液位未达线禁记密度点**。
本服务只做液位侧事实与红灯，密度写路径在 ``backend.float_seal_flow``
的「液位密度互斥」段内调用 ``policy.assert_density_recordable``。
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from backend import cf01
from backend.rules import RuleError

#: 无槽位线位配置时的兜底达线高度（mm）。
DEFAULT_LINE_MM = 1500.0

#: 视为「在线计器」的来源；这些来源必须带 lamp_on=1 的灯态证据。
LIVE_SOURCES = ("level_gauge", "gauge", "level_device", "device", "live")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM float_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        raise RuleError("浮选运行不存在")
    return dict(row)


def line_for_tank(conn: sqlite3.Connection, tank_id: int) -> float:
    """槽位达线线位（mm）；旧库无该列时回退默认值。"""
    try:
        row = conn.execute(
            "SELECT level_line_mm FROM float_tanks WHERE id=?", (tank_id,)
        ).fetchone()
        if row and row["level_line_mm"] is not None:
            return float(row["level_line_mm"])
    except sqlite3.OperationalError:
        pass
    return DEFAULT_LINE_MM


def add_sample(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    level_mm: float,
    seq: int | None = None,
    source: str = "manual",
    operator: str = "",
    note: str = "",
    commit: bool = True,
) -> dict[str, Any]:
    """追加一条液位采样（曲线点同源）。"""
    get_run(conn, run_id)
    if seq is None:
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM float_level_samples WHERE run_id=?",
            (run_id,),
        ).fetchone()["s"]
    cur = conn.execute(
        """
        INSERT INTO float_level_samples(run_id, seq, level_mm, source, sampled_at, operator, note)
        VALUES (?,?,?,?,?,?,?)
        """,
        (run_id, int(seq), float(level_mm), source, _now(), operator, note),
    )
    if commit:
        conn.commit()
    row = conn.execute("SELECT * FROM float_level_samples WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


# 语义别名（页面/巡检可能使用的叫法）。
record_level_reading = add_sample


def samples_for_run(conn: sqlite3.Connection, run_id: int) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM float_level_samples WHERE run_id=? ORDER BY seq, id", (run_id,)
        ).fetchall()
    ]


def latest_proof(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM float_level_proofs WHERE run_id=? AND valid=1 ORDER BY id DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    return dict(row) if row else None


def _proof_code(run_id: int) -> str:
    return f"LP-R{run_id}-{uuid.uuid4().hex[:10]}"


def _level_finding_for_proof(conn: sqlite3.Connection, proof: dict[str, Any]) -> dict[str, Any] | None:
    """灯一检测：对单条达线证明做独立幻影判定。"""
    code = proof.get("proof_code") or ""
    reasons: list[str] = []
    try:
        level = float(proof["level_mm"])
        line = float(proof["line_mm"])
    except (KeyError, TypeError, ValueError):
        return {
            "light_code": cf01.LIGHT_FAKE_LEVEL,
            "service": cf01.SERVICE_LEVEL,
            "ref_key": code,
            "message": "达线证明缺少有效的液位/线位数值（假达线）",
        }

    if int(proof.get("reached") or 0) == 1 and level < line - 1e-6:
        reasons.append(f"达线标记为真，但液位 {level:g}mm 低于线位 {line:g}mm（假达线）")

    source = proof.get("source") or "manual"
    if source in LIVE_SOURCES and not int(proof.get("lamp_on") or 0):
        reasons.append("液位计/液位灯处于线下，达线证明无有效在线来源（假达线）")

    if int(proof.get("evidence_count") or 0) <= 0:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM float_level_samples WHERE run_id=?",
            (proof.get("run_id"),),
        ).fetchone()["c"]
        if n <= 0:
            reasons.append("达线证明没有任何液位采样证据（假达线）")

    if reasons:
        return {
            "light_code": cf01.LIGHT_FAKE_LEVEL,
            "service": cf01.SERVICE_LEVEL,
            "ref_key": code,
            "message": "；".join(reasons),
        }
    return None


def detect_fake_level_reached(
    conn: sqlite3.Connection,
    *,
    run_id: int | None = None,
    proof: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """返回单条假达线红灯 finding（无则 None）。

    传入 ``proof`` 直接判定该证明；否则取该运行最新有效证明。
    无证明属于「未达线」普通拒绝，不是幻影，返回 None。
    """
    if proof is not None:
        return _level_finding_for_proof(conn, proof)
    if run_id is not None:
        latest = latest_proof(conn, run_id)
        if latest is None:
            return None
        return _level_finding_for_proof(conn, latest)
    return None


def scan_fake_levels(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """全量扫描所有达线证明，返回全部假达线 finding（分服务打红用）。"""
    findings: list[dict[str, Any]] = []
    for row in conn.execute("SELECT * FROM float_level_proofs ORDER BY id").fetchall():
        finding = _level_finding_for_proof(conn, dict(row))
        if finding:
            findings.append(finding)
    return findings


def assert_level_reached(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    """液位侧严格闸：返回有效达线证明；未达线抛 RuleError，假证明抛 MirageRejected。

    只读判定，不在此提交，便于调用方把它放进密度写入的同一事务。
    """
    proof = latest_proof(conn, run_id)
    if proof is None:
        raise RuleError(f"浮选液位未达线：无有效达线证明，{cf01.MAIN_INVARIANT}")
    finding = detect_fake_level_reached(conn, run_id=run_id)
    if finding is not None:
        raise cf01.MirageRejected(
            cf01.LIGHT_FAKE_LEVEL,
            finding["message"],
            service=cf01.SERVICE_LEVEL,
            ref_key=finding["ref_key"],
        )
    if float(proof["level_mm"]) < float(proof["line_mm"]):
        raise RuleError(f"浮选液位未达线，{cf01.MAIN_INVARIANT}")
    return proof


def issue_level_proof(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    level_mm: float,
    line_mm: float | None = None,
    source: str = "manual",
    operator: str = "corker",
    note: str = "",
    proof_code: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """记录一次液位读数并出具达线证明。

    - 液位低于线位：抛 RuleError（不出证明、不写采样之外的任何凭证）；
    - 在线来源但灯态线下：抛 MirageRejected（假达线）；
    - ``commit=False`` 时采样与证明留在调用方事务内，供共事务写密度点。
    """
    run = get_run(conn, run_id)
    line = float(line_mm) if line_mm is not None else line_for_tank(conn, run["tank_id"])
    level = float(level_mm)

    if level < line - 1e-9:
        raise RuleError(
            f"浮选液位 {level:g}mm 未达线 {line:g}mm，禁止出具达线证明（{cf01.MAIN_INVARIANT}）"
        )

    lamp_on = 1 if source in LIVE_SOURCES else 0
    if source in LIVE_SOURCES and not lamp_on:
        raise cf01.MirageRejected(
            cf01.LIGHT_FAKE_LEVEL,
            "液位计/液位灯线下，来源不可信，禁止出具达线证明",
            service=cf01.SERVICE_LEVEL,
            ref_key=f"run-{run_id}",
        )

    code = proof_code or _proof_code(run_id)
    if conn.execute("SELECT id FROM float_level_proofs WHERE proof_code=?", (code,)).fetchone():
        raise RuleError("达线证明号重复")

    add_sample(
        conn,
        run_id=run_id,
        level_mm=level,
        source=source,
        operator=operator,
        note=note,
        commit=commit,
    )
    evidence = conn.execute(
        "SELECT COUNT(*) AS c FROM float_level_samples WHERE run_id=?", (run_id,)
    ).fetchone()["c"]
    cur = conn.execute(
        """
        INSERT INTO float_level_proofs
          (proof_code, run_id, tank_id, level_mm, line_mm, reached, source, lamp_on,
           evidence_count, valid, issued_by, issued_at, note)
        VALUES (?,?,?,?,?,1,?,?,?,1,?,?,?)
        """,
        (code, run_id, run["tank_id"], level, line, source, lamp_on, int(evidence),
         operator, _now(), note),
    )
    if commit:
        conn.commit()
    proof = dict(conn.execute("SELECT * FROM float_level_proofs WHERE id=?", (cur.lastrowid,)).fetchone())

    finding = _level_finding_for_proof(conn, proof)
    if finding is not None:
        if commit:
            conn.rollback()
            cf01.log_red_light(
                conn,
                light_code=cf01.LIGHT_FAKE_LEVEL,
                service=cf01.SERVICE_LEVEL,
                ref_key=code,
                actor=operator,
                detail=finding["message"],
            )
        raise cf01.MirageRejected(
            cf01.LIGHT_FAKE_LEVEL, finding["message"],
            service=cf01.SERVICE_LEVEL, ref_key=code,
        )
    return proof


def level_status(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    """浮选页液位面板所需的完整事实（闸口判定由 policy 另行装配）。"""
    run = get_run(conn, run_id)
    tank_row = conn.execute("SELECT * FROM float_tanks WHERE id=?", (run["tank_id"],)).fetchone()
    tank = dict(tank_row) if tank_row else None
    line = line_for_tank(conn, run["tank_id"])
    samples = samples_for_run(conn, run_id)
    latest_sample = samples[-1] if samples else None
    proof = latest_proof(conn, run_id)
    finding = detect_fake_level_reached(conn, run_id=run_id)
    curve_row = conn.execute(
        "SELECT * FROM float_level_curves WHERE run_id=? ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()
    curve = dict(curve_row) if curve_row else None

    level_mm = latest_sample["level_mm"] if latest_sample else (proof["level_mm"] if proof else None)
    level_reached = bool(level_mm is not None and float(level_mm) >= line)
    lamp_on = bool(proof and int(proof.get("lamp_on") or 0))

    return {
        "run": run,
        "tank": tank,
        "line_mm": line,
        "level_mm": level_mm,
        "level_reached": level_reached,
        "lamp_on": 1 if lamp_on else 0,
        "lamp_state": "在线" if lamp_on else "线下（人工读数作证）",
        "proof": proof,
        "level_finding": finding,
        "samples": samples,
        "curve": curve,
    }
