"""R3 on #1312: the Apple rows of by_store must sum to the headline, for
every state classify_status can return, not only auto-renew-on ones."""
import asyncio

import aiosqlite

from app.services import subscriptions as subs


def _truth(db_path, setup):
    async def go():
        db = await aiosqlite.connect(db_path)
        db.row_factory = aiosqlite.Row
        try:
            await setup(db)
            return await subs.subscription_truth(db)
        finally:
            await db.close()
    return asyncio.run(go())


async def _status(db, otid, *, price, offer_type=None, disc=None, ars=1, status=1, tier="plus"):
    await subs.upsert_subscription_status(
        db, original_transaction_id=otid, source="assn", user_id="u-" + otid, product_id="p",
        tier=tier, environment="Production", status=status, auto_renew_status=ars,
        offer_type=offer_type, offer_discount_type=disc, price_paid=price, currency="USD")


def test_a_cancelled_trial_is_not_counted_as_auto_renew_on(client, tmp_db_path):
    async def setup(db):
        await _status(db, "t1", price=0.0, offer_type=1, disc="FREE_TRIAL", ars=1)
        await _status(db, "t2", price=0.0, offer_type=1, disc="FREE_TRIAL", ars=0)
    t = _truth(tmp_db_path, setup)
    apple = [r for r in t["by_store"] if r["store"] == "apple"]
    # PR claim: Apple rows' trialing sums to the headline trialing_auto_renew_on.
    assert t["trialing_auto_renew_on"] == 1
    assert sum(r["trialing"] for r in apple) == t["trialing_auto_renew_on"]


def test_an_active_unpriced_subscription_is_not_lapsed(client, tmp_db_path):
    async def setup(db):
        await _status(db, "a1", price=None)          # active, Apple gave no price
    t = _truth(tmp_db_path, setup)
    assert t["by_state"] == {"active_unpriced": 1}
    apple = [r for r in t["by_store"] if r["store"] == "apple"]
    assert sum(r["lapsed"] for r in apple) == t["trials_lapsed"] + t["lapsed_other"] == 0
