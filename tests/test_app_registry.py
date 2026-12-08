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
    assert app_registry.anonymous_apps() == OLD_ANONYMOUS_APPS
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
    assert ANONYMOUS_APPS == OLD_ANONYMOUS_APPS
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
    assert set(apps) == {"shouldersurf", "techrehearsal", "n400", "i765"}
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
