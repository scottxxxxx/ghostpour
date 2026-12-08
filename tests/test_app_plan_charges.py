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
