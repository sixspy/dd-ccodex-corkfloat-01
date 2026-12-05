"""液位曲线服务（corkfloat-01）。

负责液位曲线采样序列与闭合登记，并独立打第三盏红灯「假曲线闭合」：
已登记 closed=1 的曲线必须满足——至少 3 个有效采样、登记点数与实际一致、
末端值达到槽位达线线位、末端值与最后采样一致。

与 ``backend.float_level``（假达线）、``backend.policy``（假可记点）
互不替代：三个服务各自检测、各自署名灯码。
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from backend import cf01, float_level
from backend.rules import RuleError

#: 闭合一条液位曲线所需的最少采样点数。
MIN_CURVE_POINTS = 3


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def add_curve_point(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    level_mm: float,
    seq: int | None = None,
    sampled_at: str | None = None,
    operator: str = "",
    note: str = "",
    commit: bool = True,
) -> dict[str, Any]:
    """追加曲线点（写入液位采样表，来源标记 curve）。"""
    row = float_level.add_sample(
        conn,
        run_id=run_id,
        level_mm=level_mm,
        seq=seq,
        source="curve",
        operator=operator,
        note=note,
        commit=False,
    )
    if sampled_at:
        conn.execute("UPDATE float_level_samples SET sampled_at=? WHERE id=?", (sampled_at, row["id"]))
    if commit:
        conn.commit()
    return row


def curve_points(conn: sqlite3.Connection, run_id: int) -> list[dict[str, Any]]:
    return float_level.samples_for_run(conn, run_id)


def _curve_problems(conn: sqlite3.Connection, curve: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    if int(curve.get("closed") or 0) != 1:
        return problems  # 未闭合的曲线不参与假闭合判定

    points = curve_points(conn, int(curve["run_id"]))
    if len(points) < MIN_CURVE_POINTS:
        problems.append(
            f"曲线仅有 {len(points)} 个采样点，不足 {MIN_CURVE_POINTS} 点即登记闭合（假曲线闭合）"
        )
    if int(curve.get("point_count") or 0) != len(points):
        problems.append(
            f"闭合登记点数 {curve.get('point_count')} 与实际采样 {len(points)} 不一致（假曲线闭合）"
        )

    line = float(curve.get("line_mm") or 0.0)
    if line <= 0:
        run = conn.execute(
            "SELECT tank_id FROM float_runs WHERE id=?", (curve["run_id"],)
        ).fetchone()
        line = float_level.line_for_tank(conn, run["tank_id"]) if run else float_level.DEFAULT_LINE_MM

    end_mm = float(curve.get("end_mm") or 0.0)
    if end_mm < line - 1e-6:
        problems.append(f"曲线末端 {end_mm:g}mm 未达线 {line:g}mm 却登记闭合（假曲线闭合）")
    if points and abs(float(points[-1]["level_mm"]) - end_mm) > 1e-6:
        problems.append("曲线闭合末端值与最后一个采样不一致（假曲线闭合）")
    return problems


def detect_fake_curve_closed(
    conn: sqlite3.Connection,
    *,
    curve_id: int | None = None,
    curve_code: str | None = None,
) -> dict[str, Any] | None:
    """判定单条曲线是否为假闭合；返回红灯 finding 或 None。"""
    row = None
    if curve_id is not None:
        row = conn.execute("SELECT * FROM float_level_curves WHERE id=?", (curve_id,)).fetchone()
    elif curve_code is not None:
        row = conn.execute(
            "SELECT * FROM float_level_curves WHERE curve_code=?", (curve_code,)
        ).fetchone()
    if row is None:
        return None
    curve = dict(row)
    problems = _curve_problems(conn, curve)
    if not problems:
        return None
    return {
        "light_code": cf01.LIGHT_FAKE_CURVE,
        "service": cf01.SERVICE_CURVE,
        "ref_key": curve["curve_code"],
        "message": "；".join(problems),
    }


def scan_fake_curves(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """全量扫描已闭合曲线，返回全部假曲线闭合 finding。"""
    findings: list[dict[str, Any]] = []
    for row in conn.execute(
        "SELECT * FROM float_level_curves WHERE closed=1 ORDER BY id"
    ).fetchall():
        finding = detect_fake_curve_closed(conn, curve_id=row["id"])
        if finding:
            findings.append(finding)
    return findings


def assert_curve_closed_genuine(conn: sqlite3.Connection, curve_code: str) -> dict[str, Any]:
    """曲线侧严格闸：假闭合抛 MirageRejected。"""
    finding = detect_fake_curve_closed(conn, curve_code=curve_code)
    if finding is not None:
        raise cf01.MirageRejected(
            cf01.LIGHT_FAKE_CURVE,
            finding["message"],
            service=cf01.SERVICE_CURVE,
            ref_key=finding["ref_key"],
        )
    row = conn.execute(
        "SELECT * FROM float_level_curves WHERE curve_code=?", (curve_code,)
    ).fetchone()
    return dict(row) if row else {}


def close_curve(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    curve_code: str | None = None,
    closed_by: str = "",
    note: str = "",
    commit: bool = True,
) -> dict[str, Any]:
    """按真实采样闭合液位曲线；不满足闭合条件直接 RuleError。"""
    run = conn.execute("SELECT * FROM float_runs WHERE id=?", (run_id,)).fetchone()
    if not run:
        raise RuleError("浮选运行不存在")
    run = dict(run)
    points = curve_points(conn, run_id)
    line = float_level.line_for_tank(conn, run["tank_id"])

    if len(points) < MIN_CURVE_POINTS:
        raise RuleError(f"液位曲线采样不足 {MIN_CURVE_POINTS} 点，禁止闭合（当前 {len(points)} 点）")
    end_mm = float(points[-1]["level_mm"])
    if end_mm < line - 1e-6:
        raise RuleError(f"液位曲线末端 {end_mm:g}mm 未达线 {line:g}mm，禁止闭合")

    code = curve_code or f"LC-R{run_id}-{uuid.uuid4().hex[:10]}"
    if conn.execute("SELECT id FROM float_level_curves WHERE curve_code=?", (code,)).fetchone():
        raise RuleError("液位曲线号重复")

    cur = conn.execute(
        """
        INSERT INTO float_level_curves
          (curve_code, run_id, point_count, start_mm, end_mm, line_mm, closed,
           closed_at, closed_by, note)
        VALUES (?,?,?,?,?,?,1,?,?,?)
        """,
        (
            code, run_id, len(points), float(points[0]["level_mm"]), end_mm, line,
            _now(), closed_by, note,
        ),
    )
    if commit:
        conn.commit()
    curve = dict(conn.execute("SELECT * FROM float_level_curves WHERE id=?", (cur.lastrowid,)).fetchone())

    finding = detect_fake_curve_closed(conn, curve_code=code)
    if finding is not None:
        if commit:
            conn.rollback()
            cf01.log_red_light(
                conn,
                light_code=cf01.LIGHT_FAKE_CURVE,
                service=cf01.SERVICE_CURVE,
                ref_key=code,
                actor=closed_by,
                detail=finding["message"],
            )
        raise cf01.MirageRejected(
            cf01.LIGHT_FAKE_CURVE, finding["message"],
            service=cf01.SERVICE_CURVE, ref_key=code,
        )
    return curve
