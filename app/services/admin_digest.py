"""What changed: the short list at the top of Overview (2026-12-08).

One read-only pass over the tables the other cards already read, comparing
a window ending now with the window of the same length just before it.
The window is "since your last visit" when the page sends `since`, else the
last 24 hours. Every item is a plain sentence the page shows as text.

What each line counts, and where:

- New subscribers: distinct accounts with a `subscribed` event
  (subscription_events, Production).
- Cancellations: `renewal_status_changed` with subtype AUTO_RENEW_DISABLED,
  that is, a subscriber turned off auto-renew (Production).
- Refunds: `refunded` events (Production).
- Error rate: stats-excluded accounts left out, as Overview and the cost
  line do, then #1313's shared rule (SQL_IS_ERROR and error_rate in
  app/routers/webhooks.py): errors over the rows that stand for a turn's
  outcome, so client_disconnect and `_retry` rows are in neither side and
  every `*_retry_failed` is an error. Reported only when the window has at
  least MIN_CALLS calls and the rate moved by at least one point.
- Cost spikes: AI cost per app (usage_log, stats-excluded accounts left out
  as Overview does) at least SPIKE_RATIO times the prior window and at
  least SPIKE_FLOOR_USD.
- New app versions: an app_version in telemetry_events during the window
  that no earlier retained event carried. Telemetry keeps 30 days, so "new"
  means not seen in the retained days before.

With an app filter, subscription lines count only products the configs
attribute to those apps; usage lines filter on usage_log.app_id and the
versions line on telemetry_events.app_id (a row with none is 'unknown').
"""
from __future__ import annotations

from datetime import datetime, timedelta

import aiosqlite

PRODUCTION = "Production"
MIN_CALLS = 20
SPIKE_RATIO = 1.5
SPIKE_FLOOR_USD = 1.0
MAX_WINDOW = timedelta(days=30)
MIN_WINDOW = timedelta(hours=1)
DEFAULT_WINDOW = timedelta(hours=24)


def window(now: datetime, since: datetime | None) -> tuple[datetime, datetime]:
    """(start, prior_start): the window ends now and the prior one ends at
    start. A `since` outside one hour to thirty days is clamped."""
    span = DEFAULT_WINDOW if since is None else now - since
    span = min(max(span, MIN_WINDOW), MAX_WINDOW)
    return now - span, now - 2 * span


def _plural(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _versus(now_n: int, prior_n: int) -> str:
    if prior_n == now_n:
        return "the same as the window before"
    return f"{'up' if now_n > prior_n else 'down'} from {prior_n:,}"


async def digest(db: aiosqlite.Connection, *, now: datetime, since: datetime | None,
                 apps_filter: tuple[str, ...], product_apps: dict[str, str],
                 labels: dict[str, str]) -> dict:
    start, prior = window(now, since)
    s, p, n = start.isoformat(), prior.isoformat(), now.isoformat()
    items: list[dict] = []

    # --- subscription events, by product so the app filter can apply
    def wanted(product_id: str | None) -> bool:
        return not apps_filter or product_apps.get(product_id or "") in apps_filter

    async def sub_count(where: str, frm: str, to: str) -> int:
        users = set()
        async with db.execute(
                "SELECT user_id, product_id FROM subscription_events WHERE environment = ? "
                "AND effective_at >= ? AND effective_at < ? AND " + where, (PRODUCTION, frm, to)) as cur:
            async for r in cur:
                if wanted(r[1]):
                    users.add(r[0])
        return len(users)

    for kind, where, one, many in (
            ("subscribers", "event_type = 'subscribed'", "new subscriber", "new subscribers"),
            ("cancellations", "event_type = 'renewal_status_changed' AND subtype = 'AUTO_RENEW_DISABLED'",
             "subscriber turned off auto-renew", "subscribers turned off auto-renew"),
            ("refunds", "event_type = 'refunded'", "refund", "refunds")):
        cur_n, prior_n = await sub_count(where, s, n), await sub_count(where, p, s)
        if cur_n or prior_n:
            tone = "good" if kind == "subscribers" and cur_n >= prior_n else (
                "bad" if kind != "subscribers" and cur_n > prior_n else "neutral")
            items.append({"kind": kind, "value": cur_n, "prior": prior_n, "tone": tone,
                          "text": f"{_plural(cur_n, one, many)}, {_versus(cur_n, prior_n)}."})

    # --- usage: error rate and cost per app
    excluded = " AND (user_id IS NULL OR user_id NOT IN (SELECT id FROM users WHERE exclude_from_stats = 1))"
    app_where = (" AND COALESCE(app_id, 'unknown') IN (" + ",".join("?" * len(apps_filter)) + ")"
                 ) if apps_filter else ""

    # #1313's shared rule, imported so the digest cannot drift from the
    # Errors page: a `_retry` row and an abandon are neither error nor turn.
    from app.routers.webhooks import SQL_IS_ABANDONED, SQL_IS_ERROR, SQL_IS_RETRIED, error_rate

    async def rate(frm: str, to: str) -> tuple[int, float | None]:
        async with db.execute(
                f"SELECT COUNT(*), COALESCE(SUM(CASE WHEN {SQL_IS_ERROR} THEN 1 ELSE 0 END), 0), "
                f"COALESCE(SUM(CASE WHEN {SQL_IS_ABANDONED} THEN 1 ELSE 0 END), 0), "
                f"COALESCE(SUM(CASE WHEN {SQL_IS_RETRIED} THEN 1 ELSE 0 END), 0) "
                "FROM usage_log WHERE request_timestamp >= ? AND request_timestamp < ?"
                + excluded + app_where, (frm, to, *apps_filter)) as cur:
            total, errors, abandoned, retried = await cur.fetchone()
        return total - abandoned - retried, error_rate(errors, total, abandoned, retried)

    calls, r_now = await rate(s, n)
    _, r_prior = await rate(p, s)
    if calls >= MIN_CALLS and r_now is not None and r_prior is not None \
            and abs(r_now - r_prior) >= 0.01:
        items.append({"kind": "error_rate", "value": round(r_now, 4), "prior": round(r_prior, 4),
                      "tone": "bad" if r_now > r_prior else "good",
                      "text": f"Error rate {'rose' if r_now > r_prior else 'fell'} to "
                              f"{100 * r_now:.1f}% from {100 * r_prior:.1f}% over {calls:,} calls."})

    async def cost(frm: str, to: str) -> dict[str, float]:
        out: dict[str, float] = {}
        async with db.execute(
                "SELECT COALESCE(app_id, 'unknown'), COALESCE(SUM(estimated_cost_usd), 0) FROM usage_log "
                "WHERE request_timestamp >= ? AND request_timestamp < ?" + excluded + app_where
                + " GROUP BY 1", (frm, to, *apps_filter)) as cur:
            async for r in cur:
                out[r[0]] = r[1]
        return out

    c_now, c_prior = await cost(s, n), await cost(p, s)
    for app_id, v in sorted(c_now.items(), key=lambda kv: -kv[1]):
        before = c_prior.get(app_id, 0.0)
        if v >= SPIKE_FLOOR_USD and v >= SPIKE_RATIO * before:
            label = labels.get(app_id) or ("Calls with no app id" if app_id == "unknown" else app_id)
            items.append({"kind": "cost_spike", "app": app_id, "value": round(v, 2), "prior": round(before, 2),
                          "tone": "bad",
                          "text": f"{label} AI cost ${v:,.2f}, " + (
                              f"{v / before:.1f} times the ${before:,.2f} before." if before > 0
                              else "with none the window before.")})

    # --- new app versions, per app when an app filter is on
    # (telemetry_events.app_id, indexed by idx_telemetry_app). "New" is new
    # for those apps: another app's earlier build of the same number does
    # not hide it.
    tel_where = (" AND COALESCE(app_id, 'unknown') IN (" + ",".join("?" * len(apps_filter)) + ")"
                 ) if apps_filter else ""
    async with db.execute(
            "SELECT app_version, COUNT(DISTINCT device_id) FROM telemetry_events "
            "WHERE app_version IS NOT NULL AND received_at >= ? AND received_at < ?" + tel_where +
            " AND app_version NOT IN (SELECT app_version FROM telemetry_events "
            "WHERE app_version IS NOT NULL AND received_at < ?" + tel_where + ") GROUP BY app_version "
            "ORDER BY app_version", (s, n, *apps_filter, s, *apps_filter)) as cur:
        versions = [(r[0], r[1]) for r in await cur.fetchall()]
    if versions:
        listed = ", ".join(f"{v} on {_plural(d, 'device', 'devices')}" for v, d in versions)
        items.append({"kind": "app_versions", "value": [v for v, _ in versions], "prior": None,
                      "tone": "neutral",
                      "text": f"New app {'version' if len(versions) == 1 else 'versions'} seen: {listed}"
                              "."})

    return {"since": s, "until": n, "prior_since": p,
            "hours": round((now - start).total_seconds() / 3600, 1),
            "items": items, "quiet": not items}
