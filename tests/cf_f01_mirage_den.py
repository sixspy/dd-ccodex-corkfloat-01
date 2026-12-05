"""cf_f01 红测二 · 幻影密度（mirage）。

三类假象必须由三个独立服务分别打红，不准一处补丁灭三灯：
  1. 假达线   → backend.float_level（浮选液位服务）      light=fake_level_reached
  2. 假可记点 → backend.policy（策略闸服务）             light=fake_recordable
  3. 假曲线闭合 → backend.level_curve（液位曲线服务）     light=fake_curve_closed

另含红测二的页面侧：浮选页 float_lane.js 必须以闸口 recordable 驱动可记状态，
不得把「未达线」显示成「可记」。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend import float_seal_flow, float_level, level_curve, policy, cf01
from backend.cf01 import LIGHT_FAKE_CURVE, LIGHT_FAKE_LEVEL, LIGHT_FAKE_RECORDABLE, MirageRejected
from conftest import login_headers


def _run(conn, code: str, blank_id: int = 2, tank_id: int = 1):
    return float_seal_flow.open_float_run(
        conn, run_code=code, blank_id=blank_id, tank_id=tank_id, operator="corker"
    )


def _forge_level_proof(conn, *, run_id: int, proof_code: str, level_mm: float, line_mm: float,
                       source: str = "manual", lamp_on: int = 0, reached: int = 1,
                       evidence_count: int = 0) -> dict:
    conn.execute(
        """
        INSERT INTO float_level_proofs
          (proof_code, run_id, tank_id, level_mm, line_mm, reached, source, lamp_on,
           evidence_count, valid, issued_by, issued_at, note)
        VALUES (?,?,?,?,?,?,?,?,?,1,'forger','2026-12-05T10:00:00Z','事故夹具')
        """,
        (proof_code, run_id, 1, level_mm, line_mm, reached, source, lamp_on, evidence_count),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM float_level_proofs WHERE proof_code=?", (proof_code,)).fetchone())


def _forge_formal_seal_without_proof(conn, *, run_id: int, blank_id: int, seal_code: str,
                                     measured_rd: float = 230.0) -> dict:
    """事故夹具本体：液位未达，密度点却进了正式册。"""
    conn.execute(
        """
        INSERT INTO float_seals
          (seal_code, run_id, blank_id, measured_rd, density_grade, sealed, sealed_at,
           operator, note)
        VALUES (?,?,?,?,?,1,'2026-12-05T10:05:00Z','ghost','液位未达却记密度')
        """,
        (seal_code, run_id, blank_id, measured_rd, "中档"),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM float_seals WHERE seal_code=?", (seal_code,)).fetchone())


def _forge_curve(conn, *, run_id: int, curve_code: str, point_count: int, end_mm: float,
                 line_mm: float = 1500.0, closed: int = 1) -> dict:
    conn.execute(
        """
        INSERT INTO float_level_curves
          (curve_code, run_id, point_count, start_mm, end_mm, line_mm, closed,
           closed_at, closed_by, note)
        VALUES (?,?,?,?,?,?,?, '2026-12-05T10:10:00Z', 'ghost', '假曲线闭合夹具')
        """,
        (curve_code, run_id, point_count, 100.0, end_mm, line_mm, closed),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM float_level_curves WHERE curve_code=?", (curve_code,)).fetchone())


# ---------------------------------------------------------------------------
# 灯一：假达线 —— 浮选液位服务独立打红
# ---------------------------------------------------------------------------


def test_light1_fake_reached_contradiction_flagged_by_level_service(cf01_conn):
    run = _run(cf01_conn, "FR-MG-L1")
    _forge_level_proof(
        cf01_conn, proof_code="LP-FAKE-1", run_id=run["id"],
        level_mm=120.0, line_mm=1500.0,  # 标记达线，实际远低于线
    )

    finding = float_level.detect_fake_level_reached(cf01_conn, run_id=run["id"])
    assert finding is not None
    assert finding["light_code"] == LIGHT_FAKE_LEVEL
    assert finding["service"] == "float_level"
    assert "LP-FAKE-1" in finding["ref_key"]

    with pytest.raises(MirageRejected) as ei:
        float_level.assert_level_reached(cf01_conn, run["id"])
    assert ei.value.light_code == LIGHT_FAKE_LEVEL

    # 写路径遇到假证明必须拒写，且该服务把红灯落账
    with pytest.raises(Exception):
        float_seal_flow.record_formal_density_point(
            cf01_conn, seal_code="FS-MG-L1", run_id=run["id"],
            measured_rd=230.0, density_grade="中档", operator="corker",
        )
    red = cf01_conn.execute(
        "SELECT * FROM cf01_red_lights WHERE light_code=?", (LIGHT_FAKE_LEVEL,)
    ).fetchall()
    assert len(red) >= 1
    assert red[0]["service"] == "float_level"
    assert cf01_conn.execute(
        "SELECT COUNT(*) AS c FROM float_seals WHERE seal_code='FS-MG-L1'"
    ).fetchone()["c"] == 0


def test_light1_fake_reached_offline_gauge_source_flagged(cf01_conn):
    run = _run(cf01_conn, "FR-MG-L2")
    _forge_level_proof(
        cf01_conn, proof_code="LP-FAKE-2", run_id=run["id"],
        level_mm=1700.0, line_mm=1500.0, source="level_gauge", lamp_on=0,
    )
    finding = float_level.detect_fake_level_reached(cf01_conn, run_id=run["id"])
    assert finding is not None
    assert finding["light_code"] == LIGHT_FAKE_LEVEL


# ---------------------------------------------------------------------------
# 灯二：假可记点 —— 策略闸服务独立打红（红测二后端口径）
# ---------------------------------------------------------------------------


def test_light2_fake_recordable_flagged_by_policy_gate(cf01_conn):
    run = _run(cf01_conn, "FR-MG-G1")
    # 事故夹具：正式密度点已在正式册，但没有任何达线证明
    _forge_formal_seal_without_proof(
        cf01_conn, run_id=run["id"], blank_id=2, seal_code="FS-MG-INCIDENT",
    )

    snap = policy.density_gate_snapshot(cf01_conn, run_id=run["id"])
    assert snap["recordable"] is False
    assert snap["level_reached"] is False
    assert snap["finding"] is not None
    assert snap["finding"]["light_code"] == LIGHT_FAKE_RECORDABLE
    assert snap["finding"]["service"] == "policy"
    assert snap["finding"]["ref_key"] == "FS-MG-INCIDENT"

    with pytest.raises(MirageRejected) as ei:
        policy.assert_density_recordable(cf01_conn, run["id"])
    assert ei.value.light_code == LIGHT_FAKE_RECORDABLE

    # 此时即使再走既有草稿→正式化，闸口也拒绝
    draft = float_seal_flow.record_seal_draft(
        cf01_conn, seal_code="FS-MG-G2D", run_id=run["id"],
        measured_rd=231.0, density_grade="中档", operator="corker",
    )
    with pytest.raises(Exception):
        float_seal_flow.finalize_seal(cf01_conn, draft["id"], "corker")
    assert cf01_conn.execute(
        "SELECT sealed FROM float_seals WHERE id=?", (draft["id"],)
    ).fetchone()["sealed"] == 0


def test_light2_http_status_reports_not_recordable(cf01_client: TestClient, cf01_path):
    from conftest import raw_conn

    h = login_headers(cf01_client)
    r = cf01_client.post(
        "/api/float/runs", headers=h,
        json={"run_code": "FR-MG-GH", "blank_id": 2, "tank_id": 1},
    )
    run_id = r.json()["item"]["id"]
    c = raw_conn(cf01_path)
    try:
        _forge_formal_seal_without_proof(
            c, run_id=run_id, blank_id=2, seal_code="FS-MG-HTTP",
        )
    finally:
        c.close()

    r = cf01_client.get(f"/api/float/level/status?run_id={run_id}", headers=h)
    assert r.status_code == 200, r.text
    gate = r.json()["data"]["gate"]
    assert gate["recordable"] is False
    assert gate["finding"]["light_code"] == LIGHT_FAKE_RECORDABLE


# ---------------------------------------------------------------------------
# 灯三：假曲线闭合 —— 液位曲线服务独立打红
# ---------------------------------------------------------------------------


def test_light3_fake_curve_closure_flagged_by_curve_service(cf01_conn):
    run = _run(cf01_conn, "FR-MG-C1")
    _forge_curve(
        cf01_conn, run_id=run["id"], curve_code="LC-FAKE-1",
        point_count=1, end_mm=200.0, line_mm=1500.0,
    )
    finding = level_curve.detect_fake_curve_closed(cf01_conn, curve_code="LC-FAKE-1")
    assert finding is not None
    assert finding["light_code"] == LIGHT_FAKE_CURVE
    assert finding["service"] == "level_curve"

    with pytest.raises(MirageRejected) as ei:
        level_curve.assert_curve_closed_genuine(cf01_conn, curve_code="LC-FAKE-1")
    assert ei.value.light_code == LIGHT_FAKE_CURVE


def test_light3_genuine_curve_closes_and_passes(cf01_conn):
    run = _run(cf01_conn, "FR-MG-C2", blank_id=3, tank_id=2)
    for seq, mm in enumerate((1100.0, 1350.0, 1520.0, 1600.0), start=1):
        level_curve.add_curve_point(
            cf01_conn, run_id=run["id"], level_mm=mm, seq=seq, operator="corker",
        )
    curve = level_curve.close_curve(
        cf01_conn, run_id=run["id"], curve_code="LC-OK-1", closed_by="corker",
    )
    assert curve["closed"] == 1
    assert curve["point_count"] == 4
    assert level_curve.detect_fake_curve_closed(cf01_conn, curve_code="LC-OK-1") is None

    # 样本不足不允许闭合
    run2 = _run(cf01_conn, "FR-MG-C3", blank_id=2, tank_id=1)
    level_curve.add_curve_point(cf01_conn, run_id=run2["id"], level_mm=1600.0, seq=1)
    with pytest.raises(Exception):
        level_curve.close_curve(cf01_conn, run_id=run2["id"], curve_code="LC-TOO-EARLY")


# ---------------------------------------------------------------------------
# 三灯分立：一次巡检三盏红，修掉一盏不影响另外两盏
# ---------------------------------------------------------------------------


def test_three_red_lights_are_separate_and_independent(cf01_conn):
    from backend import blank_flow

    run_level = _run(cf01_conn, "FR-MG-X1", blank_id=2, tank_id=1)
    _forge_level_proof(
        cf01_conn, proof_code="LP-X", run_id=run_level["id"],
        level_mm=50.0, line_mm=1500.0,
    )
    run_gate = _run(cf01_conn, "FR-MG-X2", blank_id=3, tank_id=2)
    _forge_formal_seal_without_proof(
        cf01_conn, run_id=run_gate["id"], blank_id=3, seal_code="FS-X-GATE",
    )
    new_blank = blank_flow.register_blank(
        cf01_conn, batch_code="BLK-MG-X3", forest_lot="混交实验段",
        grain_count=900, nominal_mm=22.0, operator="corker",
    )
    run_curve = _run(cf01_conn, "FR-MG-X3", blank_id=new_blank["id"], tank_id=3)
    _forge_curve(
        cf01_conn, run_id=run_curve["id"], curve_code="LC-X",
        point_count=0, end_mm=0.0,
    )

    findings = policy.scan_mirages(cf01_conn)
    codes = {f["light_code"] for f in findings}
    assert {LIGHT_FAKE_LEVEL, LIGHT_FAKE_RECORDABLE, LIGHT_FAKE_CURVE} <= codes
    services = {f["service"] for f in findings if f["light_code"] in
                (LIGHT_FAKE_LEVEL, LIGHT_FAKE_RECORDABLE, LIGHT_FAKE_CURVE)}
    assert services == {"float_level", "policy", "level_curve"}

    # 巡检落账：三盏灯各一行、服务各自署名
    logged = cf01.scan_and_log_red_lights(cf01_conn, actor="班后复盘")
    logged_codes = {r["light_code"] for r in logged}
    assert {LIGHT_FAKE_LEVEL, LIGHT_FAKE_RECORDABLE, LIGHT_FAKE_CURVE} <= logged_codes
    rows = cf01.list_red_lights(cf01_conn)
    by_code = {r["light_code"]: r for r in rows}
    assert by_code[LIGHT_FAKE_LEVEL]["service"] == "float_level"
    assert by_code[LIGHT_FAKE_RECORDABLE]["service"] == "policy"
    assert by_code[LIGHT_FAKE_CURVE]["service"] == "level_curve"

    # 只修曲线这一盏（删除假闭合行）：另外两盏依然红 —— 一处补丁灭不了三灯
    cf01_conn.execute("DELETE FROM float_level_curves WHERE curve_code='LC-X'")
    cf01_conn.commit()
    remaining = {f["light_code"] for f in policy.scan_mirages(cf01_conn)}
    assert LIGHT_FAKE_CURVE not in remaining
    assert LIGHT_FAKE_LEVEL in remaining
    assert LIGHT_FAKE_RECORDABLE in remaining


# ---------------------------------------------------------------------------
# 红测二 · 页面侧：浮选页把未达显示成可记 —— 必须由闸口驱动
# ---------------------------------------------------------------------------


def test_red2_float_page_gates_record_button_on_level_status(cf01_client: TestClient):
    # 浮选页文件存在且由首页加载
    r = cf01_client.get("/")
    assert r.status_code == 200
    html = r.text
    assert "/static/js/views/float_lane.js" in html

    r = cf01_client.get("/static/js/views/float_lane.js")
    assert r.status_code == 200
    page = r.text
    # 页面必须拉取液位闸口状态
    assert "/api/float/level/status" in page
    # 记密度点按钮的禁用条件必须包含闸口 recordable（未达线时 disabled=true）
    assert "gate.recordable" in page
    assert ":disabled" in page
    # 页面必须显式呈现未达线口径，而不是无条件“可记”
    assert "未达线" in page
    assert "液位" in page

    # 密度页同样接入液位闸
    r2 = cf01_client.get("/static/js/views/float_seal.js")
    assert r2.status_code == 200
    assert "/api/float/level/status" in r2.text or "levelStatus" in r2.text


def test_red2_page_payload_shows_not_recordable_when_below_line(cf01_client: TestClient):
    h = login_headers(cf01_client)
    r = cf01_client.post(
        "/api/float/runs", headers=h,
        json={"run_code": "FR-MG-PAGE", "blank_id": 2, "tank_id": 1},
    )
    run_id = r.json()["item"]["id"]
    r = cf01_client.get(f"/api/float/level/status?run_id={run_id}", headers=h)
    data = r.json()["data"]
    # 这正是浮选页渲染“可记/禁记”徽章与按钮所依赖的载荷
    assert data["gate"]["recordable"] is False
    assert data["level_reached"] is False
    assert "未达线" in data["gate"]["reason"] or "液位" in data["gate"]["reason"]


def test_mirage_scan_endpoint_requires_login(cf01_client: TestClient):
    r = cf01_client.get("/api/cf01/mirages")
    assert r.status_code == 401
