"""The app registry (app/services/app_registry.py) answers exactly what the
string literals it replaced answered.

Each literal is written out here as it stood in code before the move, and
every test compares the registry's answer against it, both with the real
apps.yml and with the shouldersurf-only fallback registry load_apps() serves
when apps.yml cannot be read. If a value in apps.yml is ever changed by
accident, one of these goes red.
"""
from __future__ import annotations

import hashlib

import pytest

from app.services import app_registry

# The literals, as they were (origin/main 30fb0e08).
OLD_ANONYMOUS_APPS = frozenset({"shouldersurf", "n400", "i765", "techrehearsal"})
# Apps registered after the move, each on its own ruling. They open the
# anonymous door from apps.yml only: the fallback registry, served when
# apps.yml cannot be read, must keep answering the old literal exactly.
# contextmeter: Scott, 2026-12-09, $5 a month flat (config/apps.yml).
ADDED_ANONYMOUS_APPS = frozenset({"contextmeter"})
OLD_COUNTRY_ONLY_APPS = frozenset({"shouldersurf"})
OLD_UNNAMESPACED_APP = "shouldersurf"
OLD_APP_NAMES = {"shouldersurf": "Shoulder Surf", "techrehearsal": "Tech Rehearsal"}
FALLBACK_REGISTRY = {"default_app": "shouldersurf",
                     "apps": {"shouldersurf": {"dir": "shouldersurf", "label": "ShoulderSurf"}}}


@pytest.fixture(params=["apps.yml", "fallback"])
def registry(request, monkeypatch):
    from app.routers import config as config_router
    if request.param == "apps.yml":
        monkeypatch.setattr(config_router, "_apps_cache", None)
        config_router.load_apps(force=True)
    else:
        monkeypatch.setattr(config_router, "_apps_cache", FALLBACK_REGISTRY)
    yield request.param
    monkeypatch.setattr(config_router, "_apps_cache", None)


def test_flags_match_the_old_literals(registry):
    expected = OLD_ANONYMOUS_APPS | (ADDED_ANONYMOUS_APPS if registry == "apps.yml" else frozenset())
    assert app_registry.anonymous_apps() == expected
    assert app_registry.country_only_geo_apps() == OLD_COUNTRY_ONLY_APPS
    assert app_registry.legacy_unnamespaced_app_id() == OLD_UNNAMESPACED_APP
    assert app_registry.tier_app_id() == "shouldersurf"
    assert app_registry.default_app_id() == "shouldersurf"


def test_the_import_time_constants_match_the_old_literals():
    from app.models.user import ANONYMOUS_APPS
    from app.services.cq_subject import _UNNAMESPACED_APP
    from app.services.cta_purchases import APP as CTA_APP
    from app.services.return_visits import APP as RV_APP
    from app.services.usage_tracker import COUNTRY_ONLY_APPS
    assert ANONYMOUS_APPS == OLD_ANONYMOUS_APPS | ADDED_ANONYMOUS_APPS
    assert COUNTRY_ONLY_APPS == OLD_COUNTRY_ONLY_APPS
    assert _UNNAMESPACED_APP == OLD_UNNAMESPACED_APP
    assert CTA_APP == RV_APP == "shouldersurf"


@pytest.mark.parametrize("app", [None, "unknown", "shouldersurf", "", "ShoulderSurf",
                                 "n400", "techrehearsal", " shouldersurf"])
def test_is_default_app_answers_what_the_tuple_answered(registry, app):
    assert app_registry.is_default_app(app) is (app in (None, "unknown", "shouldersurf"))


def _old_anonymous_sub(install_id, app_id="shouldersurf"):
    norm = install_id.strip().lower()
    key = norm if app_id == "shouldersurf" else f"{app_id}:{norm}"
    return "anonymous:" + hashlib.sha256(key.encode()).hexdigest()


@pytest.mark.parametrize("app_id", ["shouldersurf", "n400", "i765", "techrehearsal"])
def test_anonymous_subs_are_unchanged(registry, app_id):
    from app.routers.auth import anonymous_sub
    install = " 5F2B9C1E-0000-4000-8000-00000000ABCD "
    assert anonymous_sub(install, app_id) == _old_anonymous_sub(install, app_id)
    assert anonymous_sub(install) == _old_anonymous_sub(install)


@pytest.mark.parametrize("app_id", ["shouldersurf", "techrehearsal", "n400", "i765", None, "zzz"])
def test_new_user_push_text_is_unchanged(registry, app_id):
    from app.services.new_user_push import message
    c = {"total": 10, "new_today": 2, "active_today": 5}
    old_app = OLD_APP_NAMES.get(app_id or "", app_id or "an unknown app")
    want = f"Signed in with Apple on {old_app}. Users: 10 total, 2 new today, 5 active today."
    if registry == "fallback" and app_id == "techrehearsal":
        pytest.skip("the fallback registry has no Tech Rehearsal entry")
    if registry == "fallback" and app_id == "shouldersurf":
        pytest.skip("the fallback registry carries no display names")
    assert message("apple", app_id, c) == want


def test_config_slugs_default_to_the_default_app(registry):
    from app.routers.webhooks import _config_app
    assert _config_app("client-config.json") == "shouldersurf"
    assert _config_app("tr-scenarios.json") == "techrehearsal"
    assert _config_app("model-routing.json") == "shared"
    assert _config_app("n400/budget.json") == "n400"


def test_the_tier_app_bundle_is_shoulder_surfs(registry):
    spec = app_registry.get_app(app_registry.tier_app_id())
    want = None if registry == "fallback" else "com.shouldersurf.ShoulderSurf"
    assert (spec.bundle_id if spec else None) == want


def test_registry_view_of_apps_yml():
    from app.routers import config as config_router
    config_router.load_apps(force=True)
    apps = app_registry.all_apps()
    assert set(apps) == {"shouldersurf", "techrehearsal", "n400", "i765", "contextmeter"}
    assert apps["n400"].platforms == ("ios", "android")
    assert apps["shouldersurf"].store_package("apple") == "com.shouldersurf.ShoulderSurf"
    assert apps["shouldersurf"].store_package("google_play") is None
    assert app_registry.app_for_bundle("com.weirtech.n400helper") == "n400"
    assert app_registry.get_app(" N400 ").app_id == "n400"
    assert app_registry.get_app("nope") is None and app_registry.get_app(None) is None


def test_admin_apps_adds_fields_without_changing_the_old_ones(client):
    r = client.get("/webhooks/admin/apps", headers={"X-Admin-Key": "test-admin-key"})
    assert r.status_code == 200
    body = r.json()
    by_id = {a["id"]: a for a in body["apps"]}
    assert body["default_app"] == "shouldersurf"
    assert by_id["shouldersurf"]["label"] == "ShoulderSurf"
    assert by_id["unknown"] == {"id": "unknown", "label": "Unknown / unattributed"}
    assert by_id["n400"]["platforms"] == ["ios", "android"]
    assert by_id["shouldersurf"]["stores"] == ["apple"]
    assert by_id["shouldersurf"]["display_name"] == "Shoulder Surf"


def test_money_matches_the_old_literals(registry):
    assert app_registry.tier_prices_usd() == {"plus": 9.99, "pro": 14.99}
    assert app_registry.store_net_factor("apple") == 0.85
    # No guessed commission for a store nobody has configured.
    assert app_registry.store_net_factor("google_play") is None
    assert app_registry.store_net_factor("amazon") is None


def test_the_apple_factor_is_read_from_apps_yml_not_the_fallback(monkeypatch):
    from app.routers import config as config_router
    reg = config_router.load_apps(force=True)
    assert reg["stores"]["apple"]["net_factor"] == 0.85
    monkeypatch.setattr(config_router, "_apps_cache", {
        **reg, "stores": {"apple": {"net_factor": 0.7}, "google_play": {"net_factor": 0.85}}})
    assert app_registry.store_net_factor("apple") == 0.7
    assert app_registry.store_net_factor("google_play") == 0.85
    monkeypatch.setattr(config_router, "_apps_cache", {
        **reg, "stores": {"apple": {"net_factor": 7}}})
    assert app_registry.store_net_factor("apple") == 0.85   # out of range: ignored


def test_subscription_money_constants_are_unchanged():
    from app.services import subscriptions
    assert subscriptions.TIER_PRICE_USD == {"plus": 9.99, "pro": 14.99}
    assert subscriptions.APPLE_NET_FACTOR == 0.85


@pytest.mark.parametrize("dist,env,want", [
    ("production", None, "appstore"), ("sandbox", None, "testflight"), ("xcode", None, "dev"),
    (None, "Production", "appstore"), (None, "Sandbox", "testflight"), (None, "Xcode", "dev"),
    ("production", "Sandbox", "appstore"), (None, "Unverified", None), (None, None, None),
    ("google_play", None, "play"), ("play_internal", None, "play_testing"),
    ("amazon", None, "amazon"), ("amazon_sandbox", None, "amazon_testing"),
])
def test_install_channel(dist, env, want):
    old = ({"production": "appstore", "sandbox": "testflight", "xcode": "dev"}.get(dist)
           or {"Production": "appstore", "Sandbox": "testflight", "Xcode": "dev"}.get(env))
    assert app_registry.install_channel(dist, env) == want
    if old is not None:
        assert want == old   # every value the old map produced is unchanged


def test_app_stores_is_apple_only_with_a_bundle_id_plus_the_listed_stores(monkeypatch):
    """The one rule /admin/apps and dev-ux's store views read (2026-12-08)."""
    from app.routers import config as config_router
    reg = {"default_app": "a", "apps": {
        "a": {"label": "A", "bundle_id": "com.x.a", "stores": {"google_play": {}}},
        "b": {"label": "B", "stores": {"amazon": {}, "google_play": {}}},
        "c": {"label": "C"}}}
    monkeypatch.setattr(config_router, "_apps_cache", reg)
    monkeypatch.setattr(config_router, "load_apps", lambda force=False: reg)
    assert app_registry.app_stores("a") == ["apple", "google_play"]
    assert app_registry.app_stores(" B ") == ["amazon", "google_play"]
    assert app_registry.app_stores("c") == []
    assert app_registry.app_stores("nope") == [] and app_registry.app_stores(None) == []


# The five lists moved to apps.yml on 2026-12-08, written out as they stood in
# code (origin/main 7af3e00d). Checked against the real apps.yml and against
# the fallback registry, so neither a config edit nor a broken file moves them.
OLD_STRICT_APP_CLAIM_APPS = frozenset({"n400", "i765"})
OLD_PLACE_APPS = frozenset({"n400", "i765"})
OLD_CARRY_APPS = frozenset({"n400", "i765"})
OLD_USAGE_LOG_EXPIRING_APPS = ("n400", "i765")
OLD_NO_NEW_USER_PUSH_APPS = frozenset({"n400", "i765", "techrehearsal"})


def test_the_five_moved_lists_match_the_old_literals(registry):
    # contextmeter (2026-12-09) joined three lists from apps.yml; the fallback
    # registry keeps the old literals exactly.
    cm = frozenset({"contextmeter"}) if registry == "apps.yml" else frozenset()
    assert app_registry.strict_app_claim_apps() == OLD_STRICT_APP_CLAIM_APPS | cm
    assert app_registry.place_geo_apps() == OLD_PLACE_APPS
    assert app_registry.anonymous_spend_carry_apps() == OLD_CARRY_APPS | cm
    assert app_registry.usage_log_expiring_apps() == OLD_USAGE_LOG_EXPIRING_APPS
    assert app_registry.quiet_anonymous_mint_apps() == OLD_NO_NEW_USER_PUSH_APPS | cm


def test_the_moved_lists_follow_apps_yml(monkeypatch):
    """A flag in apps.yml is what decides, so a new app joins a list by config."""
    import copy

    from app.routers import config as config_router
    reg = copy.deepcopy(config_router.load_apps(force=True))
    reg["apps"]["demoapp"] = {"dir": "demoapp", "strict_app_claim": True, "place_geo": True,
                              "anonymous_spend_carry": True, "usage_log_expiring": True,
                              "quiet_anonymous_mints": True}
    monkeypatch.setattr(config_router, "_apps_cache", reg)
    assert "demoapp" in app_registry.strict_app_claim_apps()
    assert "demoapp" in app_registry.place_geo_apps()
    assert "demoapp" in app_registry.anonymous_spend_carry_apps()
    assert app_registry.usage_log_expiring_apps() == ("n400", "i765", "demoapp")
    assert "demoapp" in app_registry.quiet_anonymous_mint_apps()
    from app.services import app_claim
    assert app_claim.refuse_reason("demoapp", "shouldersurf") == "claim_differs_on_strict_app"
    monkeypatch.setattr(config_router, "_apps_cache", None)
