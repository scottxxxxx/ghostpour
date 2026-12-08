"""Store-agnostic purchases: one provider per store, picked by store id.

    from app.services import stores
    provider = stores.get_provider("apple")

See `stores.base` for the contract and `stores.catalog` for product mapping.
"""
from __future__ import annotations

from app.services.stores.base import (  # noqa: F401  (re-exported)
    AMAZON, APPLE, DEFAULT_STORE, GOOGLE_PLAY, STORES, ProductMapping, PurchaseClaim,
    StoreError, StoreNotConfigured, StoreNotification, StoreProvider, VerifiedPurchase,
    normalize_store,
)

_providers: dict[str, StoreProvider] = {}


def _build(store: str) -> StoreProvider | None:
    if store == APPLE:
        from app.services.stores.apple import AppleProvider
        return AppleProvider()
    if store == GOOGLE_PLAY:
        from app.services.stores.google_play import GooglePlayProvider
        return GooglePlayProvider()
    if store == AMAZON:
        from app.services.stores.amazon import AmazonProvider
        return AmazonProvider()
    return None


def get_provider(store: str | None) -> StoreProvider | None:
    """The provider for a store id (any spelling `normalize_store` accepts),
    or None for a store this gateway has no provider for."""
    key = normalize_store(store)
    if key is None:
        return None
    if key not in _providers:
        built = _build(key)
        if built is None:
            return None
        _providers[key] = built
    return _providers[key]


def all_providers() -> list[StoreProvider]:
    return [p for p in (get_provider(s) for s in STORES) if p is not None]


def status() -> list[dict]:
    """Per-store status for the admin dashboard. Never carries a secret."""
    out = []
    for s in STORES:
        p = get_provider(s)
        out.append(p.status() if p else {"store": s, "configured": False, "available": False})
    return out


def _reset_for_tests() -> None:
    _providers.clear()
