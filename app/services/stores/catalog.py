"""What a store product id buys, for every store, from config alone.

Three tables already say what an APPLE product id buys, and this module reads
them rather than copying them:

    config/tiers.yml      storekit_product_id / app_product_ids  -> a tier
    config/unlocks.yml    products                               -> an unlock
    config/apps.yml       apps.<id>.entitlement_products         -> an app's plan

The precedence is the Apple webhook's own (unlock, then app plan, then tier),
so the answer here and the answer the webhook acts on cannot disagree.

Other stores reach those tables through an ALIAS: apps.yml may list, per app
and per store, the store's own product id and the canonical (Apple) product id
it is equivalent to:

    apps:
      techrehearsal:
        stores:
          google_play:
            products:
              tr_monthly: com.weirtech.techrehearsal.sub.monthly

so adding a Google or Amazon product is one line, and its tier, unlock or plan
is whatever the Apple product already buys. A non-Apple product id that is not
listed maps to nothing (kind "unknown"). That is deliberate: an identity
fallback would let any store product whose id happened to equal one of ours
grant a plan nobody configured, and with money the safe failure is "record,
do not grant".
"""
from __future__ import annotations

import logging

from app.services.stores.base import APPLE, ProductMapping

logger = logging.getLogger("ghostpour.stores.catalog")


def _apps(apps_registry: dict | None) -> dict:
    if apps_registry is None:
        from app.routers.config import load_apps
        apps_registry = load_apps()
    apps = (apps_registry or {}).get("apps") or {}
    return apps if isinstance(apps, dict) else {}


def tier_product_map(tier_config=None) -> dict[str, str]:
    """{product id: tier name} from tiers.yml. The one implementation of the
    mapping the Apple webhook and the App Store Server API client each built
    for themselves; both now call this."""
    if tier_config is None:
        from app.config import get_settings
        from app.models.tier import load_tier_config
        try:
            tier_config = load_tier_config(get_settings().tier_config_path)
        except Exception:
            return {}
    mapping: dict[str, str] = {}
    for name, tier in tier_config.tiers.items():
        for pid in tier.all_product_ids.values():
            if pid:
                mapping[pid] = name
    return mapping


def store_aliases(store: str, apps_registry: dict | None = None) -> dict[str, tuple[str, str]]:
    """{store product id: (app_id, canonical product id)} for one store."""
    out: dict[str, tuple[str, str]] = {}
    for app_id, spec in _apps(apps_registry).items():
        if not isinstance(spec, dict):
            continue
        products = (((spec.get("stores") or {}).get(store) or {}).get("products") or {})
        if not isinstance(products, dict):
            continue
        for store_pid, canonical in products.items():
            if not store_pid or not canonical:
                continue
            key = str(store_pid)
            if key in out and out[key] != (app_id, str(canonical)):
                logger.warning("store_product_alias_conflict store=%s product=%s apps=%s,%s",
                               store, key, out[key][0], app_id)
                continue
            out[key] = (app_id, str(canonical))
    return out


def canonical_product_id(store: str, product_id: str | None,
                         apps_registry: dict | None = None) -> str | None:
    """The Apple-side product id this store product stands for, or None when
    a non-Apple product is not configured."""
    if not product_id:
        return None
    if store == APPLE:
        return product_id
    hit = store_aliases(store, apps_registry).get(product_id)
    return hit[1] if hit else None


def map_product(store: str, product_id: str | None, *, tier_config=None,
                apps_registry: dict | None = None) -> ProductMapping:
    pid = product_id or ""
    canonical = canonical_product_id(store, product_id, apps_registry)
    if not canonical:
        return ProductMapping(store=store, product_id=pid, canonical_product_id="",
                              kind="unknown")

    from app.services import unlocks
    spec = unlocks.products().get(canonical)
    if spec is not None:
        return ProductMapping(store=store, product_id=pid, canonical_product_id=canonical,
                              kind="unlock", app_id=(spec or {}).get("app"),
                              grants=tuple((spec or {}).get("grants") or ()))

    from app.services import app_entitlements
    registry = {"apps": _apps(apps_registry)}
    plan_app = app_entitlements.app_for_product(registry, canonical)
    if plan_app:
        return ProductMapping(store=store, product_id=pid, canonical_product_id=canonical,
                              kind="app_plan", app_id=plan_app,
                              plan=app_entitlements.products(registry, plan_app).get(canonical))

    tier = tier_product_map(tier_config).get(canonical)
    if tier:
        return ProductMapping(store=store, product_id=pid, canonical_product_id=canonical,
                              kind="tier", tier=tier)

    return ProductMapping(store=store, product_id=pid, canonical_product_id=canonical,
                          kind="unknown")


def store_app_refs(store: str, apps_registry: dict | None = None) -> dict[str, str]:
    """{store app identifier: app_id}: the bundle id (Apple) or package name
    (Google Play, Amazon) each registered app uses in that store.

    Apple reads the app's top-level `bundle_id`, as it always has. Other
    stores read `apps.<id>.stores.<store>.package_name`. An app with no
    entry for a store is not on that store, and a purchase or notification
    naming an unregistered package is refused, never guessed at.
    """
    out: dict[str, str] = {}
    for app_id, spec in _apps(apps_registry).items():
        if not isinstance(spec, dict):
            continue
        if store == APPLE:
            ref = spec.get("bundle_id")
        else:
            ref = ((spec.get("stores") or {}).get(store) or {}).get("package_name")
        if isinstance(ref, str) and ref.strip():
            out[ref.strip()] = app_id
    return out


def app_for_store_ref(store: str, ref: str | None,
                      apps_registry: dict | None = None) -> str | None:
    if not ref:
        return None
    return store_app_refs(store, apps_registry).get(ref.strip())


def is_ledger_app(app_id: str | None, apps_registry: dict | None = None) -> bool:
    """True for a client-gated app whose purchases are recorded, never granted
    (apps.yml `purchase_ledger: true`, N-400 today)."""
    spec = _apps(apps_registry).get(app_id or "") or {}
    return bool(isinstance(spec, dict) and spec.get("purchase_ledger"))
