"""An anonymous account gets no plan from an unsigned claim, whatever the
require_signed_transaction dial says (QA D1, 2026-12-08). From qa-backend's
adversarial suite, red on origin/main 30fb0e08: an anonymous mint plus an
unsigned verify-receipt bought Pro with no purchase and no device.
"""
import sqlite3
import uuid

from app.services import receipt_verification as RV

PRO = "com.weirtech.shouldersurf.sub.pro.monthly"
H = {"X-App-ID": "shouldersurf"}


def _anon(client):
    r = client.post("/auth/anonymous", json={"install_id": str(uuid.uuid4())}, headers=H)
    assert r.status_code == 200, r.text
    return {**H, "Authorization": f"Bearer {r.json()['access_token']}"}


def _tier_of_token(client, tmp_db_path, auth):
    c = sqlite3.connect(tmp_db_path)
    try:
        from app.models.user import ANONYMOUS_SUB_PREFIX
        return c.execute("SELECT tier FROM users WHERE apple_sub LIKE ? ORDER BY rowid DESC LIMIT 1",
                         (ANONYMOUS_SUB_PREFIX + "%",)).fetchone()[0]
    finally:
        c.close()


def test_an_anonymous_unsigned_claim_is_refused_with_the_dial_off(client, tmp_db_path):
    auth = _anon(client)
    r = client.post("/v1/verify-receipt", json={"product_id": PRO,
                                                "transaction_id": "1234567890123456"}, headers=auth)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "receipt_unverified"
    assert _tier_of_token(client, tmp_db_path, auth) == "free"


def test_an_anonymous_sync_cannot_raise_the_plan(client, tmp_db_path):
    auth = _anon(client)
    r = client.post("/v1/sync-subscription", json={"active_product_id": PRO}, headers=auth)
    assert r.json().get("warning") == "purchase_not_verified", r.text
    assert _tier_of_token(client, tmp_db_path, auth) == "free"


def test_an_anonymous_signed_purchase_still_binds_the_plan(client, tmp_db_path, monkeypatch):
    """Control: a purchase Apple signed is the one way in, and it works."""
    monkeypatch.setattr(RV, "resolve_identity", lambda *a, **k: RV.TransactionIdentity(
        original_transaction_id="2000000000000099", transaction_id="2000000000000099",
        environment="Production", product_id=PRO, verified=True,
        money={"price_paid": 14.99, "currency": "USD", "offer_type": None,
               "offer_discount_type": None, "auto_renew_status": 1}))
    auth = _anon(client)
    r = client.post("/v1/verify-receipt", json={"product_id": PRO, "transaction_id": "2000000000000099",
                                                "signed_transaction": "x.y.z"}, headers=auth)
    assert r.status_code == 200, r.text
    assert _tier_of_token(client, tmp_db_path, auth) == "pro"


def test_a_signed_in_unsigned_claim_keeps_the_dials_behavior(client, free_user, tmp_db_path):
    """Unchanged: with the dial off a signed-in account's unsigned claim is
    still taken (that posture is the dial's, not this fix's)."""
    r = client.post("/v1/verify-receipt", json={"product_id": PRO,
                                                "transaction_id": "1234567890123458"},
                    headers=free_user["headers"])
    assert r.status_code == 200, r.text
