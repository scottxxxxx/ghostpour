"""When Apple signed the transaction, Apple's offer fields decide whether it
is a trial, not the client's is_trial (QA D5, 2026-12-08). From
qa-backend's adversarial suite, red on origin/main 30fb0e08.
"""
import sqlite3

import pytest

from app.services import receipt_verification as RV

PLUS = "com.weirtech.shouldersurf.sub.plus.monthly"
OTID = "7000000000000007"


def _row(db, uid):
    c = sqlite3.connect(db)
    try:
        return c.execute("SELECT tier, is_trial, monthly_cost_limit_usd FROM users WHERE id=?",
                         (uid,)).fetchone()
    finally:
        c.close()


def _identity(money):
    def resolve(*a, **k):
        return RV.TransactionIdentity(
            original_transaction_id=OTID, transaction_id=OTID, environment="Production",
            product_id=PLUS, verified=True, money=dict(money))
    return resolve


FREE_TRIAL = {"price_paid": 0.0, "currency": "USD", "offer_type": 1,
              "offer_discount_type": "FREE_TRIAL", "auto_renew_status": 1}
PAID = {"price_paid": 9.99, "currency": "USD", "offer_type": None,
        "offer_discount_type": None, "auto_renew_status": 1}
OFFER_CODE = {"price_paid": 0.0, "currency": "USD", "offer_type": 3,
              "offer_discount_type": "FREE_TRIAL", "auto_renew_status": 1}


def _post(client, headers, is_trial):
    body = {"product_id": PLUS, "transaction_id": OTID, "signed_transaction": "x.y.z"}
    if is_trial is not None:
        body["is_trial"] = is_trial
    return client.post("/v1/verify-receipt", json=body, headers=headers)


@pytest.mark.parametrize("client_says", [False, None, True])
def test_a_signed_free_trial_is_a_trial_whatever_the_client_says(
        client, free_user, tmp_db_path, monkeypatch, client_says):
    monkeypatch.setattr(RV, "resolve_identity", _identity(FREE_TRIAL))
    r = _post(client, free_user["headers"], client_says)
    assert r.status_code == 200, r.text
    tier, is_trial, limit = _row(tmp_db_path, free_user["user_id"])
    assert (tier, is_trial) == ("plus", 1) and limit != -1


@pytest.mark.parametrize("money", [PAID, OFFER_CODE], ids=["paid", "offer_code"])
def test_a_signed_paid_or_offer_code_period_is_never_a_trial(
        client, free_user, tmp_db_path, monkeypatch, money):
    monkeypatch.setattr(RV, "resolve_identity", _identity(money))
    assert _post(client, free_user["headers"], True).status_code == 200
    assert _row(tmp_db_path, free_user["user_id"])[1] == 0


def test_a_trial_cannot_be_flipped_to_paid_by_resending_the_receipt(
        client, free_user, tmp_db_path, monkeypatch):
    monkeypatch.setattr(RV, "resolve_identity", _identity(FREE_TRIAL))
    _post(client, free_user["headers"], True)
    assert _row(tmp_db_path, free_user["user_id"])[1] == 1
    _post(client, free_user["headers"], False)
    assert _row(tmp_db_path, free_user["user_id"])[1] == 1


def test_apples_paid_renewal_converts_the_trial(client, free_user, tmp_db_path, monkeypatch):
    """Control: the real conversion, a signed paid transaction, still converts."""
    monkeypatch.setattr(RV, "resolve_identity", _identity(FREE_TRIAL))
    _post(client, free_user["headers"], True)
    monkeypatch.setattr(RV, "resolve_identity", _identity(PAID))
    _post(client, free_user["headers"], False)
    assert _row(tmp_db_path, free_user["user_id"])[:2] == ("plus", 0)


INTRO_AT_ZERO = {"price_paid": 0.0, "currency": "USD", "offer_type": 1,
                 "offer_discount_type": None, "auto_renew_status": 1}
INTRO_PAID = {"price_paid": 4.99, "currency": "USD", "offer_type": 1,
              "offer_discount_type": "PAY_AS_YOU_GO", "auto_renew_status": 1}


def test_an_introductory_offer_at_price_zero_is_a_trial(client, free_user, tmp_db_path, monkeypatch):
    monkeypatch.setattr(RV, "resolve_identity", _identity(INTRO_AT_ZERO))
    assert _post(client, free_user["headers"], False).status_code == 200
    assert _row(tmp_db_path, free_user["user_id"])[1] == 1


def test_a_paid_introductory_offer_is_not_a_trial(client, free_user, tmp_db_path, monkeypatch):
    monkeypatch.setattr(RV, "resolve_identity", _identity(INTRO_PAID))
    assert _post(client, free_user["headers"], True).status_code == 200
    assert _row(tmp_db_path, free_user["user_id"])[1] == 0
