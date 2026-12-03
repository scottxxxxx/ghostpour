"""Offer-code redemptions are not trials (2026-07-28): StoreKit reports a
free offer code's payment mode as freeTrial, so the client sends
is_trial=true, and gifted Pro accounts rendered 'Trial Usage' with the
$5.10 trial cap. The offer reference name distinguishes: offer_id present
without an introductory offer_type unmarks the trial. A genuine intro
trial (no offer_id) keeps it.
"""

import sqlite3


def _user_row(db_path, user_id):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT tier, is_trial FROM users WHERE id = ?",
            (user_id,)).fetchone()
    finally:
        conn.close()


def test_offer_code_redemption_is_not_a_trial(client, free_user, tmp_db_path):
    r = client.post("/v1/verify-receipt", json={
        "product_id": "com.weirtech.shouldersurf.sub.pro.monthly",
        "transaction_id": "2000001211148772",
        "is_trial": True,
        "offer_id": "friend-test-offer",
    }, headers=free_user["headers"])
    assert r.status_code == 200, r.text
    tier, is_trial = _user_row(tmp_db_path, free_user["user_id"])
    assert tier == "pro"
    assert is_trial == 0


def test_genuine_intro_trial_still_marks_trial(client, free_user, tmp_db_path):
    r = client.post("/v1/verify-receipt", json={
        "product_id": "com.weirtech.shouldersurf.sub.plus.monthly",
        "transaction_id": "2000001198031298",
        "is_trial": True,
        "offer_type": "introductory",
        "offer_price": 0,
    }, headers=free_user["headers"])
    assert r.status_code == 200, r.text
    tier, is_trial = _user_row(tmp_db_path, free_user["user_id"])
    assert tier == "plus"
    assert is_trial == 1


def _last_event(db_path, user_id):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT event_type, from_tier, to_tier, subtype FROM subscription_events "
            "WHERE user_id = ? ORDER BY recorded_at DESC LIMIT 1", (user_id,)).fetchone()
    finally:
        conn.close()


def test_trial_converting_on_the_same_tier_is_a_renewal(client, free_user, tmp_db_path):
    """Prod 2026-12-02: the first paid month after a Plus trial. Apple's
    DID_RENEW path labels it "renewed"; this path labelled it "subscribed",
    which the acquisition report's `paid` count does not read."""
    base = {"product_id": "com.weirtech.shouldersurf.sub.plus.monthly",
            "transaction_id": "2000001198031298"}
    client.post("/v1/verify-receipt", json={**base, "is_trial": True, "offer_type": "introductory",
                                            "offer_price": 0}, headers=free_user["headers"])
    r = client.post("/v1/verify-receipt", json={**base, "is_trial": False},
                    headers=free_user["headers"])
    assert r.status_code == 200, r.text
    assert _user_row(tmp_db_path, free_user["user_id"]) == ("plus", 0)
    assert _last_event(tmp_db_path, free_user["user_id"]) == ("renewed", "plus", "plus", "conversion")


def test_trial_converting_to_a_higher_tier_is_an_upgrade(client, free_user, tmp_db_path):
    client.post("/v1/verify-receipt", json={
        "product_id": "com.weirtech.shouldersurf.sub.plus.monthly",
        "transaction_id": "2000001198031298", "is_trial": True,
        "offer_type": "introductory", "offer_price": 0}, headers=free_user["headers"])
    r = client.post("/v1/verify-receipt", json={
        "product_id": "com.weirtech.shouldersurf.sub.pro.monthly",
        "transaction_id": "2000001198031299", "is_trial": False}, headers=free_user["headers"])
    assert r.status_code == 200, r.text
    assert _last_event(tmp_db_path, free_user["user_id"]) == ("upgraded", "plus", "pro", "conversion")
