"""An app's own plan (Tech Rehearsal) records its charges per app (qa-ux,
2026-12-08). Before this, a TR charge reached app_entitlements and no
revenue record, so the Portfolio showed TR at $0 in. Every plan transaction
is now one app_purchases row with Apple's price; a refund marks that one
transaction; Shoulder Surf's subscription_events stays untouched."""
from tests.test_tr_plan import (  # noqa: F401
    MONTHLY, OTID, _future, _ms, _notify, _q, _signed_in,
)


def _charges(db):
    return _q(db, "SELECT transaction_id, app_id, product_id, price_milli, currency, "
                  "environment, revoked_at FROM app_purchases ORDER BY transaction_id")


def test_a_plan_purchase_and_renewal_each_record_one_charge(client, tmp_db_path, monkeypatch):
    uid, _ = _signed_in(tmp_db_path)
    paid = {"price": 9990, "currency": "USD"}
    _notify(client, monkeypatch, "SUBSCRIBED", token=uid, expires=_future(30), extra=paid)
    _notify(client, monkeypatch, "DID_CHANGE_RENEWAL_STATUS", token=uid, expires=_future(30),
            extra=paid)                                  # same transaction: no second row
    _notify(client, monkeypatch, "DID_RENEW", token=uid, expires=_future(60),
            extra={**paid, "transactionId": "2000001299990002"})
    rows = _charges(tmp_db_path)
    assert [(r["transaction_id"], r["app_id"], r["price_milli"]) for r in rows] == [
        (OTID + "9", "techrehearsal", 9990), ("2000001299990002", "techrehearsal", 9990)]
    assert _q(tmp_db_path, "SELECT COUNT(*) AS n FROM subscription_events") == [{"n": 0}]


def test_a_free_trial_is_recorded_at_zero(client, tmp_db_path, monkeypatch):
    uid, _ = _signed_in(tmp_db_path)
    _notify(client, monkeypatch, "SUBSCRIBED", token=uid, expires=_future(7),
            extra={"price": 0, "currency": "USD", "offerType": 1,
                   "offerDiscountType": "FREE_TRIAL"})
    assert [r["price_milli"] for r in _charges(tmp_db_path)] == [0]


def test_a_refund_marks_only_the_refunded_transaction(client, tmp_db_path, monkeypatch):
    uid, _ = _signed_in(tmp_db_path)
    paid = {"price": 9990, "currency": "USD"}
    _notify(client, monkeypatch, "SUBSCRIBED", token=uid, expires=_future(30), extra=paid)
    _notify(client, monkeypatch, "DID_RENEW", token=uid, expires=_future(60),
            extra={**paid, "transactionId": "2000001299990002"})
    _notify(client, monkeypatch, "REFUND", token=uid, expires=_future(60),
            extra={**paid, "transactionId": "2000001299990002"})
    rows = {r["transaction_id"]: r for r in _charges(tmp_db_path)}
    assert rows[OTID + "9"]["revoked_at"] is None
    assert rows["2000001299990002"]["revoked_at"] is not None
    _notify(client, monkeypatch, "REFUND_REVERSED", token=uid, expires=_future(60),
            extra={**paid, "transactionId": "2000001299990002"})
    assert {r["transaction_id"]: r for r in _charges(tmp_db_path)}[
        "2000001299990002"]["revoked_at"] is None


def test_a_notification_with_no_price_records_nothing(client, tmp_db_path, monkeypatch):
    """No price is 'Apple did not say', never free."""
    uid, _ = _signed_in(tmp_db_path)
    _notify(client, monkeypatch, "SUBSCRIBED", token=uid, expires=_future(30))
    assert _charges(tmp_db_path) == []


def test_a_signed_verify_receipt_records_the_charge_once(client, tmp_db_path, monkeypatch):
    from app.services import receipt_verification as _rv
    uid, hdr = _signed_in(tmp_db_path)
    payload = {"bundleId": "com.weirtech.techrehearsal", "originalTransactionId": OTID,
               "transactionId": OTID, "environment": "Sandbox", "productId": MONTHLY,
               "expiresDate": _ms(_future()), "price": 9990, "currency": "USD"}
    monkeypatch.setattr(_rv, "verify_signed_transaction", lambda jws, bundle_ids: payload)
    body = {"product_id": MONTHLY, "transaction_id": OTID, "signed_transaction": "x.y.z"}
    assert client.post("/v1/verify-receipt", json=body, headers=hdr).status_code == 200
    assert client.post("/v1/verify-receipt", json=body, headers=hdr).status_code == 200
    rows = _charges(tmp_db_path)
    assert [(r["transaction_id"], r["price_milli"], r["currency"], r["environment"])
            for r in rows] == [(OTID, 9990, "USD", "Sandbox")]


def _verify(client, hdr, monkeypatch, txn=OTID, purchase_ms=None):
    from app.services import receipt_verification as _rv
    payload = {"bundleId": "com.weirtech.techrehearsal", "originalTransactionId": OTID,
               "transactionId": txn, "environment": "Sandbox", "productId": MONTHLY,
               "expiresDate": _ms(_future()), "price": 9990, "currency": "USD"}
    if purchase_ms is not None:
        payload["purchaseDate"] = purchase_ms
    monkeypatch.setattr(_rv, "verify_signed_transaction", lambda jws, bundle_ids: payload)
    body = {"product_id": MONTHLY, "transaction_id": txn, "signed_transaction": "x.y.z"}
    r = client.post("/v1/verify-receipt", json=body, headers=hdr)
    assert r.status_code == 200, r.text


def test_verify_receipt_dates_the_charge_by_apples_signed_purchase_date(
        client, tmp_db_path, monkeypatch):
    """QA on #1319: TR verifies at every launch, so a charge must be dated by
    Apple's purchaseDate, never by the day the client called."""
    _, hdr = _signed_in(tmp_db_path)
    _verify(client, hdr, monkeypatch, purchase_ms=1_762_000_000_000)          # 2025-11-01
    assert _q(tmp_db_path, "SELECT purchased_at FROM app_purchases")[0][
        "purchased_at"].startswith("2025-11")


def test_a_signed_date_fills_an_undated_row_and_nothing_else(client, tmp_db_path, monkeypatch):
    uid, hdr = _signed_in(tmp_db_path)
    _verify(client, hdr, monkeypatch)                                         # no purchaseDate
    row = _q(tmp_db_path, "SELECT purchased_at, price_milli FROM app_purchases")[0]
    assert row["purchased_at"] is None
    _notify(client, monkeypatch, "DID_RENEW", token=uid, expires=_future(30),
            extra={"transactionId": OTID, "price": 1, "currency": "USD",
                   "purchaseDate": 1_762_000_000_000})
    row = _q(tmp_db_path, "SELECT purchased_at, price_milli FROM app_purchases")[0]
    assert row["purchased_at"].startswith("2025-11") and row["price_milli"] == 9990


def test_re_verifying_a_refunded_transaction_never_un_revokes_it(client, tmp_db_path, monkeypatch):
    uid, hdr = _signed_in(tmp_db_path)
    _verify(client, hdr, monkeypatch, purchase_ms=1_762_000_000_000)
    _notify(client, monkeypatch, "REFUND", token=uid, expires=_future(30),
            extra={"transactionId": OTID, "price": 9990, "currency": "USD"})
    assert _q(tmp_db_path, "SELECT revoked_at FROM app_purchases")[0]["revoked_at"]
    _verify(client, hdr, monkeypatch, purchase_ms=1_762_000_000_000)
    row = _q(tmp_db_path, "SELECT revoked_at, price_milli FROM app_purchases")[0]
    assert row["revoked_at"] is not None and row["price_milli"] == 9990


def test_case_stats_counts_a_charge_with_no_signed_date_yet(client, tmp_db_path, monkeypatch):
    """QA on #1319: a NULL purchased_at row is counted by recorded_at, as
    Portfolio does, instead of dropping out of ?app=techrehearsal."""
    _, hdr = _signed_in(tmp_db_path)
    _verify(client, hdr, monkeypatch)                                         # no purchaseDate
    assert _q(tmp_db_path, "SELECT purchased_at FROM app_purchases") == [{"purchased_at": None}]
    r = client.get("/webhooks/admin/telemetry/cases?days=30&app=techrehearsal",
                   headers={"X-Admin-Key": "test-admin-key"})
    assert r.status_code == 200, r.text
    block = r.json()["apps"][0]
    assert block["app_id"] == "techrehearsal" and block["purchases"]["count"] == 1
