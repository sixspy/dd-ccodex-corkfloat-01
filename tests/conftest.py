"""corkfloat-01 切口测试共享夹具。

所有 cf_f01_* 测试一律使用临时 SQLite 库，绝不触碰 data/corkfloat.db
（题面：认证票据与库文件保持现状）。
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from backend import identity
from backend.db import bootstrap, connect


@pytest.fixture(autouse=True)
def _clear_identity_sessions():
    """每个用例前后清空内存登录票据，避免 token 串用（identity 模块本身不改）。"""
    identity.clear_sessions_for_tests()
    yield
    identity.clear_sessions_for_tests()


@pytest.fixture()
def cf01_path(tmp_path):
    """播种好的临时库路径（含种子用户/槽/冲坯）。"""
    path = tmp_path / "corkfloat_cf01.db"
    conn = bootstrap(path)
    conn.close()
    return path


@pytest.fixture()
def cf01_conn(cf01_path):
    """直接服务层用连接（row_factory=Row，外键开）。"""
    conn = connect(cf01_path)
    yield conn
    conn.close()


@pytest.fixture()
def cf01_client(cf01_path, monkeypatch):
    """走 FastAPI/HTTP 的客户端：把 app 的全局连接指到临时库。"""
    monkeypatch.setenv("CORKFLOAT_DB", str(cf01_path))
    import app as app_module

    app_module._conn = None
    with TestClient(app_module.app) as client:
        yield client
    app_module._conn = None


def login_headers(client: TestClient, username: str = "corker", password: str = "float-demo") -> dict:
    r = client.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


def raw_conn(path) -> sqlite3.Connection:
    """另开一个连接做断言/并发线程用。"""
    return connect(path)
