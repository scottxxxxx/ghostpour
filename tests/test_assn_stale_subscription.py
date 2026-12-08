"""An ending notification for ANOTHER subscription never takes the plan the
account's current subscription pays for (QA D2, 2026-12-08).

The appAccountToken fallback says whose subscription a notification is
about, not which one. These came from qa-backend's adversarial suite, where
the two stale cases were red on origin/main 30fb0e08.
"""
import sqlite3
import uuid

import pytest

from tests.conftest import _insert_user

PLUS = "com.weirtech.shouldersurf.sub.plus.monthly"
BUNDLE = "com.test.app"
CURRENT = "2000000000000002"
STALE = "1000000000000001"


def _n(ntype, otid, *, token=None):
    txn = {"originalTransactionId": otid, "transactionId": otid + "1", "productId": PLUS,
           "environment": "Production", "expiresDate": 4102444800000, "price": 9990,
           "currency": "USD"}
    if token:
        txn["appAccountToken"] = token
    return {"notificationType": ntype, "subtype": "",
            "data": {"bundleId": BUNDLE, "environment": "Production",
                     "signedTransactionInfo": txn,
                     "signedRenewalInfo": {"autoRenewStatus": 1, "originalTransactionId": otid}}}


def _post(client, monkeypatch, notification):
    import app.routers.apple_webhooks as W
    monkeypatch.setattr(W, "decode_notification", lambda payload, bid: notification)
    return client.post("/v1/apple-notifications", json={"signedPayload": "x.y.z"})


def _user(db, tier, otid):
    uid = str(uuid.uuid4())
    _insert_user(db, uid, tier=tier, monthly_limit=5.0, monthly_used=2.0)
    c = sqlite3.connect(db)
    c.execute("UPDATE users SET original_transaction_id=? WHERE id=?", (otid, uid))
    c.commit()
    c.close()
    return uid


def _tier(db, uid):
    c = sqlite3.connect(db)
    try:
        return c.execute("SELECT tier, original_transaction_id FROM users WHERE id=?",
                         (uid,)).fetchone()
    finally:
        c.close()


@pytest.mark.parametrize("ntype", ["EXPIRED", "REFUND", "REVOKE", "GRACE_PERIOD_EXPIRED"])
def test_an_ending_notification_for_a_stale_subscription_keeps_the_plan(
        client, tmp_db_path, monkeypatch, ntype):
    uid = _user(tmp_db_path, "pro", CURRENT)
    r = _post(client, monkeypatch, _n(ntype, STALE, token=uid.upper()))
    assert r.status_code == 200, r.text
    assert r.json()["reason"] == "not_current_subscription"
    assert _tier(tmp_db_path, uid) == ("pro", CURRENT)


@pytest.mark.parametrize("ntype,action", [("EXPIRED", "downgraded"), ("REFUND", "refunded")])
def test_an_ending_notification_for_the_current_subscription_still_ends_it(
        client, tmp_db_path, monkeypatch, ntype, action):
    """Control: matched on its own id, the plan ends exactly as before."""
    uid = _user(tmp_db_path, "pro", CURRENT)
    r = _post(client, monkeypatch, _n(ntype, CURRENT, token=uid))
    assert r.json()["action"] == action
    assert _tier(tmp_db_path, uid)[0] == "free"


def test_an_account_with_no_subscription_id_is_still_matched_by_token(
        client, tmp_db_path, monkeypatch):
    """Unchanged behavior: with no id on file the token is the only link."""
    uid = _user(tmp_db_path, "plus", None)
    r = _post(client, monkeypatch, _n("EXPIRED", STALE, token=uid))
    assert r.json()["action"] == "downgraded"
    assert _tier(tmp_db_path, uid)[0] == "free"


def test_a_token_matched_purchase_still_adopts_the_new_subscription(
        client, tmp_db_path, monkeypatch):
    """Unchanged behavior: SUBSCRIBED by token adopts the new id (2026-10-21)."""
    uid = _user(tmp_db_path, "free", STALE)
    r = _post(client, monkeypatch, _n("SUBSCRIBED", CURRENT, token=uid))
    assert r.json()["action"] == "upgraded"
    assert _tier(tmp_db_path, uid) == ("plus", CURRENT)
