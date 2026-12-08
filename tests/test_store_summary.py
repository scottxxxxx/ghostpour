"""Store readiness on the Subscriptions truth (2026-12-08): counts and MRR by
store and app, a zero row for every store not selling yet, and the Apple rows
summing to the unchanged headline numbers."""
import asyncio

import aiosqlite

from app.services import subscriptions as subs


def _truth(db_path, setup=None):
    async def go():
        db = await aiosqlite.connect(db_path)
        db.row_factory = aiosqlite.Row
        try:
            if setup:
                await setup(db)
            return await subs.subscription_truth(db)
        finally:
            await db.close()
    return asyncio.run(go())


async def _status(db, otid, *, tier="plus", price=9.99, offer_type=None, disc=None,
                  env="Production", store="apple", app_id=None, status=1, ars=1):
    await subs.upsert_subscription_status(
        db, original_transaction_id=otid, source="assn", user_id="u-" + otid, product_id="p",
        tier=tier, environment=env, status=status, auto_renew_status=ars, offer_type=offer_type,
        offer_discount_type=disc, price_paid=price, currency="USD", store=store, app_id=app_id)


def test_an_empty_database_lays_out_every_store_at_zero(client, tmp_db_path):
    t = _truth(tmp_db_path)
    assert [r["store"] for r in t["by_store"]] == ["apple", "google_play", "amazon"]
    for r in t["by_store"]:
        assert (r["subscriptions"], r["paying_now"], r["mrr_recognized_usd"]) == (0, 0, 0.0)
    assert [r["net_factor"] for r in t["by_store"]] == [subs.APPLE_NET_FACTOR, None, None]
    assert [r["store"] for r in t["app_plans_by_store"]] == ["apple", "google_play", "amazon"]


def test_apple_rows_sum_to_the_unchanged_headline(client, tmp_db_path):
    async def setup(db):
        await _status(db, "1", tier="plus")
        await _status(db, "2", tier="pro", price=14.99)
        await _status(db, "3", price=0.0, offer_type=1, disc="FREE_TRIAL")
        await _status(db, "4", env="Sandbox")
    t = _truth(tmp_db_path, setup)
    apple = [r for r in t["by_store"] if r["store"] == "apple"]
    assert sum(r["paying_now"] for r in apple) == t["paying_now"] == 2
    assert round(sum(r["mrr_recognized_usd"] for r in apple), 2) == t["mrr_recognized_usd"] == 24.98
    assert round(sum(r["mrr_recognized_net_usd"] for r in apple), 2) == t["mrr_recognized_net_usd"]
    assert sum(r["trialing"] for r in apple) == t["trialing_auto_renew_on"] == 1
    assert sum(r["subscriptions"] for r in apple) == 3          # Sandbox is not counted
    assert {r["store"]: r["subscriptions"] for r in t["by_store"]}["google_play"] == 0


HEADLINE = ("paying_now", "trialing_auto_renew_on", "trialing_cancelled", "on_offer",
            "trials_lapsed", "billing_retry", "lapsed_other")


def test_apple_rows_sum_to_every_headline_field_in_every_state(client, tmp_db_path):
    """QA r3: one row per state classify_status can return, auto-renew off and
    a NULL price included, and each headline field is matched by its column."""
    async def setup(db):
        await _status(db, "pay")                                        # paying
        await _status(db, "payx", ars=0)                                # paying_cancelled
        await _status(db, "tr", price=0.0, offer_type=1, disc="FREE_TRIAL")
        await _status(db, "trx", price=0.0, offer_type=1, disc="FREE_TRIAL", ars=0)
        await _status(db, "of", price=0.0, offer_type=3)                # on_offer
        await _status(db, "ofx", price=0.0, offer_type=3, ars=0)        # offer_cancelled
        await _status(db, "trl", price=0.0, offer_type=1, disc="FREE_TRIAL", status=2)
        await _status(db, "br", status=3)                               # billing_retry
        await _status(db, "lp", status=2)                               # lapsed
        await _status(db, "ofl", price=0.0, offer_type=3, status=2)     # offer_lapsed
        await _status(db, "nop", price=None)                            # active_unpriced
        await _status(db, "nopx", price=None, ars=0)                    # active_unpriced
    t = _truth(tmp_db_path, setup)
    assert len(t["by_state"]) == 11 and sum(t["by_state"].values()) == 12
    apple = [r for r in t["by_store"] if r["store"] == "apple"]
    for f in HEADLINE:
        assert sum(r[f] for r in apple) == t[f], f
    assert sum(r["trialing"] for r in apple) == t["trialing_auto_renew_on"] == 1
    assert sum(r["lapsed"] for r in apple) == t["trials_lapsed"] + t["lapsed_other"] == 3
    assert sum(r["active_unpriced"] for r in apple) == t["by_state"]["active_unpriced"] == 2
    assert sum(r["subscriptions"] for r in apple) == 12


def test_a_non_apple_row_is_carried_with_unknown_net(client, tmp_db_path):
    async def setup(db):
        await _status(db, "g1", store="google_play", app_id="n400", tier="plus")
    t = _truth(tmp_db_path, setup)
    g = [r for r in t["by_store"] if r["store"] == "google_play"]
    assert g == [{"store": "google_play", "app_id": "n400", "subscriptions": 1, "paying_now": 1,
                  "trialing": 0, "on_offer": 0, "billing_retry": 0, "lapsed": 0,
                  "trialing_auto_renew_on": 0, "trialing_cancelled": 0, "trials_lapsed": 0,
                  "lapsed_other": 0, "active_unpriced": 0,
                  "mrr_recognized_usd": 9.99, "mrr_recognized_net_usd": None, "net_factor": None}]


def test_app_plans_are_counted_by_store(client, tmp_db_path):
    async def setup(db):
        now = "2026-12-08T00:00:00+00:00"
        for otid, store, env, status, exp in [
                ("a1", "apple", "Production", "active", "2999-01-01T00:00:00+00:00"),
                ("a2", "apple", "Production", "expired", None),
                ("g1", "google_play", "Production", "active", None),
                ("g2", "google_play", "Sandbox", "active", None)]:
            await db.execute(
                "INSERT INTO app_entitlements (app_id, original_transaction_id, user_id, product_id, "
                "status, expires_at, environment, created_at, updated_at, store) "
                "VALUES ('techrehearsal', ?, 'u', 'p', ?, ?, ?, ?, ?, ?)",
                (otid, status, exp, env, now, now, store))
        await db.commit()
    rows = {(r["store"], r["app_id"]): r for r in _truth(tmp_db_path, setup)["app_plans_by_store"]}
    assert rows[("apple", "techrehearsal")] == {"store": "apple", "app_id": "techrehearsal",
                                                "active_production": 1, "total": 2}
    assert rows[("google_play", "techrehearsal")]["active_production"] == 1
    assert rows[("google_play", "techrehearsal")]["total"] == 2
    assert rows[("amazon", None)] == {"store": "amazon", "app_id": None,
                                      "active_production": 0, "total": 0}


def test_headline_net_sums_each_store_at_its_own_factor(client, tmp_db_path, monkeypatch):
    """QA follow-up on #1312: net MRR is per-store gross times that store's
    factor, not Apple's factor over everything."""
    from app.services import app_registry
    monkeypatch.setattr(app_registry, "store_net_factor",
                        lambda s: {"apple": 0.85, "google_play": 0.70}.get(s))

    async def setup(db):
        await _status(db, "a1", tier="plus")                          # 9.99 apple
        await _status(db, "g1", tier="pro", price=14.99, store="google_play", app_id="n400")
    t = _truth(tmp_db_path, setup)
    assert t["mrr_recognized_usd"] == 24.98
    assert t["mrr_recognized_net_usd"] == round(9.99 * 0.85 + 14.99 * 0.70, 2)
    assert t["mrr_net_excludes_stores"] == []


def test_a_store_with_no_factor_is_left_out_of_net_and_named(client, tmp_db_path):
    async def setup(db):
        await _status(db, "a1", tier="plus")
        await _status(db, "z1", tier="pro", price=14.99, store="amazon", app_id="n400")
    t = _truth(tmp_db_path, setup)
    assert t["mrr_recognized_usd"] == 24.98                           # gross counts it
    assert t["mrr_recognized_net_usd"] == round(9.99 * subs.APPLE_NET_FACTOR, 2)
    assert t["mrr_net_excludes_stores"] == ["amazon"]


def test_apple_only_net_is_unchanged(client, tmp_db_path):
    async def setup(db):
        await _status(db, "1", tier="plus")
        await _status(db, "2", tier="pro", price=14.99, app_id="techrehearsal")
    t = _truth(tmp_db_path, setup)
    assert t["mrr_recognized_net_usd"] == round(24.98 * subs.APPLE_NET_FACTOR, 2)
    assert t["mrr_net_excludes_stores"] == []
