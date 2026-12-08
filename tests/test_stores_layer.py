"""The store-agnostic purchase layer (app/services/stores) and the `store`
column it adds.

The point of this layer is that Apple behaves EXACTLY as before. So most of
these tests compare the provider's answer with the answer the existing Apple
code gives for the same input, rather than with a value written down here,
and the end-to-end tests check the rows the unchanged Apple routes write.
"""
from __future__ import annotations

import asyncio
import sqlite3

import aiosqlite
import pytest

from app.services import receipt_verification as rv
from app.services import stores
from app.services.stores import catalog
from app.services.stores.apple import AppleProvider, apple_event

OTID = "2000001211148772"
TXN = "2000001216894003"
STORE_TABLES = ("subscription_events", "subscription_status", "purchases",
                "app_entitlements", "app_purchases")


# --- store ids -------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [
    ("apple", "apple"), (" App-Store ", "apple"), ("ios", "apple"),
    ("google_play", "google_play"), ("Google Play", "google_play"), ("android", "google_play"),
    ("amazon", "amazon"), ("fire-tv", "amazon"), ("Amazon Appstore", "amazon"),
    ("", None), ("steam", None), (None, None), (3, None),
])
def test_normalize_store(raw, want):
    assert stores.normalize_store(raw) == want


def test_only_apple_has_a_provider_in_this_change():
    stores._reset_for_tests()
    assert isinstance(stores.get_provider("apple"), AppleProvider)
    assert stores.get_provider("app_store") is stores.get_provider("apple")
    assert stores.get_provider("nope") is None
    st = {s["store"]: s for s in stores.status()}
    assert set(st) == {"apple", "google_play", "amazon"}
    assert st["apple"]["configured"] is True


# --- the migration ---------------------------------------------------------

def _columns(path, table):
    conn = sqlite3.connect(path)
    try:
        return {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def test_fresh_database_has_a_store_column_defaulting_to_apple(tmp_path):
    from app.database import init_db
    path = str(tmp_path / "fresh.db")
    asyncio.run(init_db(f"sqlite+aiosqlite:///{path}"))
    for t in STORE_TABLES:
        col = _columns(path, t).get("store")
        assert col is not None, t
        assert col[3] == 1 and col[4] == "'apple'", (t, col)  # NOT NULL, default 'apple'


def test_an_existing_row_reads_apple_after_the_migration(tmp_path):
    """A row written before the column existed is Apple's. Simulate the old
    schema by creating the table without `store`, writing a row, then running
    exactly the migration statements this change adds, twice."""
    from app.database import MIGRATIONS, _is_already_applied
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE subscription_events (id TEXT PRIMARY KEY, user_id TEXT)")
    conn.execute("INSERT INTO subscription_events VALUES ('e1', 'u1')")
    conn.commit()
    ours = [m for m in MIGRATIONS if isinstance(m, str) and "ADD COLUMN store " in m]
    assert len(ours) == len(STORE_TABLES)
    for _ in range(2):  # idempotent: the second pass is "already applied"
        for sql in ours:
            if "subscription_events" not in sql:
                continue
            try:
                conn.execute(sql)
            except sqlite3.OperationalError as e:
                assert _is_already_applied(e), e
    assert conn.execute("SELECT store FROM subscription_events").fetchone() == ("apple",)
    conn.close()


def test_writers_default_to_apple_and_accept_another_store(tmp_path):
    from app.database import init_db
    from app.services import app_entitlements, app_purchases, subscriptions
    path = str(tmp_path / "w.db")
    asyncio.run(init_db(f"sqlite+aiosqlite:///{path}"))

    async def go():
        async with aiosqlite.connect(path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("INSERT INTO users (id, apple_sub, tier, created_at, updated_at) "
                             "VALUES ('u1', 's1', 'free', 'now', 'now')")
            await subscriptions.record_subscription_event(
                db, user_id="u1", event_type="subscribed", to_tier="plus")
            await subscriptions.record_subscription_event(
                db, user_id="u1", event_type="subscribed", to_tier="plus", store="google_play")
            await subscriptions.upsert_subscription_status(
                db, original_transaction_id=OTID, source="assn")
            await subscriptions.upsert_subscription_status(
                db, original_transaction_id="gp-token", source="rtdn", store="google_play")
            await app_entitlements.record(
                db, app_id="techrehearsal", user_id="u1", original_transaction_id=OTID,
                product_id="p", expires_at=None, trial=False, environment=None,
                transaction_id=None, source="verify_receipt")
            await app_purchases.record_notification(
                db, app_id="n400", bundle_id="b", notification_type="ONE_TIME_CHARGE",
                transaction_info={"transactionId": "t1"}, environment="Production")
            await app_purchases.record_notification(
                db, app_id="n400", bundle_id="b", notification_type="ONE_TIME_CHARGE",
                transaction_info={"transactionId": "t2"}, environment="Production",
                store="google_play")
    asyncio.run(go())
    conn = sqlite3.connect(path)
    try:
        assert sorted(r[0] for r in conn.execute("SELECT store FROM subscription_events")) == [
            "apple", "google_play"]
        assert dict(conn.execute("SELECT original_transaction_id, store FROM subscription_status")) == {
            OTID: "apple", "gp-token": "google_play"}
        assert conn.execute("SELECT store FROM app_entitlements").fetchone() == ("apple",)
        assert dict(conn.execute("SELECT transaction_id, store FROM app_purchases")) == {
            "t1": "apple", "t2": "google_play"}
    finally:
        conn.close()


def test_verify_receipt_still_writes_apple_rows(client, free_user, tmp_db_path):
    """The unchanged Apple route, end to end: its rows land as 'apple'."""
    r = client.post("/v1/verify-receipt", json={
        "product_id": "com.weirtech.shouldersurf.sub.pro.monthly",
        "transaction_id": OTID,
    }, headers=free_user["headers"])
    assert r.status_code == 200, r.text
    conn = sqlite3.connect(tmp_db_path)
    try:
        stores_seen = {row[0] for row in conn.execute(
            "SELECT store FROM subscription_events WHERE user_id = ?", (free_user["user_id"],))}
    finally:
        conn.close()
    assert stores_seen == {"apple"}


# --- product mapping -------------------------------------------------------

def _legacy_tier_map(tier_config):
    """The mapping apple_webhooks built before this change, copied verbatim
    so the shared implementation is compared with what it replaced."""
    mapping = {}
    for name, tier in tier_config.tiers.items():
        for product_id in tier.all_product_ids.values():
            if product_id:
                mapping[product_id] = name
    return mapping


def test_tier_map_is_identical_to_the_one_it_replaced():
    from app.config import get_settings
    from app.models.tier import load_tier_config
    tc = load_tier_config(get_settings().tier_config_path)
    assert catalog.tier_product_map(tc) == _legacy_tier_map(tc)
    assert catalog.tier_product_map() == _legacy_tier_map(tc)
    assert catalog.tier_product_map(tc)  # not vacuously equal


def test_apple_products_map_like_the_webhook_routes_them():
    from app.routers.config import load_apps
    from app.services import unlocks
    apps = load_apps()
    p = AppleProvider()
    unlock_pid = next(iter(unlocks.products()))
    assert p.map_product(unlock_pid).kind == "unlock"
    m = p.map_product("com.weirtech.techrehearsal.sub.monthly", apps_registry=apps)
    assert (m.kind, m.app_id, m.plan) == ("app_plan", "techrehearsal", "paid")
    m = p.map_product("com.weirtech.shouldersurf.sub.pro.monthly")
    assert (m.kind, m.tier) == ("tier", "pro")
    assert p.map_product("com.unknown").kind == "unknown"
    assert p.map_product(None).kind == "unknown"


def test_a_non_apple_product_maps_only_through_an_explicit_alias():
    registry = {"apps": {"techrehearsal": {
        "entitlement_products": {"com.weirtech.techrehearsal.sub.monthly": "paid"},
        "stores": {"google_play": {"products": {
            "tr_monthly": "com.weirtech.techrehearsal.sub.monthly"}}}}}}
    m = catalog.map_product("google_play", "tr_monthly", apps_registry=registry)
    assert (m.kind, m.app_id, m.canonical_product_id) == (
        "app_plan", "techrehearsal", "com.weirtech.techrehearsal.sub.monthly")
    # The Apple id itself, sent as a Google product, grants nothing.
    assert catalog.map_product(
        "google_play", "com.weirtech.techrehearsal.sub.monthly",
        apps_registry=registry).kind == "unknown"
    # And the alias is per store.
    assert catalog.map_product("amazon", "tr_monthly", apps_registry=registry).kind == "unknown"


# --- Apple provider vs the existing Apple code -----------------------------

_SIGNED = {
    "bundleId": "com.test.app", "originalTransactionId": OTID, "transactionId": TXN,
    "productId": "com.weirtech.shouldersurf.sub.pro.monthly", "environment": "Sandbox",
    "type": "Auto-Renewable Subscription", "expiresDate": 4102444800000,
    "purchaseDate": 1764547200000, "price": 14990, "currency": "USD",
    "offerDiscountType": "FREE_TRIAL", "offerType": 1, "appAccountToken": "abc",
}


def test_provider_verification_agrees_with_resolve_identity(monkeypatch, app_env):
    from app.config import get_settings
    from app.services import apple_notifications
    monkeypatch.setattr(apple_notifications, "decode_and_verify_jws",
                        lambda jws, bundle_id: dict(_SIGNED))

    class Body:
        signed_transaction = "j.w.s"

    ident = rv.resolve_identity(Body(), get_settings(), {})
    vp = asyncio.run(AppleProvider().verify_purchase(
        stores.PurchaseClaim(store="apple", token="j.w.s")))
    assert ident.verified is True
    assert (vp.purchase_id, vp.transaction_id, vp.product_id, vp.environment, vp.expires_at) == (
        ident.original_transaction_id, ident.transaction_id, ident.product_id,
        ident.environment, ident.expires_at)
    assert vp.price_paid == ident.money["price_paid"] == 14.99
    assert vp.currency == ident.money["currency"]
    assert (vp.store, vp.kind, vp.entitled, vp.is_trial, vp.app_ref, vp.account_ref) == (
        "apple", "subscription", True, True, "com.test.app", "abc")


def test_provider_refuses_what_resolve_identity_refuses(monkeypatch, app_env):
    from app.services import apple_notifications
    monkeypatch.setattr(apple_notifications, "decode_and_verify_jws",
                        lambda jws, bundle_id: {**_SIGNED, "bundleId": "com.someoneelse"})
    with pytest.raises(stores.StoreError) as e:
        asyncio.run(AppleProvider().verify_purchase(
            stores.PurchaseClaim(store="apple", token="j.w.s")))
    assert e.value.reason == "signature_rejected"


def test_an_expired_or_revoked_transaction_is_not_entitled(monkeypatch, app_env):
    from app.services import apple_notifications
    for extra in ({"expiresDate": 1000}, {"revocationDate": 1764547200000}):
        monkeypatch.setattr(apple_notifications, "decode_and_verify_jws",
                            lambda jws, bundle_id, extra=extra: {**_SIGNED, **extra})
        vp = asyncio.run(AppleProvider().verify_purchase(
            stores.PurchaseClaim(store="apple", token="j.w.s")))
        assert vp.entitled is False, extra


def test_lookup_needs_the_server_api_and_checks_the_bundle(monkeypatch, app_env):
    from app.services import app_store_server_api as assa
    p = AppleProvider()
    claim = stores.PurchaseClaim(store="apple", purchase_id=OTID)
    monkeypatch.setattr(assa, "is_configured", lambda: False)
    with pytest.raises(stores.StoreError) as e:
        asyncio.run(p.verify_purchase(claim))
    assert e.value.reason == "lookup_not_configured"

    monkeypatch.setattr(assa, "is_configured", lambda: True)

    async def state(otid, bundle="com.test.app"):
        return {"entitled": True, "status": 1, "product_id": "x", "bundle_id": bundle,
                "original_transaction_id": otid, "environment": "Production",
                "transaction_id": TXN, "transactions": [{}]}
    monkeypatch.setattr(assa, "get_subscription_state", state)
    vp = asyncio.run(p.verify_purchase(claim))
    assert (vp.purchase_id, vp.entitled, vp.environment, vp.is_test) == (OTID, True, "Production", False)
    assert "transactions" not in vp.raw

    async def foreign(otid):
        return await state(otid, bundle="com.other")
    monkeypatch.setattr(assa, "get_subscription_state", foreign)
    with pytest.raises(stores.StoreError) as e:
        asyncio.run(p.verify_purchase(claim))
    assert e.value.reason == "foreign_bundle"


@pytest.mark.parametrize("t,s,want", [
    ("SUBSCRIBED", "INITIAL_BUY", "purchased"), ("SUBSCRIBED", "RESUBSCRIBE", "purchased"),
    ("ONE_TIME_CHARGE", None, "purchased"), ("DID_RENEW", None, "renewed"),
    ("DID_RENEW", "BILLING_RECOVERY", "recovered"),
    ("DID_CHANGE_RENEWAL_STATUS", "AUTO_RENEW_DISABLED", "canceled"),
    ("DID_CHANGE_RENEWAL_STATUS", "AUTO_RENEW_ENABLED", "renewal_on"),
    ("DID_FAIL_TO_RENEW", "GRACE_PERIOD", "grace_period"),
    ("DID_FAIL_TO_RENEW", None, "billing_retry"), ("EXPIRED", "VOLUNTARY", "expired"),
    ("GRACE_PERIOD_EXPIRED", None, "expired"), ("REVOKE", None, "revoked"),
    ("REFUND", None, "refunded"), ("DID_CHANGE_RENEWAL_PREF", "UPGRADE", "changed"),
    ("TEST", None, "test"), ("PRICE_INCREASE", None, "other"),
])
def test_apple_event_mapping(t, s, want):
    assert apple_event(t, s) == want


def test_parse_notification_wraps_decode_notification(monkeypatch, app_env):
    from app.services import apple_notifications
    seen = {}

    def fake(signed, bundle_id):
        seen["signed"] = signed
        return {"notificationType": "DID_RENEW", "subtype": None, "signedDate": 1764547200000,
                "data": {"bundleId": "com.test.app", "environment": "Production",
                         "signedTransactionInfo": dict(_SIGNED)}}
    monkeypatch.setattr(apple_notifications, "decode_notification", fake)
    n = asyncio.run(AppleProvider().parse_notification({"signedPayload": "x.y.z"}))
    assert seen["signed"] == "x.y.z"
    assert (n.store, n.event, n.raw_type, n.purchase_id, n.product_id, n.app_ref, n.is_test) == (
        "apple", "renewed", "DID_RENEW", OTID, _SIGNED["productId"], "com.test.app", False)

    def bad(signed, bundle_id):
        raise apple_notifications.AppleJWSError("nope")
    monkeypatch.setattr(apple_notifications, "decode_notification", bad)
    with pytest.raises(stores.StoreError):
        asyncio.run(AppleProvider().parse_notification({"signedPayload": "x.y.z"}))
    with pytest.raises(stores.StoreError):
        asyncio.run(AppleProvider().parse_notification(b"not json"))


def test_subscription_status_carries_app_and_store_to_the_admin_rows(tmp_path):
    from app.database import init_db
    from app.services import subscriptions
    path = str(tmp_path / "s.db")
    asyncio.run(init_db(f"sqlite+aiosqlite:///{path}"))
    assert "app_id" in _columns(path, "subscription_status")

    async def go():
        async with aiosqlite.connect(path) as db:
            db.row_factory = aiosqlite.Row
            await subscriptions.upsert_subscription_status(
                db, original_transaction_id=OTID, source="assn", environment="Production")
            await subscriptions.upsert_subscription_status(
                db, original_transaction_id="gp-token", source="rtdn", store="google_play",
                app_id="techrehearsal", environment="Production")
            # A later write with no app keeps the one on file.
            await subscriptions.upsert_subscription_status(
                db, original_transaction_id="gp-token", source="rtdn", store="google_play")
            return await subscriptions.subscription_truth(db)
    truth = asyncio.run(go())
    got = {s["original_transaction_id"]: (s["store"], s["app_id"]) for s in truth["subscribers"]}
    assert got == {OTID: ("apple", None), "gp-token": ("google_play", "techrehearsal")}
