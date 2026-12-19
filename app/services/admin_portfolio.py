"""Portfolio view for the admin dashboard: money in against AI cost, per app.

The owner runs several apps on one gateway and, until this, had to read
revenue on Subscriptions, purchases on two other cards and AI cost on
Overview, then do the subtraction in their head per app. This puts the
three side by side for one window, per app, from the same tables those
cards already read. Nothing here changes what any other card counts.

Every figure says where it came from:

- AI cost: `usage_log.estimated_cost_usd` by `app_id`, stats-excluded
  accounts left out (the same rule as Overview's cost cards).
- Money in: GROSS charges in the window, Production only, before the
  store's commission, by currency. Three sources:
  * subscription charges (`subscription_events`, one per transaction, the
    rule `subscription_truth` uses for "received to date");
  * one-time unlocks (`purchases`, not refunded);
  * paid-app purchases (`app_purchases`, not revoked, `price_milli`).
  Money is NOT filtered by exclude_from_stats, matching the Subscriptions
  tab; the response says so, because which way is right is the owner's call.
- Money in another currency is valued in USD at the ECB rate for the
  charge's own day (app/services/fx.py, 2026-12-18); `money_in` keeps
  every amount as charged. Margin is computed in USD when every charge had
  a rate, and only when money has ever been recorded for the app
  (`money_recorded`): an app whose charges are not written yet is not
  running at a loss. A charge with no rate (a currency the ECB does not
  publish, or a failed fetch) is listed in `fx.unconverted`; then margin is
  null and `margin_floor_usd` is the converted money minus AI cost, a
  floor the unconverted money can only raise.

Attribution of a product to an app: the app's own `entitlement_products`
in apps.yml; then the plan products in tiers.yml and the unlock products in
unlocks.yml, which are the default app's; `app_purchases` rows carry their
app. A product none of those name goes to the app whose apps.yml bundle id
it starts with: the full bundle id, or its vendor prefix (com.shouldersurf)
when only that one app uses it, so a shared com.weirtech places nothing.
Anything else lands in `unattributed`, listed by product id, so money is
never silently dropped or assigned by guess.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import aiosqlite

from app.services.admin_stores import store_clause

PRODUCTION = "Production"


def window_start(now: datetime, days: int) -> datetime:
    """First midnight UTC of an N-date window: today and the N - 1 dates
    before it, the same window the Overview cards use."""
    start = now - timedelta(days=max(int(days), 1) - 1)
    return start.replace(hour=0, minute=0, second=0, microsecond=0)


def product_app_map(reg: dict, default_app: str, tier_products: set[str],
                    unlock_products: set[str]) -> dict[str, str]:
    """{product id: app id} for every product the configs name."""
    out: dict[str, str] = {}
    for pid in tier_products | unlock_products:
        if pid:
            out[pid] = default_app
    for app_id, entry in ((reg or {}).get("apps") or {}).items():
        table = (entry or {}).get("entitlement_products") or {}
        if isinstance(table, dict):
            for pid in table:
                out[str(pid)] = app_id
    return out


def _vendor(pid: str) -> str | None:
    parts = pid.split(".")
    return ".".join(parts[:2]) if len(parts) >= 3 else None


def bundle_prefixes(reg: dict, default_app: str | None = None,
                    default_products: set[str] | frozenset[str] = frozenset()) -> list[tuple[str, str]]:
    """[(prefix, app id)] from apps.yml, longest prefix first.

    An app's full bundle id is a prefix of its own products, when it has at
    least three labels (a two-label "com.weirtech" would be a catch-all).
    A vendor prefix (the first two labels, "com.shouldersurf") counts only
    when no other app is known to use it, and every namespace an app is
    known by votes: its bundle id AND the ids of the products it claims
    (entitlement products, and the tier and unlock products, which are the
    default app's). So an app with no bundle id but com.weirtech products
    still makes com.weirtech shared (qa-ux r5 on #1345).
    """
    full: dict[str, str] = {}
    vendors: dict[str, set[str]] = {}

    def vote(app_id: str, ident: str) -> None:
        v = _vendor(ident)
        if v:
            vendors.setdefault(v, set()).add(app_id)

    for app_id, entry in ((reg or {}).get("apps") or {}).items():
        entry = entry or {}
        bid = str(entry.get("bundle_id") or "").strip().lower()
        if bid:
            vote(app_id, bid)
            if len(bid.split(".")) >= 3:
                full[bid] = app_id
        table = entry.get("entitlement_products") or {}
        if isinstance(table, dict):
            for pid in table:
                vote(app_id, str(pid).strip().lower())
    if default_app:
        for pid in default_products:
            if pid:
                vote(default_app, str(pid).strip().lower())
    pairs = dict(full)
    for vendor, apps in vendors.items():
        if len(apps) == 1 and vendor not in pairs:
            pairs[vendor] = next(iter(apps))
    return sorted(pairs.items(), key=lambda kv: -len(kv[0]))


class ProductApps(dict):
    """{product id: app id} that falls back to the bundle prefix.

    The explicit map (registry entitlement products, tier and unlock
    products) wins. A product id it does not name goes to the app whose
    bundle prefix it starts with; anything still unmatched is None. `in`,
    `[]` and `.get` all answer the same way.
    """

    def __init__(self, explicit: dict[str, str], prefixes: list[tuple[str, str]]):
        super().__init__(explicit)
        self._prefixes = prefixes

    def _find(self, key) -> str | None:
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        pid = str(key or "").lower()
        for prefix, app_id in self._prefixes:
            if pid.startswith(prefix + "."):
                return app_id
        return None

    def get(self, key, default=None):  # type: ignore[override]
        found = self._find(key)
        return default if found is None else found

    def __getitem__(self, key):
        found = self._find(key)
        if found is None:
            raise KeyError(key)
        return found

    def __contains__(self, key) -> bool:
        return self._find(key) is not None


def attribute_products(reg: dict, default_app: str, tier_products: set[str],
                       unlock_products: set[str]) -> ProductApps:
    """The map every admin view uses: registry first, then bundle prefix."""
    return ProductApps(product_app_map(reg, default_app, tier_products, unlock_products),
                       bundle_prefixes(reg, default_app, tier_products | unlock_products))


def _add(bucket: dict, currency: str | None, amount: float) -> None:
    c = currency or "?"
    bucket[c] = round(bucket.get(c, 0.0) + amount, 2)


async def portfolio(db: aiosqlite.Connection, *, days: int, apps_filter: tuple[str, ...],
                    stores: tuple[str, ...], reg: dict, default_app: str,
                    product_apps: dict[str, str], now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    start = window_start(now, days)
    prior_start = start - timedelta(days=max(int(days), 1))
    since, prior_since = start.isoformat(), prior_start.isoformat()
    day_keys = [(start + timedelta(days=i)).date().isoformat() for i in range(max(int(days), 1))]

    registry_ids = list(((reg or {}).get("apps") or {}).keys())
    rows: dict[str, dict] = {}

    def row(app_id: str) -> dict:
        if app_id not in rows:
            entry = ((reg or {}).get("apps") or {}).get(app_id) or {}
            rows[app_id] = {
                "app": app_id, "label": entry.get("display_name") or entry.get("label") or app_id,
                "ai_cost_usd": 0.0, "ai_cost_prior_usd": 0.0, "calls": 0, "callers": 0,
                "money_in": {"subscriptions": {}, "unlocks": {}, "app_purchases": {}, "total": {}},
                "daily": {d: {"cost_usd": 0.0, "money_in_usd": 0.0} for d in day_keys},
                "fx": {"converted": {}, "unconverted": {}}, "_usd": 0.0,
            }
        return rows[app_id]

    for app_id in registry_ids:
        if not apps_filter or app_id in apps_filter:
            row(app_id)

    excluded = " AND (user_id IS NULL OR user_id NOT IN (SELECT id FROM users WHERE exclude_from_stats = 1))"
    app_where = (" AND COALESCE(app_id, 'unknown') IN (" + ",".join("?" * len(apps_filter)) + ")") if apps_filter else ""

    # --- AI cost (a store does not apply: calls are not bought in a store)
    async with db.execute(
        "SELECT COALESCE(app_id, 'unknown') AS app, substr(request_timestamp, 1, 10) AS day, "
        "COUNT(*) AS n, COALESCE(SUM(estimated_cost_usd), 0) AS cost "
        "FROM usage_log WHERE request_timestamp >= ?" + excluded + app_where + " GROUP BY app, day",
        (since, *apps_filter)) as cur:
        async for r in cur:
            a = row(r[0])
            a["calls"] += r[2]
            a["ai_cost_usd"] += r[3]
            if r[1] in a["daily"]:
                a["daily"][r[1]]["cost_usd"] += r[3]
    async with db.execute(
        "SELECT COALESCE(app_id, 'unknown') AS app, COUNT(DISTINCT user_id) FROM usage_log "
        "WHERE request_timestamp >= ?" + excluded + app_where + " GROUP BY app",
        (since, *apps_filter)) as cur:
        async for r in cur:
            row(r[0])["callers"] = r[1]
    async with db.execute(
        "SELECT COALESCE(app_id, 'unknown') AS app, COALESCE(SUM(estimated_cost_usd), 0) FROM usage_log "
        "WHERE request_timestamp >= ? AND request_timestamp < ?" + excluded + app_where + " GROUP BY app",
        (prior_since, since, *apps_filter)) as cur:
        async for r in cur:
            if r[0] in rows:
                rows[r[0]]["ai_cost_prior_usd"] = r[1]

    unattributed: dict[str, dict] = {}
    # Every charge is collected first, then valued in USD at its own day's
    # rate (app/services/fx.py), then placed. A charge with no rate keeps
    # its currency and lands in `fx.unconverted`, never in a USD sum.
    charges: list[tuple] = []

    def money(app_id: str | None, product_id: str | None, kind: str, currency: str | None,
              amount: float, ts: str | None) -> None:
        charges.append((app_id, product_id, kind, currency, amount, ts))

    def _fx_add(fx: dict, currency: str | None, amount: float, usd: float | None) -> None:
        c = currency or "?"
        if c.upper() == "USD":
            return
        if usd is None:
            _add(fx["unconverted"], c, amount)
        else:
            e = fx["converted"].setdefault(c, {"amount": 0.0, "usd": 0.0})
            e["amount"] = round(e["amount"] + amount, 2)
            e["usd"] = round(e["usd"] + usd, 2)

    def place(app_id, product_id, kind, currency, amount, ts, usd) -> None:
        if not app_id:
            if apps_filter:
                return      # an app filter is on, and this money is no app's
            u = unattributed.setdefault(product_id or "?", {
                "product_id": product_id, "money_in": {}, "money_in_usd": 0.0,
                "fx": {"converted": {}, "unconverted": {}}})
            _add(u["money_in"], currency, amount)
            if usd is not None:
                u["money_in_usd"] = round(u["money_in_usd"] + usd, 2)
            _fx_add(u["fx"], currency, amount, usd)
            return
        if apps_filter and app_id not in apps_filter:
            return
        a = row(app_id)
        _add(a["money_in"][kind], currency, amount)
        _add(a["money_in"]["total"], currency, amount)
        _fx_add(a["fx"], currency, amount, usd)
        if usd is not None:
            a["_usd"] += usd
            day = (ts or "")[:10]
            if day in a["daily"]:
                a["daily"][day]["money_in_usd"] += usd

    # --- subscription charges: one per transaction, Production, paid > 0
    s_where, s_params = await store_clause(db, "subscription_events", stores)
    async with db.execute(
        # One charge per (transaction, currency), as subscriptions.py's
        # received_to_date counts it: a later notice that reuses the
        # transaction under another product id must not count it again. The
        # product is the earliest priced row's (qa-ux r5 on #1345).
        "SELECT product_id, currency, p, effective_at FROM ("
        "  SELECT product_id, currency, effective_at,"
        "    MAX(price_paid) OVER w AS p,"
        "    ROW_NUMBER() OVER (w ORDER BY effective_at, recorded_at, id) AS rn"
        "  FROM subscription_events WHERE environment = ? AND price_paid > 0 AND effective_at >= ?"
        + s_where +
        "  WINDOW w AS (PARTITION BY COALESCE(transaction_id, id), currency)"
        ") WHERE rn = 1",
        (PRODUCTION, since, *s_params)) as cur:
        async for r in cur:
            money(product_apps.get(r[0] or ""), r[0], "subscriptions", r[1], r[2] or 0.0, r[3])

    # --- one-time unlocks
    p_where, p_params = await store_clause(db, "purchases", stores)
    async with db.execute(
        "SELECT product_id, currency, price_paid, COALESCE(purchased_at, recorded_at) "
        "FROM purchases WHERE environment = ? AND revoked_at IS NULL AND price_paid > 0 "
        "AND COALESCE(purchased_at, recorded_at) >= ?" + p_where,
        (PRODUCTION, since, *p_params)) as cur:
        async for r in cur:
            money(product_apps.get(r[0] or ""), r[0], "unlocks", r[1], r[2] or 0.0, r[3])

    # --- paid-app purchases: the row names its app
    a_where, a_params = await store_clause(db, "app_purchases", stores)
    async with db.execute(
        "SELECT app_id, product_id, currency, price_milli, COALESCE(purchased_at, recorded_at) "
        "FROM app_purchases WHERE environment = ? AND revoked_at IS NULL AND price_milli > 0 "
        "AND COALESCE(purchased_at, recorded_at) >= ?" + a_where,
        (PRODUCTION, since, *a_params)) as cur:
        async for r in cur:
            money(r[0], r[1], "app_purchases", r[2], (r[3] or 0) / 1000.0, r[4])

    from app.services import fx as _fx
    rates = await _fx.usd_rates(db, [(c[3], c[5]) for c in charges], now)
    for c in charges:
        place(*c, _fx.to_usd(rates, c[3], c[5], c[4]))

    # Which apps have EVER had money recorded, in any window and any store
    # the filter allows. An app with none (Tech Rehearsal on 2026-12-08:
    # its charges were not being written) must read "money not recorded",
    # never as a loss of its whole AI cost.
    recorded: set[str] = set()
    async with db.execute(
        "SELECT DISTINCT product_id FROM subscription_events WHERE environment = ? AND price_paid > 0"
        + s_where, (PRODUCTION, *s_params)) as cur:
        async for r in cur:
            if product_apps.get(r[0] or ""):
                recorded.add(product_apps.get(r[0] or ""))
    async with db.execute(
        "SELECT DISTINCT product_id FROM purchases WHERE environment = ? AND price_paid > 0" + p_where,
        (PRODUCTION, *p_params)) as cur:
        async for r in cur:
            if product_apps.get(r[0] or ""):
                recorded.add(product_apps.get(r[0] or ""))
    async with db.execute(
        "SELECT DISTINCT app_id FROM app_purchases WHERE environment = ? AND price_milli > 0" + a_where,
        (PRODUCTION, *a_params)) as cur:
        async for r in cur:
            recorded.add(r[0])

    out_apps = []
    for a in rows.values():
        a["ai_cost_usd"] = round(a["ai_cost_usd"], 4)
        a["ai_cost_prior_usd"] = round(a["ai_cost_prior_usd"], 4)
        # money_in_usd: USD charges plus every other currency at its charge
        # day's rate (2026-12-18; before this it was USD charges only). The
        # margin is exact when every charge had a rate; when one did not
        # (`fx.unconverted`), margin_floor_usd is the USD value minus AI
        # cost, which the unconverted money can only add to.
        a["money_in_usd"] = round(a.pop("_usd"), 2)
        unconverted = bool(a["fx"]["unconverted"])
        a["money_recorded"] = a["app"] in recorded
        a["margin_usd"] = (round(a["money_in_usd"] - a["ai_cost_usd"], 2)
                           if a["money_recorded"] and not unconverted else None)
        a["margin_floor_usd"] = (round(a["money_in_usd"] - a["ai_cost_usd"], 2)
                                 if a["money_recorded"] and unconverted and a["money_in_usd"] > 0 else None)
        a["daily"] = [{"day": d, "cost_usd": round(v["cost_usd"], 4),
                       "money_in_usd": round(v["money_in_usd"], 2)} for d, v in a["daily"].items()]
        out_apps.append(a)
    order = {app_id: i for i, app_id in enumerate(registry_ids)}
    out_apps.sort(key=lambda a: (-(a["money_in_usd"] + a["ai_cost_usd"]), order.get(a["app"], 99)))

    totals_money: dict[str, float] = {}
    totals_unconverted: dict[str, float] = {}
    for a in out_apps:
        for c, v in a["money_in"]["total"].items():
            _add(totals_money, c, v)
        for c, v in a["fx"]["unconverted"].items():
            _add(totals_unconverted, c, v)
    # The whole business includes money no app claims (2026-12-08), still
    # per currency: nothing is converted, so EUR never lands in a USD sum.
    for u in unattributed.values():
        for c, v in u["money_in"].items():
            _add(totals_money, c, v)
        for c, v in u["fx"]["unconverted"].items():
            _add(totals_unconverted, c, v)
    return {
        "days": days,
        "window": {"from": since, "to": now.isoformat()},
        "app_filter": list(apps_filter),
        "store_filter": list(stores),
        "money_basis": ("gross charges, Production, before store commission; money_in by currency as "
                        "charged, money_in_usd at each charge day's ECB rate (about, not the store payout)"),
        "money_includes_stats_excluded": True,
        # usage_log has no store: with a store filter, money narrows to that
        # store and AI cost stays every store's. The page labels it.
        "ai_cost_scope": "all_stores",
        "apps": out_apps,
        "unattributed": sorted(unattributed.values(), key=lambda u: u["product_id"] or ""),
        "totals": {
            "ai_cost_usd": round(sum(a["ai_cost_usd"] for a in out_apps), 4),
            "money_in": totals_money,
            "money_in_usd": round(sum(a["money_in_usd"] for a in out_apps)
                                  + sum(u["money_in_usd"] for u in unattributed.values()), 2),
            "unconverted": totals_unconverted,
        },
    }


async def _store_expr(db: aiosqlite.Connection, table: str) -> str:
    from app.services.admin_stores import DEFAULT_STORE, has_store_column
    return f"COALESCE(store, '{DEFAULT_STORE}')" if await has_store_column(db, table) else f"'{DEFAULT_STORE}'"


async def store_matrix(db: aiosqlite.Connection, *, days: int, apps_filter: tuple[str, ...],
                       reg: dict, product_apps: dict[str, str], store_ids: list[str],
                       app_rows: list[dict]) -> dict:
    """Apps by stores for one window (2026-12-08): each cell is the money in
    from that store for that app (gross, Production, by currency, the same
    three sources and rules as the cards), its payers, and whether money
    was EVER recorded for that app in that store. A cell with none reads
    "not recorded" on the page, never $0 of loss.

    Payers: distinct accounts with a charge in the window; a paid-app
    purchase carries no account, so each original transaction is one payer.

    AI cost is per app, never per cell: usage_log has no store, and
    splitting it across stores would be a guess. The row carries the app's
    AI cost and margin (from `app_rows`, the cards' own figures)."""
    since = window_start(datetime.now(timezone.utc), days).isoformat()
    cells: dict[tuple[str, str], dict] = {}

    def cell(app_id: str, store: str) -> dict:
        return cells.setdefault((app_id, store), {"money_in": {}, "payers": set(), "recorded": False,
                                                  "usd": 0.0, "unconverted": {}})

    # (app, store, currency, amount, charge timestamp), valued in USD below.
    charges: list[tuple] = []

    def keep(app_id: str | None) -> bool:
        return bool(app_id) and (not apps_filter or app_id in apps_filter)

    se = await _store_expr(db, "subscription_events")
    async with db.execute(
            # One charge per (transaction, currency); product from the
            # earliest priced row, as in portfolio() above.
            "SELECT product_id, currency, p, st, user_id, effective_at FROM ("
            f"  SELECT product_id, currency, {se} AS st, user_id, effective_at,"
            "    MAX(price_paid) OVER w AS p,"
            "    ROW_NUMBER() OVER (w ORDER BY effective_at, recorded_at, id) AS rn"
            "  FROM subscription_events WHERE environment = ? AND price_paid > 0 AND effective_at >= ?"
            "  WINDOW w AS (PARTITION BY COALESCE(transaction_id, id), currency)"
            ") WHERE rn = 1", (PRODUCTION, since)) as cur:
        async for r in cur:
            app_id = product_apps.get(r[0] or "")
            if keep(app_id):
                c = cell(app_id, r[3])
                charges.append((app_id, r[3], r[1], r[2] or 0.0, r[5]))
                c["payers"].add("u:" + str(r[4]))
    pe = await _store_expr(db, "purchases")
    async with db.execute(
            f"SELECT product_id, currency, price_paid, {pe}, user_id, COALESCE(purchased_at, recorded_at) FROM purchases "
            "WHERE environment = ? AND revoked_at IS NULL AND price_paid > 0 "
            "AND COALESCE(purchased_at, recorded_at) >= ?", (PRODUCTION, since)) as cur:
        async for r in cur:
            app_id = product_apps.get(r[0] or "")
            if keep(app_id):
                c = cell(app_id, r[3])
                charges.append((app_id, r[3], r[1], r[2] or 0.0, r[5]))
                c["payers"].add("u:" + str(r[4]))
    ae = await _store_expr(db, "app_purchases")
    async with db.execute(
            f"SELECT app_id, currency, price_milli, {ae}, COALESCE(original_transaction_id, transaction_id), "
            "COALESCE(purchased_at, recorded_at) "
            "FROM app_purchases WHERE environment = ? AND revoked_at IS NULL AND price_milli > 0 "
            "AND COALESCE(purchased_at, recorded_at) >= ?", (PRODUCTION, since)) as cur:
        async for r in cur:
            if keep(r[0]):
                c = cell(r[0], r[3])
                charges.append((r[0], r[3], r[1], (r[2] or 0) / 1000.0, r[5]))
                c["payers"].add("t:" + str(r[4]))

    from app.services import fx as _fx
    rates = await _fx.usd_rates(db, [(ch[2], ch[4]) for ch in charges])
    for app_id, store, cur_code, amount, ts in charges:
        c = cell(app_id, store)
        _add(c["money_in"], cur_code, amount)
        usd = _fx.to_usd(rates, cur_code, ts, amount)
        if usd is None:
            _add(c["unconverted"], cur_code, amount)
        else:
            c["usd"] += usd

    # ever recorded, per (app, store), any window
    for sql, by_product in (
            (f"SELECT DISTINCT product_id, {se} FROM subscription_events WHERE environment = ? AND price_paid > 0", True),
            (f"SELECT DISTINCT product_id, {pe} FROM purchases WHERE environment = ? AND price_paid > 0", True),
            (f"SELECT DISTINCT app_id, {ae} FROM app_purchases WHERE environment = ? AND price_milli > 0", False)):
        async with db.execute(sql, (PRODUCTION,)) as cur:
            async for r in cur:
                app_id = product_apps.get(r[0] or "") if by_product else r[0]
                if keep(app_id):
                    cell(app_id, r[1])["recorded"] = True

    stores = list(store_ids)
    for (_, s) in cells:
        if s not in stores:
            stores.append(s)
    rows = []
    for a in app_rows:
        if a["app"] == "unknown":
            continue
        out = {}
        for s in stores:
            c = cells.get((a["app"], s))
            if c is None:
                out[s] = {"money_in": {}, "money_in_usd": 0.0, "unconverted": {}, "payers": 0, "recorded": False}
            else:
                out[s] = {"money_in": {k: round(v, 2) for k, v in c["money_in"].items()},
                          # USD plus other currencies at the charge day's rate
                          "money_in_usd": round(c["usd"], 2),
                          "unconverted": c["unconverted"],
                          "payers": len(c["payers"]), "recorded": c["recorded"]}
        # Row margin over EVERY store's money (the page's store filter does not
        # narrow a matrix whose columns are the stores), in USD with other
        # currencies converted, and only when money was ever recorded for the
        # app somewhere. A charge with no rate makes it a floor.
        unconverted = any(c["unconverted"] for c in out.values())
        recorded = any(c["recorded"] for c in out.values())
        money_usd = round(sum(c["money_in_usd"] for c in out.values()), 2)
        margin = round(money_usd - a["ai_cost_usd"], 2) if recorded and not unconverted else None
        floor = round(money_usd - a["ai_cost_usd"], 2) if recorded and unconverted and money_usd > 0 else None
        rows.append({"app": a["app"], "label": a["label"], "ai_cost_usd": a["ai_cost_usd"],
                     "money_in_usd": money_usd, "margin_usd": margin, "margin_floor_usd": floor,
                     "money_recorded": recorded,
                     "payers": sum(c["payers"] for c in out.values()), "cells": out})
    return {"stores": stores, "rows": rows, "ai_cost_scope": "per_app"}
