"""委托壬口专文 · 争用测：冻结与下单两路并发争同一簿互斥。

两路请求争「冻结簿下单互斥」时只许一路标成功；败方禁止标成功，
只能记争用（audit action=contention，键为 sleeve:{id}），正式区
败方零增，禁止无锁双成。双路压测统一走 race_frozen_sleeve_order。
本段为争用专写，与测甲测乙专文不整句互搬。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402
from app import app  # noqa: E402
import sleeves_svc  # noqa: E402
import tickets_svc  # noqa: E402

DB = ROOT / "data" / "test_frz_race.db"


@pytest.fixture(scope="module")
def client():
    old = dbmod.DB_PATH
    dbmod.DB_PATH = DB
    if DB.exists():
        DB.unlink()
    dbmod.init_db()
    try:
        with TestClient(app) as c:
            yield c
    finally:
        dbmod.DB_PATH = old


def _login(client, username, password):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _mk_sleeve(client, admin_h, code):
    r = client.post(
        "/api/sleeves",
        headers=admin_h,
        json={"code": code, "title": code, "owner": "trader", "status": "active"},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _sleeve_status(sid):
    with dbmod.connect() as c:
        return c.execute("SELECT status FROM sleeves WHERE id=?", (sid,)).fetchone()["status"]


def _ticket_count(sid):
    with dbmod.connect() as c:
        return c.execute("SELECT COUNT(*) n FROM tickets WHERE sleeve_id=?", (sid,)).fetchone()["n"]


def _contention_audits(sid):
    with dbmod.connect() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT * FROM audit_logs WHERE action='contention' AND detail LIKE ?",
                (f"%sleeve:{sid}%",),
            ).fetchall()
        ]


def _failed_attempt_audits(sid):
    with dbmod.connect() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT * FROM audit_logs WHERE action IN ('contention','reject')"
                " AND detail LIKE ?",
                (f"%{sid}%",),
            ).fetchall()
        ]


def race_frozen_sleeve_order(client, trader_h, admin_h, sid, code, gate):
    """双路压测：一路冻结簿、一路下同簿委托，等先行路进临界区后并发放行。"""
    body = {
        "code": code,
        "sleeve_id": sid,
        "instrument_id": 1,
        "side": "buy",
        "order_type": "limit",
        "price": 60000,
        "qty": 0.5,
        "leverage": 1,
    }
    with ThreadPoolExecutor(2) as ex:
        first = ex.submit(client.post, "/api/tickets", headers=trader_h, json=body)
        assert gate.wait(5), "先行请求未进入临界区"
        second = ex.submit(client.post, f"/api/sleeves/{sid}/freeze", headers=admin_h)
        return first.result(), second.result()


def test_race_create_in_critical_section_freeze_must_contend(client, monkeypatch):
    """下单持临界区时冻结来争：败方（冻结）只记争用，不得双成。"""
    trader = _login(client, "trader", "trader123")
    admin = _login(client, "admin", "admin123")
    sid = _mk_sleeve(client, admin, "SLV-RACE-1")
    gate = threading.Event()
    orig_round_qty = tickets_svc.round_qty

    def widen_create(qty, lot):
        gate.set()
        time.sleep(0.5)
        return orig_round_qty(qty, lot)

    monkeypatch.setattr(tickets_svc, "round_qty", widen_create)
    r_create, r_freeze = race_frozen_sleeve_order(client, trader, admin, sid, "TKT-RACE-1", gate)
    assert not (r_create.status_code == 200 and r_freeze.status_code == 200), (
        f"无锁双成: create={r_create.status_code} freeze={r_freeze.status_code}"
    )
    assert r_create.status_code == 200, r_create.text
    assert r_freeze.status_code == 409, f"败方禁止标成功: {r_freeze.status_code}"
    assert _sleeve_status(sid) == "active", "败方冻结不得落正式区"
    assert _ticket_count(sid) == 1
    assert _contention_audits(sid), "败方只记争用：缺 contention 审计"


def test_race_freeze_in_critical_section_create_zero_increase(client, monkeypatch):
    """冻结持临界区时下单来争：败方（委托）正式区零增，不得双成。"""
    trader = _login(client, "trader", "trader123")
    admin = _login(client, "admin", "admin123")
    sid = _mk_sleeve(client, admin, "SLV-RACE-2")
    gate = threading.Event()
    orig_audit = sleeves_svc.audit

    def widen_freeze(conn, actor, action, entity, entity_id, detail):
        gate.set()
        time.sleep(0.5)
        return orig_audit(conn, actor, action, entity, entity_id, detail)

    monkeypatch.setattr(sleeves_svc, "audit", widen_freeze)

    def run_freeze_then_create():
        with ThreadPoolExecutor(2) as ex:
            f_freeze = ex.submit(client.post, f"/api/sleeves/{sid}/freeze", headers=admin)
            assert gate.wait(5), "冻结未进入临界区"
            body = {
                "code": "TKT-RACE-2",
                "sleeve_id": sid,
                "instrument_id": 1,
                "side": "buy",
                "order_type": "limit",
                "price": 60000,
                "qty": 0.5,
                "leverage": 1,
            }
            f_create = ex.submit(client.post, "/api/tickets", headers=trader, json=body)
            return f_freeze.result(), f_create.result()

    r_freeze, r_create = run_freeze_then_create()
    assert not (r_create.status_code == 200 and r_freeze.status_code == 200), (
        f"无锁双成: freeze={r_freeze.status_code} create={r_create.status_code}"
    )
    assert r_freeze.status_code == 200, r_freeze.text
    assert r_create.status_code == 409, f"败方禁止标成功: {r_create.status_code}"
    assert _sleeve_status(sid) == "frozen"
    assert _ticket_count(sid) == 0, "正式区败方零增：冻结簿不得落正式委托"
    assert _failed_attempt_audits(sid), "败方须留争用或拒写记录"
