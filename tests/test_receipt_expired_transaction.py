"""An expired transaction is not a purchase (2026-12-09).

What happened: a Shoulder Surf client re-sent the Apple-signed transaction
of a free Pro offer code that Apple had expired ten days earlier. The
signature verified, nothing read expiresDate, and the account went from
free to Pro with $14.99 booked. Apple held no new transaction and sent no
notification. Seven grants of this shape since September.

The assertions are about stored state, not the status, because a 200 is
what the broken path returned.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.services import receipt_verification as rv

OTID = "430003238235497"
PRO = "com.weirtech.shouldersurf.sub.pro.monthly"


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _signed(monkeypatch, *, expires, offer=True):
    payload = {"bundleId": "com.weirtech.shouldersurf", "originalTransactionId": OTID,
               "transactionId": OTID, "environment": "Production", "productId": PRO,
               "expiresDate": _ms(expires),
               "purchaseDate": _ms(expires - timedelta(days=92))}
    if offer:
        payload.update({"offerType": 3, "offerDiscountType": "FREE_TRIAL", "price": 0})
    monkeypatch.setattr(rv, "verify_signed_transaction", lambda jws, bundle_ids: payload)


def _apple_now(monkeypatch, state, calls=None):
    from app.services import app_store_server_api as assa

    async def _state(otid):
        if calls is not None:
            calls.append(otid)
        if isinstance(state, Exception):
            raise state
        return state
    monkeypatch.setattr(assa, "get_subscription_state", _state)


def _post(client, user):
    return client.post("/v1/verify-receipt", json={
        "product_id": PRO, "transaction_id": OTID, "signed_transaction": "j.w.s",
        "is_trial": True, "offer_id": "friend-code"}, headers=user["headers"])


def _row(db, user_id):
    conn = sqlite3.connect(db)
    try:
        tier = conn.execute("SELECT tier FROM users WHERE id=?", (user_id,)).fetchone()[0]
        n = conn.execute("SELECT count(*) FROM subscription_events WHERE user_id=?",
                         (user_id,)).fetchone()[0]
    finally:
        conn.close()
    return tier, n


NOW = datetime.now(timezone.utc)


def test_the_replayed_expired_offer_code_is_refused_and_books_nothing(
        client, free_user, tmp_db_path, monkeypatch):
    _signed(monkeypatch, expires=NOW - timedelta(days=10))
    calls = []
    _apple_now(monkeypatch, {"entitled": False, "status": 2, "product_id": PRO}, calls)
    r = _post(client, free_user)
    # 200, the plan the account already has: shipped builds show a failure
    # notice for any non-200 and re-send this transaction at every launch.
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reason"] == "transaction_expired" and body["kept_existing_plan"] is True
    assert body["new_tier"] == "free"
    assert calls == [OTID], "Apple must be asked about the subscription as it stands now"
    assert _row(tmp_db_path, free_user["user_id"]) == ("free", 0)


def test_a_refusal_never_lowers_a_plan_the_account_already_has(
        client, pro_user, tmp_db_path, monkeypatch):
    """The comp case: an account on Pro that replays an expired receipt keeps Pro."""
    _signed(monkeypatch, expires=NOW - timedelta(days=10))
    _apple_now(monkeypatch, {"entitled": False})
    r = _post(client, pro_user)
    assert r.status_code == 200 and r.json()["new_tier"] == "pro"
    assert r.json()["reason"] == "transaction_expired"
    assert _row(tmp_db_path, pro_user["user_id"]) == ("pro", 0)


def test_when_apple_cannot_be_asked_an_expired_receipt_is_not_granted(
        client, free_user, tmp_db_path, monkeypatch):
    _signed(monkeypatch, expires=NOW - timedelta(days=10))
    _apple_now(monkeypatch, RuntimeError("apple down"))
    assert _post(client, free_user).json().get("reason") == "transaction_expired"
    _apple_now(monkeypatch, None)
    assert _post(client, free_user).json().get("reason") == "transaction_expired"
    assert _row(tmp_db_path, free_user["user_id"]) == ("free", 0)


def test_a_stale_transaction_is_granted_when_apple_says_entitled_now(
        client, free_user, tmp_db_path, monkeypatch):
    """A renewal the client did not send, or billing grace: Apple's word now wins."""
    _signed(monkeypatch, expires=NOW - timedelta(hours=2), offer=False)
    _apple_now(monkeypatch, {"entitled": True, "status": 1, "product_id": PRO})
    r = _post(client, free_user)
    assert r.status_code == 200, r.text
    assert _row(tmp_db_path, free_user["user_id"])[0] == "pro"


def test_an_unexpired_transaction_is_granted_without_asking_apple(
        client, free_user, tmp_db_path, monkeypatch):
    _signed(monkeypatch, expires=NOW + timedelta(days=20), offer=False)
    calls = []
    _apple_now(monkeypatch, {"entitled": False}, calls)
    r = _post(client, free_user)
    assert r.status_code == 200, r.text
    assert calls == []
    assert _row(tmp_db_path, free_user["user_id"])[0] == "pro"


@pytest.mark.parametrize("value,expired", [
    (None, False), ("", False), ("not a date", False),
    (timedelta(seconds=-5), True),
    (timedelta(days=1), False),
    ("2026-11-29T12:54:52Z", True),
])
def test_is_expired_reads_apples_dates_and_never_guesses_expired(value, expired):
    # Offsets are taken from the clock when the test RUNS, not when the file
    # was collected: CI reached a collection-time "+5 minutes" 18 minutes later.
    if isinstance(value, timedelta):
        value = (datetime.now(timezone.utc) + value).isoformat()
    assert rv.is_expired(value) is expired
