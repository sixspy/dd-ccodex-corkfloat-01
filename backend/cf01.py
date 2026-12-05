"""corkfloat-01 切口共享内核：编号、互斥段名、三盏红灯码与红灯台账。

架构约定（题面：假达线、假可记点、假曲线闭合要分服务打红）：
- 本模块只放共享常量、异常与落账工具；
- 三种假象的检测逻辑分别属于 ``backend.float_level``（假达线）、
  ``backend.policy``（假可记点）、``backend.level_curve``（假曲线闭合），
  三者各自独立、各自署名，不存在一处补丁统灭三灯的开关。

写路径（题面二选一，本切口选定路径一「共事务」）：
  液位达线证明校验与密度点插入在同一事务提交；未达线/假证明则回滚，
  密度正式表回滚到无新点。观察袋/分段晋升路径不实现。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.rules import RuleError

CUT_ID = "corkfloat-01"

#: 互斥段键，题面指定原文，不得改写。
MUTEX_SEGMENT = "液位密度互斥"

#: 主链路不变量（题面主链路定名）。
MAIN_INVARIANT = "浮选液位未达线禁记密度点"

#: 三盏红灯的灯码。
LIGHT_FAKE_LEVEL = "fake_level_reached"      # 假达线
LIGHT_FAKE_RECORDABLE = "fake_recordable"    # 假可记点
LIGHT_FAKE_CURVE = "fake_curve_closed"       # 假曲线闭合

#: 分服务署名。
SERVICE_LEVEL = "float_level"
SERVICE_GATE = "policy"
SERVICE_CURVE = "level_curve"

LIGHT_META: dict[str, tuple[str, str]] = {
    LIGHT_FAKE_LEVEL: (SERVICE_LEVEL, "假达线：液位证明未达线却报达线，或液位灯/计器处于线下无有效来源"),
    LIGHT_FAKE_RECORDABLE: (SERVICE_GATE, "假可记点：无有效达线证明，策略闸却放过正式密度点"),
    LIGHT_FAKE_CURVE: (SERVICE_CURVE, "假曲线闭合：采样不足或末端未达线却登记曲线闭合"),
}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class MirageRejected(RuleError):
    """幻影检测拒绝：携带灯码与责任服务，便于分服务打红与 HTTP 400。"""

    def __init__(
        self,
        light_code: str,
        message: str,
        *,
        service: str = "",
        ref_key: str = "",
    ) -> None:
        super().__init__(message)
        self.light_code = light_code
        self.service = service or LIGHT_META.get(light_code, ("unknown", ""))[0]
        self.ref_key = ref_key


def log_red_light(
    conn: sqlite3.Connection,
    *,
    light_code: str,
    service: str = "",
    ref_key: str = "",
    actor: str = "",
    detail: str = "",
    commit: bool = True,
) -> dict[str, Any]:
    """把一盏红灯写入 cf01_red_lights（每个服务各自调用，互不替代）。"""
    svc = service or LIGHT_META.get(light_code, ("unknown", ""))[0]
    cur = conn.execute(
        """
        INSERT INTO cf01_red_lights(light_code, service, ref_key, actor, detail, at)
        VALUES (?,?,?,?,?,?)
        """,
        (light_code, svc, ref_key, actor, detail, now_iso()),
    )
    if commit:
        conn.commit()
    row = conn.execute("SELECT * FROM cf01_red_lights WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row) if row else {"id": cur.lastrowid, "light_code": light_code}


def list_red_lights(conn: sqlite3.Connection, limit: int = 200) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM cf01_red_lights ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    ]


def scan_and_log_red_lights(
    conn: sqlite3.Connection,
    *,
    actor: str = "班后复盘",
    findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """班后复盘巡检：聚合三个服务的独立检测结果并逐灯落账。

    同一 (light_code, ref_key) 不重复落账；检测逻辑仍全在各服务内。
    """
    from backend.policy import scan_mirages  # 延迟导入避免模块环

    if findings is None:
        findings = scan_mirages(conn)
    logged: list[dict[str, Any]] = []
    for f in findings:
        code = f.get("light_code", "")
        ref = f.get("ref_key", "")
        exists = conn.execute(
            "SELECT id FROM cf01_red_lights WHERE light_code=? AND ref_key=?",
            (code, ref),
        ).fetchone()
        if exists:
            row = conn.execute("SELECT * FROM cf01_red_lights WHERE id=?", (exists["id"],)).fetchone()
            logged.append(dict(row))
            continue
        logged.append(
            log_red_light(
                conn,
                light_code=code,
                service=f.get("service", ""),
                ref_key=ref,
                actor=actor,
                detail=f.get("message", ""),
            )
        )
    return logged
