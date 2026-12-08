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
}


def _flagged(flag: str) -> list[str]:
    apps = _registry().get("apps") or {}
    if not any(isinstance(v, dict) and flag in v for v in apps.values()):
        return list(_FALLBACK_FLAGGED.get(flag, ()))
    return [a.app_id for a in all_apps().values() if getattr(a, flag)]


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
