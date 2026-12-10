"""N-400 on Google Play: the ledger contract agreed with the N-400 Android
team (2026-12-09).

    verify     records an app_purchases row ONLY for an entitled purchase;
               pending or canceled answers not_entitled and writes nothing
    price      the row carries what Google's Orders API says was paid, in
               the same milli units Apple signs; a failed read leaves NULL
               and never fails the verify
    echo       a ledger app's verify answer carries app_account_token as
               stored (lowercased); a non-ledger app's never does
    void       a voidedPurchaseNotification revokes the row at Google's
               voidedTimeMillis
    lookup     POST /v1/stores/{store}/ledger-lookup answers only
               {exists, product_id} for a live row of the calling app

Every Google call goes to the FakeGoogle of test_store_google_play (with the
Orders API of test_store_plan_charges); nothing reaches Google.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from app.services.stores import catalog
from tests.test_store_google_play import (  # noqa: F401
    PKG, REGISTRY, TOKEN, TR_PKG, _push, _rows, _sub, _verify, configured, google,
)
from tests.test_store_plan_charges import FakeGoogleOrders, _order, orders  # noqa: F401

PRODUCT = "com.weirtech.n400helper.application"
ORDER = "GPA.4400-0000-0000-00001"
# What the client sets as obfuscatedAccountId: a hash, sent in upper case
# here to prove the stored and echoed value is folded.
ACCOUNT = "A1B2C3D4-0000-4000-8000-00000000ABCD"
N400 = {"X-App-ID": "n400"}


def _product(state=0, account=ACCOUNT, order_id=ORDER):
    body = {"kind": "androidpublisher#productPurchase", "purchaseTimeMillis": "1764547200000",
            "purchaseState": state, "consumptionState": 0, "purchaseType": 0,
            "acknowledgementState": 0, "productId": PRODUCT}
    if order_id:
        body["orderId"] = order_id
    if account:
        body["obfuscatedExternalAccountId"] = account
    return body


def _verify_n400(client, user):
    return _verify(client, user, package_name=PKG, kind="one_time", product_id=PRODUCT)


def _ledger(db):
    return _rows(db, "SELECT transaction_id, app_id, store, app_account_token, price_milli, "
                     "currency, revoked_at, revoke_reason FROM app_purchases")


# --- apps.yml ----------------------------------------------------------------

def test_the_real_registry_maps_the_play_package_to_n400():
    reg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config" / "apps.yml").read_text())
    assert catalog.app_for_store_ref("google_play", "com.weirtech.n400helper", reg) == "n400"
    assert catalog.is_ledger_app("n400", reg)
    # The old guess must not resolve to anything.
    assert catalog.app_for_store_ref("google_play", "com.weirtech.n400helper.android", reg) is None


# --- verify: only an entitled purchase is recorded ---------------------------

def test_a_purchased_one_time_product_is_recorded_priced_and_echoed(orders, client, free_user,
                                                                    tmp_db_path):
    orders.products[(PRODUCT, TOKEN)] = _product()
    orders.orders[ORDER] = _order(ORDER, units="29", nanos=990000000)
    r = _verify_n400(client, free_user)
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["app"], j["granted"], j["recorded"], j["reason"], j["charge"]) == (
        "n400", False, "recorded", "client_gated_app", "priced")
    assert j["app_account_token"] == ACCOUNT.lower()
    assert "account_ref" not in j["purchase"]
    assert _ledger(tmp_db_path) == [{
        "transaction_id": ORDER, "app_id": "n400", "store": "google_play",
        "app_account_token": ACCOUNT.lower(), "price_milli": 29990, "currency": "USD",
        "revoked_at": None, "revoke_reason": None}]
    # Ledger purchases are never acknowledged here (the client consumes).
    assert not any(p.endswith(":acknowledge") for _, p in orders.paths())


@pytest.mark.parametrize("state,word", [(1, "canceled"), (2, "pending")])
def test_a_canceled_or_pending_purchase_records_nothing(orders, client, free_user, tmp_db_path,
                                                        state, word):
    orders.products[(PRODUCT, TOKEN)] = _product(state=state)
    orders.orders[ORDER] = _order(ORDER)
    j = _verify_n400(client, free_user).json()
    assert (j["granted"], j["reason"], j["status"]) == (False, "not_entitled", word)
    assert "recorded" not in j
    assert j["app_account_token"] is None
    assert _ledger(tmp_db_path) == []
    assert orders.order_paths() == []


@pytest.mark.parametrize("status", [403, 500])
def test_a_failed_price_read_still_records_and_leaves_the_price_null(
        orders, client, free_user, tmp_db_path, status):
    orders.products[(PRODUCT, TOKEN)] = _product()
    orders.order_status = status
    r = _verify_n400(client, free_user)
    assert r.status_code == 200, r.text
    assert (r.json()["recorded"], r.json()["charge"]) == ("recorded", "none")
    row = _ledger(tmp_db_path)[0]
    assert (row["price_milli"], row["currency"]) == (None, None)


def test_a_later_verify_fills_a_missing_price_and_never_rewrites_one(orders, client, free_user,
                                                                     tmp_db_path):
    orders.products[(PRODUCT, TOKEN)] = _product()
    orders.order_status = 503
    _verify_n400(client, free_user)
    orders.order_status = 200
    orders.orders[ORDER] = _order(ORDER, units="9", nanos=990000000)
    assert _verify_n400(client, free_user).json()["charge"] == "priced"
    orders.orders[ORDER] = _order(ORDER, units="1", nanos=0)
    assert _verify_n400(client, free_user).json()["charge"] == "none"
    assert _ledger(tmp_db_path)[0]["price_milli"] == 9990


def test_a_non_ledger_app_never_echoes_the_account_token(configured, client, free_user):
    configured.subscriptions[TOKEN] = _sub(account=ACCOUNT)
    j = _verify(client, free_user, product_id="tr_monthly").json()
    assert j["app"] == "techrehearsal"
    assert "app_account_token" not in j
    assert "account_ref" not in j["purchase"]
    assert ACCOUNT.lower() not in str(j).lower()


# --- void --------------------------------------------------------------------

def _voided(voided_ms: str | None, token=TOKEN, event_ms="1"):
    note = {"purchaseToken": token, "orderId": ORDER, "productType": 2, "refundType": 1}
    if voided_ms is not None:
        note["voidedTimeMillis"] = voided_ms
    return {"version": "1.0", "packageName": PKG, "eventTimeMillis": event_ms,
            "voidedPurchaseNotification": note}


def test_a_voided_one_time_purchase_revokes_the_row_at_googles_time(
        orders, client, free_user, tmp_db_path):
    orders.products[(PRODUCT, TOKEN)] = _product()
    orders.orders[ORDER] = _order(ORDER)
    _verify_n400(client, free_user)
    r = _push(client, _voided("1765000000000"))
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "entitlement_refunded"
    row = _ledger(tmp_db_path)[0]
    assert row["revoked_at"] == datetime.fromtimestamp(
        1765000000, tz=timezone.utc).isoformat()
    assert row["revoke_reason"] == "refunded"


def test_a_void_without_voided_time_uses_googles_event_time(orders, client, free_user, tmp_db_path):
    """The RTDN voided payload may carry only the envelope's eventTimeMillis,
    so that is the fallback, before our own receive time."""
    orders.products[(PRODUCT, TOKEN)] = _product()
    _verify_n400(client, free_user)
    _push(client, _voided(None, event_ms="1765100000000"))
    assert _ledger(tmp_db_path)[0]["revoked_at"] == datetime.fromtimestamp(
        1765100000, tz=timezone.utc).isoformat()


# --- ledger lookup -----------------------------------------------------------

def _insert(db, txn, *, app_id="n400", store="google_play", token=ACCOUNT.lower(),
            product=PRODUCT, revoked=None):
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO app_purchases (transaction_id, original_transaction_id, app_id, "
            "bundle_id, product_id, app_account_token, recorded_at, revoked_at, store) "
            "VALUES (?, ?, ?, 'b', ?, ?, ?, ?, ?)",
            (txn, txn, app_id, product, token, datetime.now(timezone.utc).isoformat(),
             revoked, store))
        conn.commit()
    finally:
        conn.close()


def _lookup(client, user, token=ACCOUNT, store="google_play", app="n400", ip="203.0.113.7"):
    headers = {**user["headers"], "X-Real-IP": ip}
    if app:
        headers["X-App-ID"] = app
    return client.post(f"/v1/stores/{store}/ledger-lookup",
                       json={"app_account_token": token}, headers=headers)


def test_lookup_finds_a_live_row_and_answers_only_two_keys(client, free_user, tmp_db_path):
    _insert(tmp_db_path, "GPA.1")
    r = _lookup(client, free_user)
    assert r.status_code == 200, r.text
    assert r.json() == {"exists": True, "product_id": PRODUCT}


def test_lookup_is_store_scoped_and_reads_apple_rows_for_apple(client, free_user, tmp_db_path):
    _insert(tmp_db_path, "2000000123", store="apple")
    assert _lookup(client, free_user, store="google_play").json() == {
        "exists": False, "product_id": None}
    assert _lookup(client, free_user, store="apple").json() == {
        "exists": True, "product_id": PRODUCT}


def test_lookup_ignores_a_revoked_row(client, free_user, tmp_db_path):
    _insert(tmp_db_path, "GPA.1", revoked="2026-12-01T00:00:00+00:00")
    assert _lookup(client, free_user).json() == {"exists": False, "product_id": None}


def test_lookup_ignores_another_apps_row(client, free_user, tmp_db_path):
    _insert(tmp_db_path, "GPA.1", app_id="i765")
    assert _lookup(client, free_user).json() == {"exists": False, "product_id": None}


@pytest.mark.parametrize("app", ["shouldersurf", "techrehearsal", None])
def test_lookup_from_a_non_ledger_app_is_404(client, free_user, tmp_db_path, app):
    _insert(tmp_db_path, "GPA.1")
    r = _lookup(client, free_user, app=app)
    assert r.status_code == 404
    assert "exists" not in r.json()


@pytest.mark.parametrize("store", ["amazon", "steam"])
def test_lookup_on_another_store_is_404(client, free_user, store):
    assert _lookup(client, free_user, store=store).status_code == 404


def test_lookup_needs_a_bearer(client):
    r = client.post("/v1/stores/google_play/ledger-lookup",
                    json={"app_account_token": ACCOUNT}, headers=N400)
    assert r.status_code == 401


@pytest.mark.parametrize("body", [{}, {"app_account_token": ""}, {"app_account_token": 7},
                                  {"app_account_token": "x" * 300}, ["x"]])
def test_lookup_refuses_a_bad_body_without_echoing_it(client, free_user, body):
    r = client.post("/v1/stores/google_play/ledger-lookup", json=body,
                    headers={**free_user["headers"], **N400})
    assert r.status_code == 400
    assert r.json() == {"error": "invalid_request"}


def test_lookup_is_limited_per_user(client, free_user, tmp_db_path):
    # A new IP on every call, so only the per-user limit can refuse.
    codes = [_lookup(client, free_user, ip=f"198.51.100.{i}").status_code for i in range(11)]
    assert codes == [200] * 10 + [429]
    r = _lookup(client, free_user, ip="198.51.100.99")
    assert r.status_code == 429 and r.json()["limit"] == "user_hour"


def test_lookup_is_limited_per_ip_across_users(client, free_user, pro_user, monkeypatch):
    from app.routers import stores as stores_router
    monkeypatch.setattr(stores_router, "LEDGER_LOOKUP_PER_IP_PER_HOUR", 3)
    assert [_lookup(client, u).status_code for u in (free_user, free_user, pro_user)] == [200] * 3
    r = _lookup(client, pro_user)
    assert r.status_code == 429 and r.json()["limit"] == "ip_hour"
    # Another address is not held up by this one.
    assert _lookup(client, pro_user, ip="192.0.2.50").status_code == 200


def test_lookup_never_logs_the_token(client, free_user, tmp_db_path, caplog):
    from app.middleware import request_logging
    _insert(tmp_db_path, "GPA.1")
    secret = "d00df00d-1234-4abc-8def-0123456789ab"
    _insert(tmp_db_path, "GPA.2", token=secret)
    # INFO is what app/main.py configures. At DEBUG aiosqlite itself logs
    # every SQL parameter (any column, not just this one), which no GP code
    # controls; GP's own loggers are held to DEBUG here.
    with caplog.at_level(logging.INFO), caplog.at_level(logging.DEBUG, logger="ghostpour"):
        assert _lookup(client, free_user, token=secret.upper()).json()["exists"] is True
        for _ in range(11):   # through the 429 path too
            _lookup(client, free_user, token=secret)
    text = "\n".join(r.getMessage() for r in caplog.records).lower()
    assert "ledger_lookup" in text          # the route did log, so the check can fail
    assert secret not in text
    ring = str(request_logging.get_recent_logs(200)).lower()
    assert "ledger-lookup" in ring          # the request reached the live log ring
    assert secret not in ring
