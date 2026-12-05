"""cf_f01 红测一 · 液位未达却记密度（corkfloat-01 主切口）。

主链路：浮选液位未达线 → 禁记密度点。
选定写路径（唯一）：路径一「共事务」——达线证明校验与正式密度点插入在
同一事务提交；未达线/假证明则回滚，密度正式表无新点。

本文件在实现前运行应当见红（模块/端点/闸口尚不存在）。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import float_seal_flow, float_level, mutex
from backend.cf01 import MUTEX_SEGMENT, MirageRejected
from conftest import login_headers, raw_conn


def _open_run(conn, code: str, blank_id: int = 2, tank_id: int = 1, operator: str = "corker"):
    return float_seal_flow.open_float_run(
        conn,
        run_code=code,
        blank_id=blank_id,
        tank_id=tank_id,
        operator=operator,
    )


def _formal_count(conn, run_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS c FROM float_seals WHERE run_id=? AND sealed=1", (run_id,)
    ).fetchone()["c"]


def _any_seal(conn, seal_code: str):
    return conn.execute("SELECT * FROM float_seals WHERE seal_code=?", (seal_code,)).fetchone()


# ---------------------------------------------------------------------------
# 字面锚点：互斥段键必须是题面原文「液位密度互斥」
# ---------------------------------------------------------------------------


def test_mutex_segment_key_is_literal():
    assert MUTEX_SEGMENT == "液位密度互斥"
    assert mutex.LEVEL_DENSITY_LOCK_KEY == "液位密度互斥"


# ---------------------------------------------------------------------------
# 红测一（服务层）：未达线仍插入正式密度 —— 必须被拒且无残留
# ---------------------------------------------------------------------------


def test_red1_below_line_blocks_formal_density_service(cf01_conn):
    run = _open_run(cf01_conn, "FR-CF01-L1")

    # 没有任何达线证明，直接记正式密度点：必须拒绝
    with pytest.raises(Exception) as ei:
        float_seal_flow.record_formal_density_point(
            cf01_conn,
            seal_code="FS-CF01-L1",
            run_id=run["id"],
            measured_rd=230.0,
            density_grade="中档",
            operator="corker",
        )
    assert "液位" in str(ei.value) or "达线" in str(ei.value)

    # 正式册（sealed=1）无新点，连草稿行都不应由该写路径留下
    assert _formal_count(cf01_conn, run["id"]) == 0
    assert _any_seal(cf01_conn, "FS-CF01-L1") is None
    blank = cf01_conn.execute("SELECT * FROM cork_blanks WHERE id=2").fetchone()
    assert blank["float_sealed"] == 0
    assert blank["status"] == "浮选中"
    tank = cf01_conn.execute("SELECT * FROM float_tanks WHERE id=1").fetchone()
    assert tank["status"] == "占用"  # 开运行已提交，不受密度事务回滚影响
    # 互斥段不得残留持锁
    assert cf01_conn.execute(
        "SELECT COUNT(*) AS c FROM flow_locks WHERE lock_key=?", (MUTEX_SEGMENT,)
    ).fetchone()["c"] == 0


def test_red1_combined_proof_and_point_rolls_back_together(cf01_conn):
    """路径一核心：同一调用内「证明+密度点」共事务，未达线整体回滚。"""
    run = _open_run(cf01_conn, "FR-CF01-L2", blank_id=3, tank_id=3)

    with pytest.raises(Exception) as ei:
        float_seal_flow.record_formal_density_point(
            cf01_conn,
            seal_code="FS-CF01-L2",
            run_id=run["id"],
            measured_rd=300.0,
            density_grade="重档",
            operator="corker",
            level_mm=900.0,
            line_mm=1500.0,  # 900 < 1500 未达线
        )
    assert "未达线" in str(ei.value) or "液位" in str(ei.value)

    # 回滚到「无新点」：证明、采样、密度点全部不存在
    assert _any_seal(cf01_conn, "FS-CF01-L2") is None
    assert cf01_conn.execute(
        "SELECT COUNT(*) AS c FROM float_level_proofs WHERE run_id=?", (run["id"],)
    ).fetchone()["c"] == 0
    assert cf01_conn.execute(
        "SELECT COUNT(*) AS c FROM float_level_samples WHERE run_id=?", (run["id"],)
    ).fetchone()["c"] == 0
    assert _formal_count(cf01_conn, run["id"]) == 0


# ---------------------------------------------------------------------------
# 绿灯主路径：达线证明在先，正式密度点共事务/同闸放行
# ---------------------------------------------------------------------------


def test_green_proof_then_formal_point_commits(cf01_conn):
    run = _open_run(cf01_conn, "FR-CF01-G1")

    proof = float_level.issue_level_proof(
        cf01_conn,
        run_id=run["id"],
        level_mm=1620.0,
        line_mm=1500.0,
        operator="corker",
    )
    assert proof["reached"] == 1
    assert proof["proof_code"]

    point = float_seal_flow.record_formal_density_point(
        cf01_conn,
        seal_code="FS-CF01-G1",
        run_id=run["id"],
        measured_rd=228.0,
        density_grade="中档",
        operator="corker",
    )
    assert point["sealed"] == 1

    seal = _any_seal(cf01_conn, "FS-CF01-G1")
    assert seal["sealed"] == 1
    assert seal["sealed_at"]

    run_row = cf01_conn.execute("SELECT * FROM float_runs WHERE id=?", (run["id"],)).fetchone()
    assert run_row["status"] == "已封存"
    tank = cf01_conn.execute("SELECT * FROM float_tanks WHERE id=1").fetchone()
    assert tank["status"] == "待机"
    blank = cf01_conn.execute("SELECT * FROM cork_blanks WHERE id=2").fetchone()
    assert blank["float_sealed"] == 1
    assert blank["status"] == "已封存"

    # 审计留痕带互斥段名与证明号
    audit = cf01_conn.execute(
        "SELECT * FROM policy_audit WHERE action='cf01_level_den_commit' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert audit is not None
    assert MUTEX_SEGMENT in audit["detail"]
    assert proof["proof_code"] in audit["detail"]

    # 锁已释放
    assert cf01_conn.execute(
        "SELECT COUNT(*) AS c FROM flow_locks WHERE lock_key=?", (MUTEX_SEGMENT,)
    ).fetchone()["c"] == 0


def test_green_combined_call_writes_proof_and_point_atomically(cf01_conn):
    run = _open_run(cf01_conn, "FR-CF01-G2", blank_id=3, tank_id=2)
    point = float_seal_flow.record_formal_density_point(
        cf01_conn,
        seal_code="FS-CF01-G2",
        run_id=run["id"],
        measured_rd=258.0,
        density_grade="中档",
        operator="corker",
        level_mm=1680.0,
        line_mm=1600.0,
    )
    assert point["sealed"] == 1
    proofs = cf01_conn.execute(
        "SELECT * FROM float_level_proofs WHERE run_id=? ORDER BY id", (run["id"],)
    ).fetchall()
    assert len(proofs) == 1
    assert proofs[0]["reached"] == 1
    assert _formal_count(cf01_conn, run["id"]) == 1


# ---------------------------------------------------------------------------
# HTTP 路径：既有草稿→正式封存同样必须过液位闸
# ---------------------------------------------------------------------------


def test_red1_http_finalize_without_level_is_400(cf01_client: TestClient, cf01_path):
    h = login_headers(cf01_client)
    r = cf01_client.post(
        "/api/float/runs",
        headers=h,
        json={"run_code": "FR-CF01-H1", "blank_id": 2, "tank_id": 1},
    )
    assert r.status_code == 200, r.text
    run_id = r.json()["item"]["id"]

    r = cf01_client.post(
        "/api/float/seals",
        headers=h,
        json={
            "seal_code": "FS-CF01-HD",
            "run_id": run_id,
            "measured_rd": 230.0,
            "density_grade": "中档",
        },
    )
    assert r.status_code == 200, r.text
    seal_id = r.json()["item"]["id"]
    assert r.json()["item"]["sealed"] == 0  # 草稿不是正式册

    r = cf01_client.post(f"/api/float/seals/{seal_id}/finalize", headers=h)
    assert r.status_code == 400
    assert "液位" in r.json()["error"] or "达线" in r.json()["error"]

    # 新的唯一写路径端点：无证明直接记正式密度点也被拒
    r = cf01_client.post(
        "/api/float/density-points",
        headers=h,
        json={
            "seal_code": "FS-CF01-HP",
            "run_id": run_id,
            "measured_rd": 231.0,
            "density_grade": "中档",
        },
    )
    assert r.status_code == 400
    assert "液位" in r.json()["error"] or "达线" in r.json()["error"]

    c = raw_conn(cf01_path)
    try:
        assert c.execute("SELECT sealed FROM float_seals WHERE id=?", (seal_id,)).fetchone()["sealed"] == 0
        assert c.execute(
            "SELECT COUNT(*) AS c FROM float_seals WHERE run_id=? AND sealed=1", (run_id,)
        ).fetchone()["c"] == 0
        assert c.execute("SELECT float_sealed FROM cork_blanks WHERE id=2").fetchone()["float_sealed"] == 0
    finally:
        c.close()


def test_http_level_status_gate_flips_after_proof(cf01_client: TestClient):
    h = login_headers(cf01_client)
    r = cf01_client.post(
        "/api/float/runs",
        headers=h,
        json={"run_code": "FR-CF01-H2", "blank_id": 2, "tank_id": 1},
    )
    run_id = r.json()["item"]["id"]

    r = cf01_client.get(f"/api/float/level/status?run_id={run_id}", headers=h)
    assert r.status_code == 200, r.text
    gate = r.json()["data"]["gate"]
    assert gate["recordable"] is False
    assert r.json()["data"]["level_reached"] is False

    # 未达线的证明被拒
    r = cf01_client.post(
        "/api/float/level/proof",
        headers=h,
        json={"run_id": run_id, "level_mm": 800.0, "line_mm": 1500.0},
    )
    assert r.status_code == 400

    # 达线证明到达
    r = cf01_client.post(
        "/api/float/level/proof",
        headers=h,
        json={"run_id": run_id, "level_mm": 1600.0, "line_mm": 1500.0},
    )
    assert r.status_code == 200, r.text
    assert r.json()["item"]["reached"] == 1

    r = cf01_client.get(f"/api/float/level/status?run_id={run_id}", headers=h)
    gate = r.json()["data"]["gate"]
    assert gate["recordable"] is True
    assert gate["proof_code"]


# ---------------------------------------------------------------------------
# 线下禁借总览代记：总览只读，不存在仪表盘代记密度的写路由；只读账号拒写
# ---------------------------------------------------------------------------


def test_overview_is_readonly_and_cannot_proxy_density(cf01_client: TestClient):
    h = login_headers(cf01_client)
    r = cf01_client.get("/api/dashboard", headers=h)
    assert r.status_code == 200
    assert r.json()["ok"] is True

    # 总览/看板命名空间下没有任何密度写入口
    r = cf01_client.post("/api/dashboard/density-points", headers=h, json={})
    assert r.status_code in (404, 405)
    r = cf01_client.post("/api/dashboard/record-density", headers=h, json={})
    assert r.status_code in (404, 405)

    import app as app_module

    dashboard_posts = [
        route.path
        for route in app_module.app.routes
        if getattr(route, "methods", None) and "POST" in route.methods
        and "/dashboard" in route.path
    ]
    assert dashboard_posts == []


def test_viewer_cannot_write_density_point(cf01_client: TestClient):
    h = login_headers(cf01_client, username="viewer", password="float-demo")
    r = cf01_client.post(
        "/api/float/density-points",
        headers=h,
        json={
            "seal_code": "FS-CF01-V",
            "run_id": 1,
            "measured_rd": 220.0,
            "density_grade": "中档",
        },
    )
    assert r.status_code == 401


def test_mirage_rejected_carries_light_code():
    from backend.rules import RuleError

    err = MirageRejected("fake_level_reached", "x", service="float_level", ref_key="LP-1")
    assert isinstance(err, RuleError)  # 经全局 RuleError 处理器返回 400
    assert err.light_code == "fake_level_reached"
    assert err.service == "float_level"
