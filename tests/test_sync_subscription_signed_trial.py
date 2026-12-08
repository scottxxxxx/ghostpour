"""/v1/sync-subscription: Apple's signed offer decides trial or paid when GP
holds it, as on verify-receipt (#1288). qa round 2, 2026-12-08: a trial user
sending is_trial=false flipped to paid and had the allocation reset."""
import asyncio
import sqlite3

import aiosqlite
import pytest

from app.services import subscriptions as subs

PLUS = "com.weirtech.shouldersurf.sub.plus.monthly"
OTID = "9100000000000001"


def _set(db, uid, **cols):
    c = sqlite3.connect(db)
    c.execute(f"UPDATE users SET {', '.join(k + '=?' for k in cols)} WHERE id=?",
              (*cols.values(), uid))
    c.commit()
    c.close()


def _row(db, uid):
    c = sqlite3.connect(db)
    try:
        return c.execute("SELECT tier, is_trial, monthly_used_usd FROM users WHERE id=?",
                         (uid,)).fetchone()
    finally:
        c.close()


def _status(db, uid, **money):
    async def go():
        d = await aiosqlite.connect(db)
        try:
            await subs.upsert_subscription_status(
                d, original_transaction_id=OTID, source="assn", user_id=uid,
                product_id=PLUS, tier="plus", environment="Production", status=1, **money)
        finally:
            await d.close()
    asyncio.run(go())


TRIAL = {"offer_type": 1, "offer_discount_type": "FREE_TRIAL", "price_paid": 0.0}
PAID = {"offer_type": None, "offer_discount_type": None, "price_paid": 9.99}


def _trial_user(db, uid):
    _set(db, uid, tier="plus", is_trial=1, monthly_used_usd=1.5)


def _sync(client, user, is_trial):
    return client.post("/v1/sync-subscription", json={"active_product_id": PLUS,
                                                      "is_trial": is_trial},
                       headers=user["headers"])


def test_a_signed_trial_is_not_flipped_to_paid_by_the_client(client, free_user, tmp_db_path):
    uid = free_user["user_id"]
    _trial_user(tmp_db_path, uid)
    _status(tmp_db_path, uid, **TRIAL)
    r = _sync(client, free_user, False)
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "none"
    assert _row(tmp_db_path, uid) == ("plus", 1, 1.5)


def test_apples_paid_charge_converts_the_trial(client, free_user, tmp_db_path):
    """Control: once Apple recorded a paid period, the conversion applies."""
    uid = free_user["user_id"]
    _trial_user(tmp_db_path, uid)
    _status(tmp_db_path, uid, **PAID)
    r = _sync(client, free_user, False)
    assert r.json().get("trial_converted") is True, r.json()
    assert _row(tmp_db_path, uid) == ("plus", 0, 0.0)


def test_a_paid_subscriber_is_not_made_a_trial_by_the_client(client, free_user, tmp_db_path):
    uid = free_user["user_id"]
    _set(tmp_db_path, uid, tier="plus", is_trial=0)
    _status(tmp_db_path, uid, **PAID)
    assert _sync(client, free_user, True).json()["action"] == "none"
    assert _row(tmp_db_path, uid)[1] == 0


@pytest.mark.parametrize("money", [None, {"offer_type": None, "offer_discount_type": None,
                                          "price_paid": None}], ids=["no_row", "unsigned_row"])
def test_without_apples_word_the_client_is_still_taken(client, free_user, tmp_db_path, money):
    """Unchanged: no row, or a row an unsigned claim wrote, keeps the client's flag."""
    uid = free_user["user_id"]
    _trial_user(tmp_db_path, uid)
    if money is not None:
        _status(tmp_db_path, uid, **money)
    assert _sync(client, free_user, False).json().get("trial_converted") is True
    assert _row(tmp_db_path, uid)[1] == 0


def test_an_unsigned_row_does_not_speak_for_apple(client, free_user, tmp_db_path):
    """A row an unsigned claim wrote (offer and price NULL) is not Apple's
    word: the client's is_trial=true is taken, as before this change."""
    uid = free_user["user_id"]
    _set(tmp_db_path, uid, tier="plus", is_trial=0)
    _status(tmp_db_path, uid, offer_type=None, offer_discount_type=None, price_paid=None)
    assert _sync(client, free_user, True).json()["action"] == "updated"
    assert _row(tmp_db_path, uid)[1] == 1



@pytest.mark.parametrize("money", [
    {"offer_type": 1, "offer_discount_type": None, "price_paid": 0.0},          # price 0 only
    {"offer_type": 1, "offer_discount_type": "FREE_TRIAL", "price_paid": None},  # discount only
], ids=["price_zero_no_discount", "free_trial_no_price"])
def test_either_half_of_the_trial_rule_keeps_the_trial(client, free_user, tmp_db_path, money):
    """The shared rule, through sync-subscription: each half on its own is a
    trial, so the client's is_trial=false converts nothing."""
    uid = free_user["user_id"]
    _trial_user(tmp_db_path, uid)
    _status(tmp_db_path, uid, **money)
    r = _sync(client, free_user, False)
    assert r.status_code == 200 and r.json()["action"] == "none", r.json()
    assert _row(tmp_db_path, uid) == ("plus", 1, 1.5)

def test_both_routes_share_one_trial_rule():
    """verify-receipt and sync-subscription read the same function, so the
    rule can never drift between them again."""
    import inspect

    from app.routers import chat
    from app.services.subscriptions import is_signed_trial
    src = inspect.getsource(chat)
    assert src.count("is_signed_trial(") == 2
    assert is_signed_trial(1, "FREE_TRIAL", 0.0) and is_signed_trial(1, None, 0)
    assert is_signed_trial(1, "free_trial", 9.99)
    assert not is_signed_trial(1, "PAY_AS_YOU_GO", 4.99)
    assert not is_signed_trial(3, "FREE_TRIAL", 0) and not is_signed_trial(None, None, None)
