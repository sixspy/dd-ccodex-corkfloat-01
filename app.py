"""corkfloat · 软木塞浮选分选台 FastAPI 入口。"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend import (
    aperture_flow,
    blank_flow,
    cf01,
    cork_ref,
    density_stub,
    float_level,
    float_seal_flow,
    identity,
    level_curve,
    mutex,
    optic_stub,
    policy,
    reports_svc,
    ship_flow,
    stack_flow,
    steam_flow,
    store,
)
from backend.db import bootstrap, connect, db_path
from backend.rules import RuleError

ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"

app = FastAPI(title="软木塞浮选分选台", version="1.0.0")
_conn: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = bootstrap()
    return _conn


@app.on_event("startup")
def _startup() -> None:
    conn()


def _token(authorization: str | None = None, x_token: str | None = None) -> str | None:
    if x_token:
        return x_token
    if authorization and authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return None


def _user(authorization: str | None = None, x_token: str | None = None, write: bool = False):
    try:
        return identity.require(_token(authorization, x_token), write=write)
    except PermissionError as e:
        raise HTTPException(401, str(e)) from e


@app.exception_handler(RuleError)
async def _rule_err(_: Request, exc: RuleError):
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.exception_handler(PermissionError)
async def _perm_err(_: Request, exc: PermissionError):
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=401)


class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def api_login(body: LoginBody):
    try:
        return {"ok": True, **identity.login(conn(), body.username, body.password)}
    except PermissionError as e:
        raise HTTPException(401, str(e)) from e


@app.post("/api/logout")
def api_logout(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    identity.logout(_token(authorization, x_token))
    return {"ok": True}


@app.get("/api/me")
def api_me(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    u = identity.current(_token(authorization, x_token))
    if not u:
        raise HTTPException(401, "未登录")
    return {"ok": True, "user": u}


@app.get("/api/health")
def api_health():
    n = conn().execute("SELECT COUNT(*) AS c FROM cork_blanks").fetchone()["c"]
    return {"ok": True, "blanks": n, "product": "corkfloat", "port_hint": 13540}


@app.get("/api/dashboard")
def api_dashboard(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "data": reports_svc.dashboard(conn())}


@app.get("/api/handbook")
def api_handbook(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "data": reports_svc.handbook(conn())}


@app.get("/api/ref/density")
def api_ref_density(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "bands": cork_ref.DENSITY_BANDS}


@app.get("/api/ref/aperture")
def api_ref_aperture(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "table": cork_ref.NOMINAL_APERTURE_TABLE[:60]}


@app.get("/api/blanks")
def api_list_blanks(authorization: str | None = Header(None), x_token: str | None = Header(None), status: str | None = None):
    _user(authorization, x_token)
    return {"ok": True, "items": blank_flow.list_blanks(conn(), status)}


class BlankRegister(BaseModel):
    batch_code: str
    forest_lot: str
    grain_count: int
    nominal_mm: float
    note: str = ""
    origin_year: int = 2024


@app.post("/api/blanks")
def api_register_blank(
    body: BlankRegister,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    item = blank_flow.register_blank(
        conn(),
        batch_code=body.batch_code,
        forest_lot=body.forest_lot,
        grain_count=body.grain_count,
        nominal_mm=body.nominal_mm,
        operator=u["username"],
        note=body.note,
        origin_year=body.origin_year,
    )
    return {"ok": True, "item": item}


@app.post("/api/blanks/{blank_id}/ready")
def api_blank_ready(
    blank_id: int,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    return {"ok": True, "item": blank_flow.promote_blank_status(conn(), blank_id, u["username"])}


@app.get("/api/blanks/{blank_id}")
def api_blank_detail(
    blank_id: int,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    _user(authorization, x_token)
    return {"ok": True, "data": reports_svc.blank_report(conn(), blank_id)}


@app.get("/api/tanks")
def api_tanks(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "items": float_seal_flow.list_tanks(conn())}


class FloatOpen(BaseModel):
    run_code: str
    blank_id: int
    tank_id: int


@app.post("/api/float/runs")
def api_float_open(
    body: FloatOpen,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    item = float_seal_flow.open_float_run(
        conn(), run_code=body.run_code, blank_id=body.blank_id, tank_id=body.tank_id, operator=u["username"]
    )
    return {"ok": True, "item": item}


class SealDraft(BaseModel):
    seal_code: str
    run_id: int
    measured_rd: float
    density_grade: str
    note: str = ""


@app.post("/api/float/seals")
def api_seal_draft(
    body: SealDraft,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    item = float_seal_flow.record_seal_draft(
        conn(),
        seal_code=body.seal_code,
        run_id=body.run_id,
        measured_rd=body.measured_rd,
        density_grade=body.density_grade,
        operator=u["username"],
        note=body.note,
    )
    return {"ok": True, "item": item}


@app.post("/api/float/seals/{seal_id}/finalize")
def api_seal_final(
    seal_id: int,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    # 正式晋级走独立短连接：液位密度互斥段 + 共事务在并发请求下也安全
    c = connect(db_path())
    try:
        item = float_seal_flow.finalize_seal(c, seal_id, u["username"])
        return {"ok": True, "item": item}
    finally:
        c.close()


@app.get("/api/float/runs")
def api_list_runs(
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    _user(authorization, x_token)
    return {"ok": True, "items": float_seal_flow.list_runs(conn())}


class LevelProofBody(BaseModel):
    run_id: int
    level_mm: float
    line_mm: float | None = None
    source: str = "manual"
    note: str = ""


@app.get("/api/float/level/status")
def api_level_status(
    run_id: int,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    _user(authorization, x_token)
    c = conn()
    data = float_level.level_status(c, run_id)
    data["gate"] = policy.density_gate_snapshot(c, run_id=run_id)
    return {"ok": True, "data": data}


@app.post("/api/float/level/proof")
def api_level_proof(
    body: LevelProofBody,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    item = float_level.issue_level_proof(
        conn(),
        run_id=body.run_id,
        level_mm=body.level_mm,
        line_mm=body.line_mm,
        source=body.source,
        operator=u["username"],
        note=body.note,
    )
    return {"ok": True, "item": item}


@app.get("/api/float/level/curve")
def api_level_curve(
    run_id: int,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    _user(authorization, x_token)
    c = conn()
    curve = c.execute(
        "SELECT * FROM float_level_curves WHERE run_id=? ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()
    return {
        "ok": True,
        "data": {
            "points": level_curve.curve_points(c, run_id),
            "curve": dict(curve) if curve else None,
        },
    }


class CurveCloseBody(BaseModel):
    run_id: int
    curve_code: str = ""
    note: str = ""


@app.post("/api/float/level/curves/close")
def api_curve_close(
    body: CurveCloseBody,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    item = level_curve.close_curve(
        conn(),
        run_id=body.run_id,
        curve_code=body.curve_code or None,
        closed_by=u["username"],
        note=body.note,
    )
    return {"ok": True, "item": item}


class DensityPointBody(BaseModel):
    seal_code: str
    run_id: int
    measured_rd: float
    density_grade: str
    note: str = ""
    level_mm: float | None = None
    line_mm: float | None = None


@app.post("/api/float/density-points")
def api_density_point(
    body: DensityPointBody,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    # corkfloat-01 唯一正式密度写路径：独立短连接承载互斥段与共事务
    c = connect(db_path())
    try:
        item = float_seal_flow.record_formal_density_point(
            c,
            seal_code=body.seal_code,
            run_id=body.run_id,
            measured_rd=body.measured_rd,
            density_grade=body.density_grade,
            operator=u["username"],
            note=body.note,
            level_mm=body.level_mm,
            line_mm=body.line_mm,
        )
        return {"ok": True, "item": item}
    finally:
        c.close()


@app.get("/api/cf01/mirages")
def api_cf01_mirages(
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    _user(authorization, x_token)
    return {"ok": True, "items": policy.scan_mirages(conn())}


@app.get("/api/cf01/red-lights")
def api_cf01_red_lights(
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    _user(authorization, x_token)
    return {"ok": True, "items": cf01.list_red_lights(conn())}


@app.get("/api/float/seals")
def api_list_seals(
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
    blank_id: int | None = None,
):
    _user(authorization, x_token)
    return {"ok": True, "items": float_seal_flow.list_seals(conn(), blank_id)}


class PickDraft(BaseModel):
    pick_code: str
    blank_id: int
    target_mm: float
    measured_mm: float
    ovality_pct: float


@app.post("/api/aperture/picks")
def api_pick_draft(
    body: PickDraft,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    item = aperture_flow.create_pick_draft(
        conn(),
        pick_code=body.pick_code,
        blank_id=body.blank_id,
        target_mm=body.target_mm,
        measured_mm=body.measured_mm,
        ovality_pct=body.ovality_pct,
        operator=u["username"],
    )
    return {"ok": True, "item": item}


@app.post("/api/aperture/picks/{pick_id}/formal")
def api_pick_formal(
    pick_id: int,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    return {"ok": True, "item": aperture_flow.promote_pick_formal(conn(), pick_id, u["username"])}


@app.get("/api/aperture/picks")
def api_list_picks(
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
    blank_id: int | None = None,
):
    _user(authorization, x_token)
    return {"ok": True, "items": aperture_flow.list_picks(conn(), blank_id)}


class SteamOpen(BaseModel):
    batch_code: str
    blank_id: int
    pick_id: int
    minutes: int = Field(ge=15)
    temp_c: float = Field(ge=95)
    note: str = ""


@app.post("/api/steam/batches")
def api_steam_open(
    body: SteamOpen,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    item = steam_flow.open_steam_batch(
        conn(),
        batch_code=body.batch_code,
        blank_id=body.blank_id,
        pick_id=body.pick_id,
        minutes=body.minutes,
        temp_c=body.temp_c,
        operator=u["username"],
        note=body.note,
    )
    return {"ok": True, "item": item}


@app.post("/api/steam/batches/{batch_id}/close")
def api_steam_close(
    batch_id: int,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    return {"ok": True, "item": steam_flow.close_steam_batch(conn(), batch_id, u["username"])}


@app.get("/api/steam/batches")
def api_list_steam(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "items": steam_flow.list_steam(conn())}


class StackPlace(BaseModel):
    stack_code: str
    blank_id: int
    steam_batch_id: int
    bay_code: str
    grain_total: int


@app.post("/api/stacks")
def api_stack_place(
    body: StackPlace,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    item = stack_flow.place_stack(
        conn(),
        stack_code=body.stack_code,
        blank_id=body.blank_id,
        steam_batch_id=body.steam_batch_id,
        bay_code=body.bay_code,
        grain_total=body.grain_total,
        operator=u["username"],
    )
    return {"ok": True, "item": item}


@app.get("/api/stacks")
def api_list_stacks(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "items": stack_flow.list_stacks(conn())}


class ShipBody(BaseModel):
    order_code: str
    stack_id: int
    grains_out: int
    customer: str


@app.post("/api/ship/orders")
def api_ship(
    body: ShipBody,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    item = ship_flow.ship_deduct(
        conn(),
        order_code=body.order_code,
        stack_id=body.stack_id,
        grains_out=body.grains_out,
        customer=body.customer,
        operator=u["username"],
    )
    return {"ok": True, "item": item}


@app.get("/api/ship/orders")
def api_ship_list(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "items": ship_flow.list_orders(conn())}


@app.get("/api/stubs/density")
def api_stub_density(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "data": density_stub.stub_status(conn())}


@app.post("/api/stubs/density/probe")
def api_stub_density_probe(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token, write=True)
    density_stub.probe_live(conn())
    return {"ok": True}


@app.get("/api/stubs/optic")
def api_stub_optic(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "data": optic_stub.stub_status(conn())}


@app.post("/api/stubs/optic/capture")
def api_stub_optic_cap(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token, write=True)
    optic_stub.capture_aperture(conn())
    return {"ok": True}


@app.get("/api/locks")
def api_locks(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "items": mutex.list_locks(conn())}


class LockBody(BaseModel):
    lock_key: str
    note: str = ""


@app.post("/api/locks/acquire")
def api_lock_acquire(
    body: LockBody,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    return {"ok": True, "item": mutex.acquire(conn(), body.lock_key, u["username"], body.note)}


@app.post("/api/locks/release")
def api_lock_release(
    body: LockBody,
    authorization: str | None = Header(None),
    x_token: str | None = Header(None),
):
    u = _user(authorization, x_token, write=True)
    mutex.release(conn(), body.lock_key, u["username"])
    return {"ok": True}


@app.get("/api/search")
def api_search(q: str, authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "items": store.search_blanks(conn(), q)}


@app.get("/api/yard/summary")
def api_yard(authorization: str | None = Header(None), x_token: str | None = Header(None)):
    _user(authorization, x_token)
    return {"ok": True, "items": reports_svc.yard_summary(conn())}


@app.get("/")
def index_page():
    return FileResponse(FRONTEND / "index.html")


app.mount("/static", StaticFiles(directory=FRONTEND), name="static")