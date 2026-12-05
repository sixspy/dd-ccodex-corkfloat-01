"""全局策略：正式/草稿口径与链路校验。

corkfloat-01 起，本模块同时是「液位未达线禁记密度点」的**策略闸服务**：
- ``density_gate_snapshot`` 给出页面/写路径共用的唯一可记判定
  （recordable 只承认 float_level 的有效达线证明）；
- ``assert_density_recordable`` 供密度封存写路径在共事务内调用；
- ``scan_mirages`` 聚合三个独立服务的红灯（假达线/假可记点/假曲线闭合）。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend import cf01, float_level, level_curve
from backend.rules import (
    RuleError,
    assert_aperture_promoted,
    assert_blank_exists,
    assert_float_sealed,
    assert_stack_has_grains,
    assert_steam_closed,
)


def blank_row(conn: sqlite3.Connection, blank_id: int) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM cork_blanks WHERE id=?", (blank_id,)).fetchone()
    return dict(r) if r else None


def latest_float_seal(conn: sqlite3.Connection, blank_id: int) -> dict[str, Any] | None:
    r = conn.execute(
        """
        SELECT * FROM float_seals
        WHERE blank_id=? AND sealed=1
        ORDER BY id DESC LIMIT 1
        """,
        (blank_id,),
    ).fetchone()
    return dict(r) if r else None


def latest_aperture_formal(conn: sqlite3.Connection, blank_id: int) -> dict[str, Any] | None:
    r = conn.execute(
        """
        SELECT * FROM aperture_picks
        WHERE blank_id=? AND mode='正式' AND grade NOT IN ('报废','待返工')
        ORDER BY id DESC LIMIT 1
        """,
        (blank_id,),
    ).fetchone()
    return dict(r) if r else None


def steam_for_blank(conn: sqlite3.Connection, blank_id: int) -> dict[str, Any] | None:
    r = conn.execute(
        """
        SELECT * FROM steam_batches
        WHERE blank_id=? AND closed=1
        ORDER BY id DESC LIMIT 1
        """,
        (blank_id,),
    ).fetchone()
    return dict(r) if r else None


def require_formal_aperture_path(conn: sqlite3.Connection, blank_id: int) -> None:
    blank = blank_row(conn, blank_id)
    assert_blank_exists(blank)
    assert_float_sealed(blank)
    seal = latest_float_seal(conn, blank_id)
    if not seal:
        raise RuleError("无封存浮选记录，禁止正式孔径检选")


def require_steam_entry(conn: sqlite3.Connection, blank_id: int) -> None:
    aperture = latest_aperture_formal(conn, blank_id)
    assert_aperture_promoted(aperture)


def require_stack_entry(conn: sqlite3.Connection, blank_id: int) -> None:
    steam = steam_for_blank(conn, blank_id)
    assert_steam_closed(steam)


def require_ship_from_stack(conn: sqlite3.Connection, stack_id: int, grains: int) -> None:
    stack = conn.execute("SELECT * FROM finish_stacks WHERE id=?", (stack_id,)).fetchone()
    stack_d = dict(stack) if stack else None
    assert_stack_has_grains(stack_d, grains)
    if not stack_d:
        raise RuleError("垛位不存在")
    blank_id = int(stack_d["blank_id"])
    steam = steam_for_blank(conn, blank_id)
    assert_steam_closed(steam)
    aperture = latest_aperture_formal(conn, blank_id)
    assert_aperture_promoted(aperture)


def sync_blank_float_flag(conn: sqlite3.Connection, blank_id: int, *, commit: bool = True) -> None:
    seal = latest_float_seal(conn, blank_id)
    conn.execute(
        "UPDATE cork_blanks SET float_sealed=? WHERE id=?",
        (1 if seal else 0, blank_id),
    )
    if commit:
        conn.commit()


def audit(
    conn: sqlite3.Connection,
    actor: str,
    action: str,
    ref: str,
    detail: str = "",
    *,
    commit: bool = True,
) -> None:
    from datetime import datetime, timezone

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "INSERT INTO policy_audit(actor, action, ref_key, detail, at) VALUES(?,?,?,?,?)",
        (actor, action, ref, detail, ts),
    )
    if commit:
        conn.commit()


# ---------------------------------------------------------------------------
# corkfloat-01 策略闸：液位达线 → 密度点可记的唯一口径
# ---------------------------------------------------------------------------


def density_gate_snapshot(
    conn: sqlite3.Connection,
    *,
    run_id: int | None = None,
    blank_id: int | None = None,
) -> dict[str, Any]:
    """密度点可记状态的唯一权威快照（页面徽章/按钮与写路径共用）。

    返回字段：recordable / level_reached / proof_code / reason / finding。
    recordable 仅在存在**通过假达线检测的有效证明**时为 True；
    若正式密度点已入册却无有效证明，判灯二「假可记点」且 recordable=False。
    """
    snap: dict[str, Any] = {
        "run_id": run_id,
        "recordable": False,
        "level_reached": False,
        "proof_code": None,
        "reason": "",
        "finding": None,
    }
    if run_id is None and blank_id is not None:
        row = conn.execute(
            "SELECT id FROM float_runs WHERE blank_id=? ORDER BY id DESC LIMIT 1",
            (blank_id,),
        ).fetchone()
        run_id = row["id"] if row else None
        snap["run_id"] = run_id
    if run_id is None:
        snap["reason"] = "未指定浮选运行，液位闸无法判定"
        return snap

    proof = float_level.latest_proof(conn, run_id)
    level_finding = float_level.detect_fake_level_reached(conn, run_id=run_id)
    level_reached = bool(
        proof
        and level_finding is None
        and float(proof["level_mm"]) >= float(proof["line_mm"])
    )

    formal = conn.execute(
        "SELECT * FROM float_seals WHERE run_id=? AND sealed=1 ORDER BY id DESC LIMIT 1",
        (run_id,),
    ).fetchone()

    if formal and not level_reached:
        finding = {
            "light_code": cf01.LIGHT_FAKE_RECORDABLE,
            "service": cf01.SERVICE_GATE,
            "ref_key": formal["seal_code"],
            "message": (
                f"正式密度点 {formal['seal_code']} 已入正式册，但该运行无有效液位达线证明；"
                "闸口曾给出假可记判定（假可记点）"
            ),
        }
        snap.update(
            level_reached=False,
            proof_code=proof["proof_code"] if proof else None,
            reason=finding["message"],
            finding=finding,
        )
        return snap

    if level_finding is not None:
        snap.update(
            level_reached=False,
            proof_code=proof["proof_code"] if proof else None,
            reason=level_finding["message"],
            finding={
                "light_code": level_finding["light_code"],
                "service": level_finding["service"],
                "ref_key": level_finding["ref_key"],
                "message": level_finding["message"],
            },
        )
        return snap

    if proof is None:
        snap["reason"] = f"浮选液位未达线：无达线证明，{cf01.MAIN_INVARIANT}"
        return snap

    if not level_reached:
        snap["reason"] = (
            f"浮选液位未达线 {float(proof['level_mm']):g}mm < 线位 "
            f"{float(proof['line_mm']):g}mm，{cf01.MAIN_INVARIANT}"
        )
        return snap

    snap.update(
        recordable=True,
        level_reached=True,
        proof_code=proof["proof_code"],
        reason=(
            f"液位已达线（{float(proof['level_mm']):g}mm ≥ "
            f"{float(proof['line_mm']):g}mm），允许登记正式密度点"
        ),
    )
    return snap


def assert_density_recordable(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    """写路径在共事务内调用的闸口断言；返回有效达线证明。"""
    snap = density_gate_snapshot(conn, run_id=run_id)
    if snap["recordable"]:
        proof = float_level.latest_proof(conn, run_id)
        assert proof is not None
        return proof
    finding = snap["finding"]
    if finding and finding["light_code"] == cf01.LIGHT_FAKE_RECORDABLE:
        raise cf01.MirageRejected(
            cf01.LIGHT_FAKE_RECORDABLE,
            finding["message"],
            service=cf01.SERVICE_GATE,
            ref_key=finding["ref_key"],
        )
    if finding and finding["light_code"] == cf01.LIGHT_FAKE_LEVEL:
        raise cf01.MirageRejected(
            cf01.LIGHT_FAKE_LEVEL,
            finding["message"],
            service=cf01.SERVICE_LEVEL,
            ref_key=finding["ref_key"],
        )
    raise RuleError(snap["reason"] or cf01.MAIN_INVARIANT)


def scan_mirages(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """班后复盘巡检：聚合三个独立服务的红灯 finding（不去重服务边界）。"""
    findings: list[dict[str, Any]] = []
    findings.extend(float_level.scan_fake_levels(conn))
    findings.extend(level_curve.scan_fake_curves(conn))

    for row in conn.execute(
        "SELECT DISTINCT run_id FROM float_seals WHERE sealed=1"
    ).fetchall():
        snap = density_gate_snapshot(conn, run_id=row["run_id"])
        if snap["finding"] and snap["finding"]["light_code"] == cf01.LIGHT_FAKE_RECORDABLE:
            findings.append(snap["finding"])
    return findings