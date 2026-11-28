"""委托壬口专文 · 测甲：冻结簿下单整笔拒写，正式委托零增。

本枪口径当班封存走甲路径：策略簿非 active 时委托写口整笔拒写，
正式区零增、不留影子草案；解冻之后才准再下。拒写必须落审计并
带拒写键 frz_order_write 与冻结簿编码，交班按键可查。本专文为
测甲独立段落，与他测不整句互搬。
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
import tickets_svc  # noqa: E402

DB = ROOT / "data" / "test_frz_order.db"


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


def _ticket_rows(sid):
    with dbmod.connect() as c:
        return c.execute("SELECT * FROM tickets WHERE sleeve_id=?", (sid,)).fetchall()


def _reject_audits():
    with dbmod.connect() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT * FROM audit_logs WHERE action='reject' AND entity='ticket'"
            ).fetchall()
        ]


def _order_body(code, sid):
    return {
        "code": code,
        "sleeve_id": sid,
        "instrument_id": 1,
        "side": "buy",
        "order_type": "limit",
        "price": 60000,
        "qty": 0.5,
        "leverage": 1,
    }


def test_frozen_sleeve_create_rejected_zero_growth_and_audited(client):
    """SLV-COLD 已 frozen：整笔拒写、正式委托零增、拒写键留痕。"""
    trader = _login(client, "trader", "trader123")
    sleeves = client.get("/api/sleeves", headers=trader).json()
    cold = next(s for s in sleeves if s["code"] == "SLV-COLD")
    assert cold["status"] == "frozen"
    before = len(_ticket_rows(cold["id"]))
    r = client.post("/api/tickets", headers=trader, json=_order_body("TKT-FRZ-001", cold["id"]))
    assert r.status_code == 409, r.text
    assert len(_ticket_rows(cold["id"])) == before, "冻结簿正式委托必须零增"
    hits = [
        a for a in _reject_audits()
        if "frz_order_write" in a["detail"] and "SLV-COLD" in a["detail"]
    ]
    assert hits, "冻结簿拒写须落审计并带拒写键 frz_order_write 与簿编码 SLV-COLD"


def test_freeze_landing_mid_create_still_rejected(client, monkeypatch):
    """冻结恰好落在下单校验与写入之间：仍须整笔拒写，不得假绿落单。"""
    trader = _login(client, "trader", "trader123")
    admin = _login(client, "admin", "admin123")
    sid = _mk_sleeve(client, admin, "SLV-FRZ-MID")
    orig_round_qty = tickets_svc.round_qty

    def freeze_between_check_and_write(qty, lot):
        # 并发冻结在校验通过后、正式写入前提交（独立连接模拟另一请求）
        with dbmod.connect() as c:
            c.execute("UPDATE sleeves SET status='frozen' WHERE id=?", (sid,))
            c.commit()
        return orig_round_qty(qty, lot)

    monkeypatch.setattr(tickets_svc, "round_qty", freeze_between_check_and_write)
    r = client.post("/api/tickets", headers=trader, json=_order_body("TKT-FRZ-002", sid))
    assert r.status_code == 409, f"冻结落中途仍假绿落单: {r.status_code} {r.text}"
    assert _ticket_rows(sid) == [], "冻结簿正式委托必须零增（含竞中写入）"


def test_unfreeze_then_create_allowed(client):
    """解冻后才可下：冻结期拒写，解冻走风控双人审批后放行。"""
    trader = _login(client, "trader", "trader123")
    admin = _login(client, "admin", "admin123")
    sid = _mk_sleeve(client, admin, "SLV-FRZ-THAW")
    r = client.post(f"/api/sleeves/{sid}/freeze", headers=admin)
    assert r.status_code == 200, r.text
    r = client.post("/api/tickets", headers=trader, json=_order_body("TKT-FRZ-003", sid))
    assert r.status_code == 409, "冻结期下单必须拒写"
    assert _ticket_rows(sid) == []
    # 风控申请解冻：trader 申请、admin 批准（禁止自批）
    r = client.post(
        "/api/risk/requests",
        headers=trader,
        json={"code": "RR-FRZ-THAW", "sleeve_id": sid, "action": "unfreeze_sleeve", "payload": {}},
    )
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    r = client.post(f"/api/risk/requests/{rid}/approve", headers=admin)
    assert r.status_code == 200, r.text
    r = client.post("/api/tickets", headers=trader, json=_order_body("TKT-FRZ-004", sid))
    assert r.status_code == 200, f"解冻后应可下单: {r.text}"
    assert len(_ticket_rows(sid)) == 1
