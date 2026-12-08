"""A refunded subscription is not counted as paying (QA D6, 2026-12-08).

From qa-backend's adversarial suite, red on origin/main 30fb0e08: REFUND had
no entry in the webhook's status map, so subscription_status kept status 1
and the dashboard counted the refunded subscriber in paying_now and MRR.
"""
import asyncio
import sqlite3
import uuid

import aiosqlite

from app.services import subscriptions as subs
from tests.conftest import _insert_user

PLUS = "com.weirtech.shouldersurf.sub.plus.monthly"
OTID = "6000000000000006"


def _n(ntype, subtype=""):
    txn = {"originalTransactionId": OTID, "transactionId": OTID + "1", "productId": PLUS,
           "environment": "Production", "expiresDate": 4102444800000, "price": 9990,
           "currency": "USD"}
    return {"notificationType": ntype, "subtype": subtype,
            "data": {"bundleId": "com.test.app", "environment": "Production",
                     "signedTransactionInfo": txn,
                     "signedRenewalInfo": {"autoRenewStatus": 1, "originalTransactionId": OTID}}}


def _post(client, monkeypatch, notification):
    import app.routers.apple_webhooks as W
    monkeypatch.setattr(W, "decode_notification", lambda payload, bid: notification)
    return client.post("/v1/apple-notifications", json={"signedPayload": "x.y.z"})


def _truth(db_path):
    async def go():
        db = await aiosqlite.connect(db_path)
        db.row_factory = aiosqlite.Row
        try:
            return await subs.subscription_truth(db)
        finally:
            await db.close()
    return asyncio.run(go())


def _setup(tmp_db_path):
    uid = str(uuid.uuid4())
    _insert_user(tmp_db_path, uid, tier="free")
    c = sqlite3.connect(tmp_db_path)
    c.execute("UPDATE users SET original_transaction_id=? WHERE id=?", (OTID, uid))
    c.commit()
    c.close()
    return uid


def test_a_refunded_subscription_is_not_paying(client, tmp_db_path, monkeypatch):
    _setup(tmp_db_path)
    assert _post(client, monkeypatch, _n("SUBSCRIBED", "INITIAL_BUY")).json()["action"] == "upgraded"
    before = _truth(tmp_db_path)
    assert before["paying_now"] == 1 and before["mrr_recognized_usd"] > 0   # control
    assert _post(client, monkeypatch, _n("REFUND")).json()["action"] == "refunded"
    t = _truth(tmp_db_path)
    row = [s for s in t["subscribers"] if s["original_transaction_id"] == OTID][0]
    assert row["state"] == "lapsed", row
    assert (t["paying_now"], t["mrr_recognized_usd"]) == (0, 0)
    c = sqlite3.connect(tmp_db_path)
    try:
        assert c.execute("SELECT status FROM subscription_status WHERE original_transaction_id=?",
                         (OTID,)).fetchone() == (5,)
    finally:
        c.close()


def test_a_renewal_preference_change_keeps_the_stored_status(client, tmp_db_path, monkeypatch):
    _setup(tmp_db_path)
    _post(client, monkeypatch, _n("SUBSCRIBED", "INITIAL_BUY"))
    _post(client, monkeypatch, _n("DID_CHANGE_RENEWAL_PREF", "DOWNGRADE"))
    c = sqlite3.connect(tmp_db_path)
    try:
        assert c.execute("SELECT status FROM subscription_status WHERE original_transaction_id=?",
                         (OTID,)).fetchone() == (1,)
    finally:
        c.close()
