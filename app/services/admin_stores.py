"""The store dimension for the admin dashboard (App Store today; Google Play
and Amazon Appstore later).

The dashboard's store filter is DERIVED, the same way its app filter is: the
list of stores comes from the app registry (config/apps.yml), never from
markup. Apple is every app's store by definition, because until 2026-12 it
was the only one; an app lists any other store under `stores:` in apps.yml
(the shape the store layer's catalog reads):

    apps:
      techrehearsal:
        stores:
          google_play:
            products: {...}

and that store appears in the filter with no code change.

Rows written before a table had a `store` column are Apple's, so every read
here treats a missing column, or a NULL in it, as "apple". That is what lets
this ship before the store layer adds the column, and keeps working after.
"""
from __future__ import annotations

import aiosqlite

DEFAULT_STORE = "apple"

# Display names for the store ids the store layer uses. An id missing here
# still shows, as itself, so a new store never needs this edit to appear.
STORE_LABELS = {
    "apple": "App Store",
    "google_play": "Google Play",
    "amazon": "Amazon Appstore",
}


def store_label(store_id: str) -> str:
    return STORE_LABELS.get(store_id) or store_id


def stores_for_app(entry: dict | None) -> list[str]:
    """Store ids one registry entry sells through, by the registry's rule
    (dev-platform's #1294 /admin/apps): Apple only when the app has a
    bundle_id, plus each key under its `stores:` mapping, sorted.

    This is the SAME expression as #1294's
    `({"apple"} if spec.bundle_id else set()) | set(spec.stores)`, written
    against the raw apps.yml entry because app_registry is not on main yet.
    When dev-platform lifts it into `app_registry.app_stores(app_id)`, this
    function becomes a call to that and nothing else.
    """
    entry = entry or {}
    extra = entry.get("stores") or {}
    stores = {"apple"} if entry.get("bundle_id") else set()
    if isinstance(extra, dict):
        stores |= set(extra)
    return sorted(stores)


def registry_stores(reg: dict) -> list[dict]:
    """Every store any registered app sells through, Apple first, each with
    its label and the apps that use it."""
    by_store: dict[str, list[str]] = {}
    for app_id, entry in (reg.get("apps") or {}).items():
        for s in stores_for_app(entry):
            by_store.setdefault(s, []).append(app_id)
    by_store.setdefault(DEFAULT_STORE, [])
    order = [DEFAULT_STORE] + sorted(s for s in by_store if s != DEFAULT_STORE)
    return [{"id": s, "label": store_label(s), "apps": by_store[s]} for s in order]


def parse_store_filter(raw: str | None) -> tuple[str, ...]:
    """The dashboard's `store` param: comma-separated ids, empty = every
    store. Same wire form as the app filter."""
    if not raw:
        return ()
    seen: list[str] = []
    for part in raw.split(","):
        norm = part.strip().lower()
        if norm and norm not in seen:
            seen.append(norm)
    return tuple(seen)


async def has_store_column(db: aiosqlite.Connection, table: str) -> bool:
    async with db.execute(f"PRAGMA table_info({table})") as cur:
        return any(r[1] == "store" for r in await cur.fetchall())


async def store_clause(db: aiosqlite.Connection, table: str, stores: tuple[str, ...],
                       alias: str = "") -> tuple[str, list]:
    """An ` AND ...` SQL fragment (and its params) that keeps only rows from
    the picked stores. No filter -> no fragment. A table with no `store`
    column holds Apple rows only, so it matches all or nothing."""
    if not stores:
        return "", []
    if not await has_store_column(db, table):
        return ("", []) if DEFAULT_STORE in stores else (" AND 0", [])
    col = f"{alias}.store" if alias else "store"
    marks = ",".join("?" for _ in stores)
    return f" AND COALESCE({col}, '{DEFAULT_STORE}') IN ({marks})", list(stores)
