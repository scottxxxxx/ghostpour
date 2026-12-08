"""The app registry as code reads it: one typed view over config/apps.yml.

apps.yml has been the list of apps since #249, but code kept answering
app-specific questions with string literals ("is this ShoulderSurf?"), so
adding an app meant finding them. This module is where those questions are
asked now, and the answers come from per-app config:

    apps:
      <app_id>:
        label            dashboard label (existing)
        display_name     the name a person reads, where it differs from label
        bundle_id        Apple bundle id (existing; the version gate's key)
        platforms        [ios, android, fire_tv, ...]  informational
        stores:          per store: package_name, and products aliases
          google_play: {package_name: ..., products: {store_id: canonical_id}}
          amazon:      {package_name: ..., products: {...}}
        anonymous_accounts   true when /auth/anonymous may mint for this app
        legacy_unnamespaced  true for the ONE app whose anonymous subs and CQ
                             subjects predate per-app namespacing
        tier_app             true for the ONE app whose subscription moves
                             users.tier
        country_only_geo     true when usage rows keep country only

Every lookup has a fallback equal to what the literal used to say, because
`load_apps()` falls back to a shouldersurf-only registry when apps.yml is
unreadable, and a broken config file must not change who is ShoulderSurf.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# The hard fallback, used ONLY when apps.yml cannot be read. Kept equal to
# app.routers.config._DEFAULT_APP, which owns the same fallback for config
# resolution.
FALLBACK_DEFAULT_APP = "shouldersurf"


@dataclass(frozen=True)
class AppSpec:
    app_id: str
    label: str
    display_name: str | None
    bundle_id: str | None
    platforms: tuple[str, ...]
    stores: dict = field(default_factory=dict)
    anonymous_accounts: bool = False
    legacy_unnamespaced: bool = False
    tier_app: bool = False
    country_only_geo: bool = False
    raw: dict = field(default_factory=dict)

    def store_package(self, store: str) -> str | None:
        if store == "apple":
            return self.bundle_id
        return ((self.stores.get(store) or {}).get("package_name")) or None

    def as_dict(self) -> dict:
        return {"app_id": self.app_id, "label": self.label,
                "display_name": self.display_name, "bundle_id": self.bundle_id,
                "platforms": list(self.platforms),
                "stores": {s: {"package_name": (v or {}).get("package_name"),
                               "products": dict((v or {}).get("products") or {})}
                           for s, v in self.stores.items()},
                "anonymous_accounts": self.anonymous_accounts,
                "tier_app": self.tier_app}


def _registry() -> dict:
    from app.routers.config import load_apps
    return load_apps()


def _spec(app_id: str, raw: dict) -> AppSpec:
    stores = raw.get("stores") if isinstance(raw.get("stores"), dict) else {}
    platforms = raw.get("platforms") if isinstance(raw.get("platforms"), list) else []
    return AppSpec(
        app_id=app_id,
        label=str(raw.get("label") or app_id),
        display_name=raw.get("display_name") or None,
        bundle_id=raw.get("bundle_id") or None,
        platforms=tuple(str(p) for p in platforms),
        stores=stores,
        anonymous_accounts=bool(raw.get("anonymous_accounts")),
        legacy_unnamespaced=bool(raw.get("legacy_unnamespaced")),
        tier_app=bool(raw.get("tier_app")),
        country_only_geo=bool(raw.get("country_only_geo")),
        raw=raw,
    )


def all_apps() -> dict[str, AppSpec]:
    apps = _registry().get("apps") or {}
    return {k: _spec(k, v) for k, v in apps.items() if isinstance(v, dict)}


def get_app(app_id: str | None) -> AppSpec | None:
    norm = (app_id or "").strip().lower()
    return all_apps().get(norm) if norm else None


def spec_stores(spec: AppSpec) -> list[str]:
    """The stores an app is sold in, sorted: Apple when it has a bundle id,
    plus every store named under its `stores:` in apps.yml."""
    return sorted(({"apple"} if spec.bundle_id else set()) | set(spec.stores))


def app_stores(app_id: str | None) -> list[str]:
    """Stores for one app id; [] for an app the registry does not know. The
    one rule /admin/apps and the dashboard's store views both read."""
    spec = get_app(app_id)
    return spec_stores(spec) if spec else []


def default_app_id() -> str:
    """The app a header-less client is (apps.yml `default_app`)."""
    return str(_registry().get("default_app") or FALLBACK_DEFAULT_APP)


def is_default_app(app_id: str | None) -> bool:
    """True for the default app, for None and for the literal "unknown" (the
    middleware's value for an unattributed request). Exact match, no case
    folding: this replaces `app in (None, "unknown", "shouldersurf")` and
    must answer exactly what that tuple answered."""
    return app_id is None or app_id == "unknown" or app_id == default_app_id()


# What each flag said as a literal in code before it moved to apps.yml. Used
# ONLY when no app in the registry carries the key at all, which is the
# shouldersurf-only fallback registry load_apps() serves when apps.yml cannot
# be read: a broken config file must not open or close the anonymous door or
# change what geography is recorded. tests/test_app_registry.py pins the
# registry's answers to these, so moving the values changed nothing.
_FALLBACK_FLAGGED = {
    "anonymous_accounts": ("shouldersurf", "n400", "i765", "techrehearsal"),
    "country_only_geo": ("shouldersurf",),
    "tier_app": ("shouldersurf",),
    "legacy_unnamespaced": ("shouldersurf",),
    # Moved from code to apps.yml on 2026-12-08, each equal to the literal it
    # replaced (app_claim, usage_tracker, anonymous_budget, retention, auth).
    "strict_app_claim": ("n400", "i765"),
    "place_geo": ("n400", "i765"),
    "anonymous_spend_carry": ("n400", "i765"),
    "usage_log_expiring": ("n400", "i765"),
    "quiet_anonymous_mints": ("n400", "i765", "techrehearsal"),
}


def _flagged(flag: str) -> list[str]:
    apps = _registry().get("apps") or {}
    if not any(isinstance(v, dict) and flag in v for v in apps.values()):
        return list(_FALLBACK_FLAGGED.get(flag, ()))
    return [a.app_id for a in all_apps().values() if a.raw.get(flag)]


def tier_app_id() -> str:
    """The one app whose subscription moves users.tier."""
    flagged = _flagged("tier_app")
    return flagged[0] if len(flagged) == 1 else FALLBACK_DEFAULT_APP


def legacy_unnamespaced_app_id() -> str:
    """The one app whose anonymous subs and CQ subjects carry no app prefix.
    Permanent: existing accounts and CQ subjects were minted under it."""
    flagged = _flagged("legacy_unnamespaced")
    return flagged[0] if len(flagged) == 1 else FALLBACK_DEFAULT_APP


def anonymous_apps() -> frozenset[str]:
    return frozenset(_flagged("anonymous_accounts"))


def country_only_geo_apps() -> frozenset[str]:
    return frozenset(_flagged("country_only_geo"))


# Sign-in providers other than Apple (2026-12-08, Android and Fire TV). Dark
# by default: an app offers a provider only once its OAuth client ids are
# listed, and those ids are public values, not secrets:
#   sign_in:
#     google:
#       client_ids: [1234-abc.apps.googleusercontent.com]
SIGN_IN_PROVIDERS = ("google", "amazon")


def sign_in_client_ids(app_id: str | None, provider: str) -> tuple[str, ...]:
    """The client ids this app accepts for `provider`; () means the app
    does not offer it, which is the default for every app."""
    spec = get_app(app_id)
    block = spec.raw.get("sign_in") if spec else None
    entry = block.get(provider) if isinstance(block, dict) else None
    ids = entry.get("client_ids") if isinstance(entry, dict) else None
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, list):
        return ()
    return tuple(str(i).strip() for i in ids if str(i).strip())


def strict_app_claim_apps() -> frozenset[str]:
    """Apps where a token minted for another app is REFUSED, not just logged
    (app_claim.py). `strict_app_claim: true`."""
    return frozenset(_flagged("strict_app_claim"))


def place_geo_apps() -> frozenset[str]:
    """Apps whose usage rows carry a jurisdiction, case id and IP-derived
    place (the form apps). `place_geo: true`."""
    return frozenset(_flagged("place_geo"))


def anonymous_spend_carry_apps() -> frozenset[str]:
    """Apps whose anonymous spend is carried through a delete or an expiry,
    so a lifetime cap cannot be reset. `anonymous_spend_carry: true`."""
    return frozenset(_flagged("anonymous_spend_carry"))


def usage_log_expiring_apps() -> tuple[str, ...]:
    """Apps whose usage_log rows expire after the retention window, in
    apps.yml order. `usage_log_expiring: true`."""
    return tuple(_flagged("usage_log_expiring"))


def quiet_anonymous_mint_apps() -> frozenset[str]:
    """Apps whose anonymous mints send no new-account push (one push per
    download otherwise). `quiet_anonymous_mints: true`."""
    return frozenset(_flagged("quiet_anonymous_mints"))


# Money (2026-12-08). Fallbacks are the literals that lived in
# app/services/subscriptions.py, used only when apps.yml cannot be read.
_FALLBACK_TIER_PRICES_USD = {"plus": 9.99, "pro": 14.99}
_FALLBACK_NET_FACTORS = {"apple": 0.85}


def tier_prices_usd() -> dict[str, float]:
    """List price per paid tier, from the tier app's `tier_prices_usd`."""
    spec = get_app(tier_app_id())
    raw = (spec.raw.get("tier_prices_usd") if spec else None)
    if not isinstance(raw, dict) or not raw:
        return dict(_FALLBACK_TIER_PRICES_USD)
    try:
        return {str(k): float(v) for k, v in raw.items()}
    except (TypeError, ValueError):
        return dict(_FALLBACK_TIER_PRICES_USD)


def store_net_factor(store: str) -> float | None:
    """Share of a sale the store remits (0.85 = a 15% commission), from the
    top-level `stores.<store>.net_factor` in apps.yml. None for a store with
    no configured factor: a dashboard then shows gross only, rather than a
    net computed from a commission nobody has checked."""
    stores = _registry().get("stores")
    entry = stores.get(store) if isinstance(stores, dict) else None
    value = entry.get("net_factor") if isinstance(entry, dict) else None
    if value is None:
        return _FALLBACK_NET_FACTORS.get(store)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return _FALLBACK_NET_FACTORS.get(store)
    return value if 0 < value <= 1 else _FALLBACK_NET_FACTORS.get(store)


# Install channel (admin Users tab). Apple's values are the ones the
# dashboard has always shown; the Play and Amazon ones are additive and
# match what an Android or Fire client would report as `distribution`.
_DISTRIBUTION_CHANNELS = {
    "production": "appstore", "sandbox": "testflight", "xcode": "dev",
    "google_play": "play", "play": "play",
    "play_internal": "play_testing", "play_testing": "play_testing",
    "amazon": "amazon", "amazon_appstore": "amazon",
    "amazon_sandbox": "amazon_testing", "amazon_live_app_testing": "amazon_testing",
}
_ENVIRONMENT_CHANNELS = {"Production": "appstore", "Sandbox": "testflight", "Xcode": "dev"}
DISTRIBUTION_LABELS = {
    "production": "App Store", "sandbox": "TestFlight", "xcode": "Xcode (dev)",
    "google_play": "Google Play", "play": "Google Play",
    "play_internal": "Google Play testing", "play_testing": "Google Play testing",
    "amazon": "Amazon Appstore", "amazon_appstore": "Amazon Appstore",
    "amazon_sandbox": "Amazon testing", "amazon_live_app_testing": "Amazon testing",
}


def install_channel(distribution: str | None, sub_environment: str | None = None) -> str | None:
    return (_DISTRIBUTION_CHANNELS.get(distribution or "")
            or _ENVIRONMENT_CHANNELS.get(sub_environment or ""))


def display_name(app_id: str | None) -> str | None:
    spec = get_app(app_id)
    return spec.display_name if spec else None


def app_for_bundle(bundle_id: str | None) -> str | None:
    if not bundle_id:
        return None
    for spec in all_apps().values():
        if spec.bundle_id == bundle_id:
            return spec.app_id
    return None
