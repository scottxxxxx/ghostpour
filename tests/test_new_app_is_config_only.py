"""Adding an app is config, not code: the proof (Scott's core ask, 2026-12-08).

A fictional app, `demoapp`, is added to a COPY of the real config/apps.yml
and nothing else changes: no code edit, no import patch, no monkeypatched
constant. It sells one subscription on Google Play and on Amazon, has an
Apple bundle id, an entitlement-shaped budget and the anonymous door. Every
surface a new app touches is then driven through the real app:

    routing     X-App-ID folding, config dir, usage attribution
    accounts    the anonymous door, namespaced apart from Shoulder Surf
    stores      Google Play verify (mocked Google), Amazon verify when the
                Amazon provider is on this branch
    plan        /v1/entitlement reads the store-granted row
    caps        the entitlement budget gate refuses over the cap, and the
                app stays off the shared Shoulder Surf meter
    admin       /admin/apps, subscription truth by store, net MRR,
                Portfolio, when those are on this branch
    telemetry   pings land under the app and the admin filter finds them
    deletion    deleting from demoapp takes demoapp's rows only

Surfaces that live in PRs not yet on main skip with the PR named, rather
than pass vacuously. Everything external is mocked; no network, no model.
"""
from __future__ import annotations

import copy
import importlib.util
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from tests.conftest import _insert_user, _jwt_token, chat_request

APP = "demoapp"
HDR = {"X-App-ID": APP}
SS = {"X-App-ID": "shouldersurf"}
BUNDLE = "com.example.demoapp"
PLAY_PKG = "com.example.demoapp.android"
AMAZON_PKG = "com.example.demoapp.fire"
MONTHLY = "com.example.demoapp.sub.monthly"
PLAY_SKU = "demo_monthly"
AMAZON_SKU = "com.example.demoapp.monthly.fire"
FREE_CAP, PAID_CAP = 0.50, 5.00
MOCK_TEXT = "Test response from mock provider."

DEMOAPP = {
    "dir": APP,
    "label": "Demo App",
    "display_name": "Demo App",
    "platforms": ["android", "fire_tv"],
    "anonymous_accounts": True,
    "bundle_id": BUNDLE,
    "stores": {
        "google_play": {"package_name": PLAY_PKG, "products": {PLAY_SKU: MONTHLY}},
        "amazon": {"package_name": AMAZON_PKG, "products": {AMAZON_SKU: MONTHLY}},
    },
    "entitlement_products": {MONTHLY: "paid"},
    "budget": {
        "enabled": True,
        "shape": "entitlement",
        "monthly_cost_limit_usd": {"free": FREE_CAP, "paid": PAID_CAP},
        "own_account_meter": True,
    },
}
NET = {"google_play": 0.85, "amazon": 0.80}


def _has(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:
        return False


@pytest.fixture
def registry(monkeypatch, tmp_path):
    """The real apps.yml plus demoapp, written to a temp file and loaded
    through the real loader."""
    from app.routers import config as config_router
    doc = yaml.safe_load(Path(config_router._APPS_PATH).read_text())
    doc["apps"][APP] = copy.deepcopy(DEMOAPP)
    for store, factor in NET.items():
        doc.setdefault("stores", {}).setdefault(store, {})["net_factor"] = factor
    path = tmp_path / "apps.yml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    monkeypatch.setattr(config_router, "_APPS_PATH", path)
    monkeypatch.setattr(config_router, "_apps_cache", None)
    loaded = config_router.load_apps(force=True)
    assert APP in loaded["apps"], "the temp apps.yml did not load"
    yield loaded
    monkeypatch.setattr(config_router, "_apps_cache", None)


@pytest.fixture
def demo(registry, client):
    """The real app, started with demoapp registered."""
    return client


def _q(db, sql, params=()):
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, params)]
    finally:
        c.close()


def _exec(db, sql, params=()):
    c = sqlite3.connect(db)
    try:
        c.execute(sql, params)
        c.commit()
    finally:
        c.close()


def _user(db, user_id="demo-user", used=0.0, limit=0.35):
    _insert_user(db, user_id=user_id, tier="free", monthly_limit=limit, monthly_used=used)
    return user_id, {"Authorization": f"Bearer {_jwt_token(user_id)}"}


def _spend(db, user_id, usd, app_id=APP):
    _exec(db, "INSERT INTO usage_log (id, user_id, provider, model, request_timestamp, "
              "estimated_cost_usd, app_id) VALUES (?, ?, 'anthropic', 'm', ?, ?, ?)",
          (str(uuid.uuid4()), user_id, datetime.now(timezone.utc).isoformat(), usd, app_id))


def _chat(client, hdr):
    return client.post("/v1/chat", headers={**hdr, **HDR},
                       json=chat_request(user_content="hello"))


def _paid_row(db, user_id, store="google_play"):
    """An active demoapp plan, the row a verified store purchase writes."""
    now = datetime.now(timezone.utc)
    _exec(db, "INSERT INTO app_entitlements (app_id, user_id, original_transaction_id, "
              "product_id, status, expires_at, created_at, updated_at, store) "
              "VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?)",
          (APP, user_id, f"otid-{uuid.uuid4()}", MONTHLY,
           now.replace(year=now.year + 1).isoformat(), now.isoformat(), now.isoformat(), store))


# --- routing -----------------------------------------------------------------

def test_the_registry_answers_for_demoapp(registry):
    from app.request_context import normalize_app_id
    from app.routers.config import resolve_app_dir
    from app.services import app_registry
    spec = app_registry.get_app(APP)
    assert spec is not None and spec.display_name == "Demo App"
    assert spec.store_package("google_play") == PLAY_PKG
    assert spec.store_package("amazon") == AMAZON_PKG
    assert spec.store_package("apple") == BUNDLE
    assert app_registry.app_for_bundle(BUNDLE) == APP
    assert normalize_app_id(" DemoApp ") == APP
    assert resolve_app_dir("DEMOAPP") == APP
    assert app_registry.store_net_factor("google_play") == NET["google_play"]
    assert app_registry.store_net_factor("amazon") == NET["amazon"]
    assert APP in app_registry.anonymous_apps()
    assert not app_registry.is_default_app(APP)


def test_admin_apps_lists_demoapp_with_its_stores(demo):
    r = demo.get("/webhooks/admin/apps", headers={"X-Admin-Key": "test-admin-key"})
    assert r.status_code == 200, r.text
    row = next(a for a in r.json()["apps"] if a["id"] == APP)
    assert row["label"] == "Demo App" and row["display_name"] == "Demo App"
    assert row["stores"] == ["amazon", "apple", "google_play"]
    assert row["platforms"] == ["android", "fire_tv"]


def test_a_chat_call_is_attributed_to_demoapp_and_skips_the_shared_meter(demo, tmp_db_path):
    """The SS allowance is spent; demoapp meters itself, so the call runs,
    lands in usage_log under demoapp, and leaves users.monthly_used_usd."""
    uid, hdr = _user(tmp_db_path, used=9.0, limit=0.35)
    r = demo.post("/v1/chat", headers={**hdr, "X-App-ID": "DemoApp"},
                  json=chat_request(user_content="hello"))
    assert r.status_code == 200 and r.json()["text"] == MOCK_TEXT, r.text
    rows = _q(tmp_db_path, "SELECT app_id FROM usage_log WHERE user_id = ?", (uid,))
    assert rows == [{"app_id": APP}]
    assert _q(tmp_db_path, "SELECT monthly_used_usd FROM users WHERE id = ?",
              (uid,)) == [{"monthly_used_usd": 9.0}]


# --- accounts ----------------------------------------------------------------

def test_the_anonymous_door_opens_for_demoapp_apart_from_shoulder_surf(demo):
    install = str(uuid.uuid4())
    d = demo.post("/auth/anonymous", json={"install_id": install}, headers=HDR)
    s = demo.post("/auth/anonymous", json={"install_id": install}, headers=SS)
    assert d.status_code == 200 and s.status_code == 200, (d.text, s.text)
    assert d.json()["user"]["is_anonymous"] is True
    assert d.json()["user"]["id"] != s.json()["user"]["id"]


# --- caps: the entitlement-shaped budget ---------------------------------------

def test_a_free_demoapp_user_over_the_free_cap_is_refused_before_any_model_call(
        demo, tmp_db_path, mock_provider):
    uid, hdr = _user(tmp_db_path)
    _spend(tmp_db_path, uid, FREE_CAP + 0.10)
    r = _chat(demo, hdr)
    assert r.status_code == 200, r.text
    fs = r.json().get("feature_state") or {}
    assert fs.get("budget_exhausted") is True, r.json()
    assert fs.get("app") == APP and fs.get("entitlement") == "free"
    # Its own name in the fallback copy, never Tech Rehearsal's.
    assert "Demo App" in fs["cta"]["text"] and "Tech Rehearsal" not in fs["cta"]["text"]
    assert r.json()["text"] == ""
    mock_provider.assert_not_called()


def test_a_paid_demoapp_user_gets_the_paid_cap(demo, tmp_db_path):
    uid, hdr = _user(tmp_db_path)
    _spend(tmp_db_path, uid, FREE_CAP + 0.10)
    _paid_row(tmp_db_path, uid)
    assert _chat(demo, hdr).json()["text"] == MOCK_TEXT
    _spend(tmp_db_path, uid, PAID_CAP)
    fs = _chat(demo, hdr).json()["feature_state"]
    assert fs["budget_exhausted"] is True and fs["entitlement"] == "paid"


def test_a_report_over_the_demoapp_cap_is_refused_before_any_model_call(
        demo, tmp_db_path, mock_provider):
    uid, hdr = _user(tmp_db_path)
    _spend(tmp_db_path, uid, FREE_CAP + 0.10)
    _exec(tmp_db_path, "INSERT INTO meeting_transcripts (id, user_id, meeting_id, transcript, "
                       "created_at) VALUES ('t1', ?, 'm1', 'transcript', ?)",
          (uid, datetime.now(timezone.utc).isoformat()))
    r = demo.post("/v1/meetings/m1/report", json={"duration_seconds": 600},
                  headers={**hdr, **HDR})
    assert r.status_code == 429, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "allocation_exhausted"
    assert "Demo App" in detail["message"]
    mock_provider.assert_not_called()


def test_spend_in_another_app_does_not_count_against_demoapp(demo, tmp_db_path):
    uid, hdr = _user(tmp_db_path)
    _spend(tmp_db_path, uid, 100.0, app_id="techrehearsal")
    assert _chat(demo, hdr).json()["text"] == MOCK_TEXT


def test_an_anonymous_demoapp_account_with_no_plan_is_refused(demo, mock_provider):
    a = demo.post("/auth/anonymous", json={"install_id": str(uuid.uuid4())}, headers=HDR).json()
    r = _chat(demo, {"Authorization": f"Bearer {a['access_token']}"})
    fs = r.json().get("feature_state") or {}
    assert fs.get("budget_exhausted") is True and fs.get("entitlement") == "none", r.json()
    assert fs.get("app") == APP and fs.get("code") == "demoapp_plan_required"
    assert "Tech Rehearsal" not in str(fs.get("cta")) and "Demo App" in str(fs.get("cta"))
    mock_provider.assert_not_called()


# --- stores and the plan -------------------------------------------------------

@pytest.fixture
def google(registry, monkeypatch):
    from app.services import stores
    from app.services.stores import google_play as gp
    from tests.test_store_google_play import FakeGoogle
    fake = FakeGoogle()
    import httpx
    monkeypatch.setattr(gp, "_TRANSPORT", httpx.MockTransport(fake.handler))
    gp._reset_for_tests()
    stores._reset_for_tests()
    yield fake
    gp._reset_for_tests()
    stores._reset_for_tests()


def test_a_google_play_purchase_grants_the_demoapp_plan(demo, google, tmp_db_path):
    from tests.test_store_google_play import (
        AUDIENCE, PUSH_EMAIL, SA_JSON_B64, TOKEN, _env, _sub,
    )
    uid, hdr = _user(tmp_db_path)
    google.subscriptions[TOKEN] = _sub(product=PLAY_SKU)
    with _env(CZ_GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_B64=SA_JSON_B64,
              CZ_GOOGLE_PLAY_RTDN_AUDIENCE=AUDIENCE,
              CZ_GOOGLE_PLAY_RTDN_SERVICE_ACCOUNT=PUSH_EMAIL):
        r = demo.post("/v1/stores/google_play/verify", headers=hdr,
                      json={"token": TOKEN, "package_name": PLAY_PKG, "product_id": PLAY_SKU})
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["verified"], j["granted"], j["app"]) == (True, True, APP)
    assert j["mapping"]["plan"] == "paid"
    rows = _q(tmp_db_path, "SELECT app_id, status, store, product_id FROM app_entitlements "
                           "WHERE user_id = ?", (uid,))
    assert rows == [{"app_id": APP, "status": "active", "store": "google_play",
                     "product_id": MONTHLY}]
    e = demo.get("/v1/entitlement", headers={**hdr, **HDR})
    assert e.status_code == 200 and e.json()["entitlement"] == "paid", e.text
    # The plan is demoapp's alone: Tech Rehearsal and Shoulder Surf see none.
    assert demo.get("/v1/entitlement", headers={**hdr, "X-App-ID": "techrehearsal"}
                    ).json()["entitlement"] == "free"
    assert _q(tmp_db_path, "SELECT tier FROM users WHERE id = ?", (uid,)) == [{"tier": "free"}]


@pytest.mark.skipif(not _has("app.services.stores.amazon"),
                    reason="Amazon store provider is #1293, not on this branch")
def test_an_amazon_purchase_grants_the_demoapp_plan(demo, tmp_db_path, monkeypatch):
    import httpx

    from app import secrets as app_secrets
    from app.config import get_settings
    from app.services import stores
    from app.services.stores import amazon as az
    from tests.test_store_amazon import AMZ_USER, RECEIPT, SECRET, TOPIC, FakeAmazon, _env, _receipt
    for var in ("CZ_AMAZON_RVS_SHARED_SECRET", "CZ_AMAZON_RTN_TOPIC_ARNS", "CZ_AMAZON_RVS_SANDBOX"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(app_secrets, "_from_secret_manager", lambda name: "")
    app_secrets.get_secret.cache_clear()
    get_settings.cache_clear()
    fake = FakeAmazon()
    monkeypatch.setattr(az, "_TRANSPORT", httpx.MockTransport(fake.handler))
    az._reset_for_tests()
    stores._reset_for_tests()
    uid, hdr = _user(tmp_db_path)
    fake.receipts[RECEIPT] = (200, _receipt(product=AMAZON_SKU))
    try:
        with _env(CZ_AMAZON_RVS_SHARED_SECRET=SECRET, CZ_AMAZON_RTN_TOPIC_ARNS=TOPIC):
            r = demo.post("/v1/stores/amazon/verify", headers=hdr, json={
                "token": RECEIPT, "package_name": AMAZON_PKG, "store_user_id": AMZ_USER})
    finally:
        az._reset_for_tests()
        stores._reset_for_tests()
    assert r.status_code == 200, r.text
    assert (r.json()["granted"], r.json()["app"]) == (True, APP)
    assert _q(tmp_db_path, "SELECT app_id, store, product_id FROM app_entitlements "
                           "WHERE user_id = ?", (uid,)) == [
        {"app_id": APP, "store": "amazon", "product_id": MONTHLY}]
    assert demo.get("/v1/entitlement", headers={**hdr, **HDR}).json()["entitlement"] == "paid"


# --- admin money views ---------------------------------------------------------

def _seed_store_subscribers(db):
    """One paid demoapp plan on each store."""
    for store in ("google_play", "amazon"):
        uid = f"demo-{store}"
        _insert_user(db, user_id=uid)
        _paid_row(db, uid, store=store)


async def _truth(db_path):
    import aiosqlite
    from app.services.subscriptions import subscription_truth
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        return await subscription_truth(db)


def test_subscription_truth_has_a_row_for_each_store_demoapp_sells_in(demo, tmp_db_path):
    import asyncio
    truth = asyncio.run(_truth(tmp_db_path))
    if "by_store" not in truth:
        pytest.skip("subscription_truth.by_store is #1312, not on this branch")
    assert {"apple", "google_play", "amazon"} <= {r["store"] for r in truth["by_store"]}


@pytest.mark.xfail(strict=True, reason=(
    "by_store and net MRR count subscription_status (the Shoulder Surf tier "
    "subscription) only. An app's own plan lives in app_entitlements, which carries "
    "no price, so demoapp's (and Tech Rehearsal's) plan subscribers are in no "
    "subscription count or MRR. Needs a decision on what an app plan's MRR is."))
def test_subscription_truth_counts_demoapp_plan_subscribers(demo, tmp_db_path):
    import asyncio
    _seed_store_subscribers(tmp_db_path)
    truth = asyncio.run(_truth(tmp_db_path))
    if "by_store" not in truth:
        pytest.skip("subscription_truth.by_store is #1312, not on this branch")
    rows = [r for r in truth["by_store"] if r.get("app_id") == APP]
    assert sorted(r["store"] for r in rows) == ["amazon", "google_play"], truth["by_store"]


def _portfolio(client):
    r = client.get("/webhooks/admin/portfolio", headers={"X-Admin-Key": "test-admin-key"})
    assert r.status_code == 200, r.text
    return r.json()


def test_portfolio_and_its_matrix_carry_demoapp_and_its_stores(demo, tmp_db_path):
    if not _has("app.services.admin_portfolio"):
        pytest.skip("Portfolio is #1311 and #1330, not on this branch")
    uid, _ = _user(tmp_db_path)
    _spend(tmp_db_path, uid, 0.25)
    body = _portfolio(demo)
    app_row = next(a for a in body["apps"] if a["app"] == APP)
    assert app_row["ai_cost_usd"] == pytest.approx(0.25)
    matrix = body["matrix"]
    assert {"google_play", "amazon"} <= {s if isinstance(s, str) else s.get("id")
                                         for s in matrix["stores"]}
    row = next(r for r in matrix["rows"] if r["app"] == APP)
    assert {"google_play", "amazon"} <= set(row["cells"])


def test_a_verified_play_plan_shows_as_money_in_the_matrix(demo, registry, tmp_db_path,
                                                          monkeypatch):
    """A verified Play app plan records its charge (the Orders API total, the
    store charge PR) and Portfolio's matrix shows it as money in. Amazon's
    RVS reports no price, so only the Play half can be asserted."""
    if not _has("app.services.admin_portfolio"):
        pytest.skip("Portfolio is #1311 and #1330, not on this branch")
    if not _has("tests.test_store_plan_charges"):
        pytest.skip("recording a Play plan's charge is the store charge PR, not on this branch")
    import httpx

    from app.services import stores
    from app.services.stores import google_play as gp
    from tests.test_store_google_play import (
        AUDIENCE, PUSH_EMAIL, SA_JSON_B64, TOKEN, _env, _sub,
    )
    from tests.test_store_plan_charges import FakeGoogleOrders, _order
    google = FakeGoogleOrders()
    monkeypatch.setattr(gp, "_TRANSPORT", httpx.MockTransport(google.handler))
    gp._reset_for_tests()
    stores._reset_for_tests()
    _, hdr = _user(tmp_db_path)
    google.subscriptions[TOKEN] = _sub(product=PLAY_SKU)
    order_id = google.subscriptions[TOKEN]["lineItems"][0]["latestSuccessfulOrderId"]
    google.orders[order_id] = _order(order_id, created=datetime.now(timezone.utc)
                                     .strftime("%Y-%m-%dT%H:%M:%SZ"))
    with _env(CZ_GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_B64=SA_JSON_B64,
              CZ_GOOGLE_PLAY_RTDN_AUDIENCE=AUDIENCE,
              CZ_GOOGLE_PLAY_RTDN_SERVICE_ACCOUNT=PUSH_EMAIL):
        r = demo.post("/v1/stores/google_play/verify", headers=hdr,
                      json={"token": TOKEN, "package_name": PLAY_PKG, "product_id": PLAY_SKU})
    assert r.status_code == 200 and r.json()["granted"] is True, r.text
    assert r.json()["charge"] == "recorded"
    gp._reset_for_tests()
    stores._reset_for_tests()
    row = next(r for r in _portfolio(demo)["matrix"]["rows"] if r["app"] == APP)
    cell = row["cells"]["google_play"]
    assert cell["recorded"] is True and cell["money_in_usd"] == pytest.approx(4.99)


# --- telemetry -----------------------------------------------------------------

def test_telemetry_lands_under_demoapp_and_the_filter_finds_it(demo, tmp_db_path):
    dev = str(uuid.uuid4())
    r = demo.post("/v1/events/ping", headers=HDR,
                  json={"event_type": "app_start", "device_id": dev, "app_version": "1.0"})
    assert r.status_code == 204, r.text
    assert _q(tmp_db_path, "SELECT app_id FROM telemetry_events WHERE device_id = ?",
              (dev,)) == [{"app_id": APP}]
    def devices(app):
        r = demo.get("/webhooks/admin/telemetry/rich", params={"app": app},
                     headers={"X-Admin-Key": "test-admin-key"})
        assert r.status_code == 200, r.text
        return sum(int(d.get("devices") or 0) for d in r.json()["daily"])
    assert devices(APP) == 1
    assert devices("n400") == 0


# --- deletion --------------------------------------------------------------------

def test_deleting_from_demoapp_takes_demoapp_rows_only(demo, tmp_db_path):
    uid, hdr = _user(tmp_db_path)
    for app in ("shouldersurf", APP):
        now = datetime.now(timezone.utc).isoformat()
        _exec(tmp_db_path, "INSERT OR IGNORE INTO user_apps (user_id, app_id, first_seen_at, "
                           "last_seen_at) VALUES (?, ?, ?, ?)", (uid, app, now, now))
    _paid_row(tmp_db_path, uid)
    _spend(tmp_db_path, uid, 0.01)
    _spend(tmp_db_path, uid, 0.02, app_id="shouldersurf")
    r = demo.post("/v1/account/delete", headers={**hdr, **HDR})
    assert r.status_code == 200, r.text
    assert _q(tmp_db_path, "SELECT COUNT(*) AS n FROM app_entitlements") == [{"n": 0}]
    assert _q(tmp_db_path, "SELECT app_id FROM usage_log WHERE user_id = ?",
              (uid,)) == [{"app_id": "shouldersurf"}]
    assert _q(tmp_db_path, "SELECT app_id FROM user_apps WHERE user_id = ?",
              (uid,)) == [{"app_id": "shouldersurf"}]
    assert _q(tmp_db_path, "SELECT id FROM users WHERE id = ?", (uid,)) == [{"id": uid}]
