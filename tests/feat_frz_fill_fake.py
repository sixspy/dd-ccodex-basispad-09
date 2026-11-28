"""委托壬口专文 · 测乙：影子冻结簿单不得被当成可撮合假绿。

簿冻结后残留的敞开委托只是影子单：撮合写口对它必须整笔拒撮并留
拒写键 frz_order_match，成交回报里冷藏簿成交保持零增；委托读口
须同源带出簿状态，撮合页不得再把影子单显示成可撮合的假绿。本段
为测乙专写，不从测甲整句搬迁。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402
from app import app  # noqa: E402

DB = ROOT / "data" / "test_frz_fill.db"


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


def _mk_shadow_order(client, trader, admin, sleeve_code, ticket_code):
    """造影子冻结簿单：活跃簿先下敞开委托，再冻结簿。"""
    r = client.post(
        "/api/sleeves",
        headers=admin,
        json={"code": sleeve_code, "title": sleeve_code, "owner": "trader", "status": "active"},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    r = client.post(
        "/api/tickets",
        headers=trader,
        json={
            "code": ticket_code,
            "sleeve_id": sid,
            "instrument_id": 1,
            "side": "buy",
            "order_type": "limit",
            "price": 60000,
            "qty": 0.5,
            "leverage": 1,
        },
    )
    assert r.status_code == 200, r.text
    tid = r.json()["id"]
    r = client.post(f"/api/sleeves/{sid}/freeze", headers=admin)
    assert r.status_code == 200, r.text
    return sid, tid


def _fill_rows(sid):
    with dbmod.connect() as c:
        return c.execute("SELECT * FROM fills WHERE sleeve_id=?", (sid,)).fetchall()


def _reject_fills_audit():
    with dbmod.connect() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT * FROM audit_logs WHERE action='reject' AND entity='fill'"
            ).fetchall()
        ]


def test_shadow_order_match_rejected_and_audited(client):
    """影子冻结簿单走撮合写口：整笔拒撮、冷藏簿成交零增、拒写留痕。"""
    trader = _login(client, "trader", "trader123")
    admin = _login(client, "admin", "admin123")
    sid, tid = _mk_shadow_order(client, trader, admin, "SLV-FAKE-1", "TKT-FAKE-1")
    r = client.post("/api/matcher/match", headers=trader, json={"ticket_id": tid})
    assert r.status_code == 409, f"影子单被撮合假绿: {r.status_code} {r.text}"
    assert _fill_rows(sid) == [], "冷藏簿成交必须零增"
    hits = [a for a in _reject_fills_audit() if "frz_order_match" in a["detail"]]
    assert hits, "撮合拒写须落审计并带拒写键 frz_order_match"


def test_ticket_rows_expose_sleeve_status(client):
    """委托读口须同源带出簿状态，撮合页才不会把影子单当成可撮合。"""
    trader = _login(client, "trader", "trader123")
    admin = _login(client, "admin", "admin123")
    sid, tid = _mk_shadow_order(client, trader, admin, "SLV-FAKE-2", "TKT-FAKE-2")
    rows = client.get("/api/tickets", headers=trader, params={"sleeve_id": sid}).json()
    shadow = next(t for t in rows if t["id"] == tid)
    assert "sleeve_status" in shadow, "委托行未带簿状态，撮合页只能假绿显示可撮合"
    assert shadow["sleeve_status"] == "frozen"


def test_frozen_sleeve_fills_report_stays_zero(client):
    """成交回报核对：冻结簿名下不得出现任何成交记录。"""
    trader = _login(client, "trader", "trader123")
    admin = _login(client, "admin", "admin123")
    sid, tid = _mk_shadow_order(client, trader, admin, "SLV-FAKE-3", "TKT-FAKE-3")
    r = client.post("/api/matcher/match", headers=trader, json={"ticket_id": tid})
    assert r.status_code == 409, r.text
    fills = client.get("/api/matcher/fills", headers=trader, params={"sleeve_id": sid}).json()
    assert fills == [], "成交回报出现冷藏簿成交"
