"""Spend caps for anonymous accounts of an app that gives them an allowance.

ShoulderSurf's anonymous accounts (2026-09-26) get NOTHING until a purchase
binds a plan (app/services/allowance.py), because minting one is a single
unauthenticated call. N-400 is different (Scott, 2026-10-05): the interview,
which is all of its GP spend, is free, and the user pays only at print. So an
anonymous N-400 install needs a real allowance BEFORE any purchase, and that
allowance is only safe with two ceilings behind it:

    per_install_lifetime_usd   what ONE install may ever spend in this app.
                               Lifetime rather than monthly because one
                               install is one application (the purchase is a
                               consumable, one per application), so a monthly
                               reset would hand the same install a second
                               interview for free every month.
    daily_all_installs_usd     what ALL anonymous accounts together may spend
                               in this app per UTC day. Minting is free and
                               rate limited only per IP, so the per-install
                               cap alone is "cap x installs a scripter
                               bothers to mint". This is the number that
                               bounds a bad day.

Both are dials in the app's served budget doc (`n400/budget`, key
`anonymous`), next to the flat cap. A missing, unreadable or -1 per-install
value means NOT CAPPED, and an anonymous account then falls back to the
ShoulderSurf rule (no allowance at all), so a config failure here fails
closed. The uncapped-and-reachable audit (app_budget) also reads this: an app
in ANONYMOUS_APPS whose anonymous cap is not set is refused and alerted.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import aiosqlite

from app.models.user import ANONYMOUS_SUB_PREFIX

logger = logging.getLogger("ghostpour.anonymous_budget")

CODE_APPLICATION = "n400_application_allowance_used"
CODE_INSTALL = "n400_install_allowance_used"
CODE_DAILY = "n400_daily_capacity_reached"


def wire_code(app_id: str | None, code: str) -> str:
    """The code as the client reads it: the app's own prefix.

    The three constants above are N-400's strings and the route compares
    against them, so they stay. I-765 Helper (2026-10-09) is the N-400
    client with its prefix swapped, so it reads `i765_install_allowance_used`
    and would not recognise the n400 spelling. Swapping the prefix at the
    wire keeps every comparison and every N-400 test byte identical.
    """
    if app_id and app_id != "n400" and code.startswith("n400_"):
        return f"{app_id}_{code[len('n400_'):]}"
    return code

# Covered by idx_usage_user_app_date_cost (user_id, app_id, ...): a prefix
# match on the first two columns, so the table is never read. Planned in
# tests/test_anonymous_budget.py.
# Per application (Scott, 2026-10-06: "do the limit per application"). One
# person may file their own N-400 and then a spouse's on the same phone, so
# the allowance follows the application (metadata.case_id), not the install.
# Calls with no usable case_id share one bucket per install (case_id IS NULL).
APPLICATION_SPEND_SQL = (
    "SELECT COALESCE(SUM(estimated_cost_usd), 0) FROM usage_log "
    "WHERE user_id = ? AND app_id = ? AND case_id IS ?"
)

LIFETIME_SPEND_SQL = (
    "SELECT COALESCE(SUM(estimated_cost_usd), 0) FROM usage_log "
    "WHERE user_id = ? AND app_id = ?"
)

# Every anonymous account's spend in this app since the start of the UTC
# day. idx_usage_app_date_user_cost covers the usage_log side, and users is
# read by primary key. Runs on every anonymous turn, so it is planned too.
DAILY_SPEND_SQL = (
    "SELECT COALESCE(SUM(l.estimated_cost_usd), 0) FROM usage_log l "
    "JOIN users u ON u.id = l.user_id "
    "WHERE l.app_id = ? AND l.request_timestamp >= ? "
    "AND substr(u.apple_sub, 1, " + str(len(ANONYMOUS_SUB_PREFIX)) + ") = ?"
)


# The per-IP rule (Scott, 2026-10-19: "block on ip if they go over $2").
# What OTHER anonymous accounts on this network spent in this app inside the
# window; the caller's own account is left out, so its own per-application
# and per-install allowance still decides its own turns, and a spouse's
# application on the same phone still runs. A reinstall or a scripted mint is
# a new account on the same network, and that is what this refuses. Accounts
# flagged exclude_from_stats (Scott's test installs; TestFlight and Xcode
# mints are flagged at birth) never count against a network, so testing at
# home cannot lock the tester out. Covered by idx_usage_app_ip.
IP_OTHERS_SPEND_SQL = (
    "SELECT COALESCE(SUM(estimated_cost_usd), 0) FROM usage_log "
    "WHERE app_id = ? AND ip_hash = ? AND request_timestamp >= ? AND user_id != ? "
    "AND user_id NOT IN (SELECT id FROM users WHERE exclude_from_stats = 1)"
)

# Fixed and versioned: changing it orphans every key already in usage_log.
_NETWORK_KEY_SALT = "ghostpour/anonymous-network/v1|"


def network_key(ip: str | None) -> str | None:
    """A salted SHA-256 of the IPv4 address, or of the IPv6 /64 prefix,
    because a phone rotates its IPv6 interface id daily and the /64 is the
    network it sits on. None when there is no parsable address."""
    import hashlib
    import ipaddress
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return None
    if addr.version == 6:
        if addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        else:
            addr = ipaddress.ip_network(f"{addr}/64", strict=False).network_address
            return hashlib.sha256(f"{_NETWORK_KEY_SALT}{addr}/64".encode()).hexdigest()
    return hashlib.sha256(f"{_NETWORK_KEY_SALT}{addr}".encode()).hexdigest()


# Apps whose anonymous accounts get an allowance, so their spend is carried
# through a delete. ShoulderSurf's anonymous accounts get none, so nothing of
# theirs is kept after a delete.
# Which apps those are is apps.yml `anonymous_spend_carry` since 2026-12-08,
# read per call through app_registry.anonymous_spend_carry_apps().

# The spend a deleted account of this install already used, added to the
# live sums below. users.apple_sub is UNIQUE and indexed; the carry table is
# read by its primary key.
CARRIED_SQL = (
    "SELECT c.lifetime_usd FROM anonymous_spend_carry c "
    "JOIN users u ON u.apple_sub = c.sub_hash "
    "WHERE u.id = ? AND c.app_id = ?"
)
CARRIED_TODAY_SQL = (
    "SELECT COALESCE(SUM(day_usd), 0) FROM anonymous_spend_carry "
    "WHERE app_id = ? AND day = ?"
)


async def carry_spend_before_delete(db: aiosqlite.Connection, user_id: str,
                                    app_id: str | None) -> list[str]:
    """Before a delete purges usage_log, add this anonymous account's spend in
    each carried app to its carry row. Returns the apps carried. Does not
    commit: it runs inside the delete's own transaction."""
    row = await (await db.execute(
        "SELECT apple_sub FROM users WHERE id = ?", (user_id,))).fetchone()
    sub = row[0] if row else None
    if not sub or not str(sub).startswith(ANONYMOUS_SUB_PREFIX):
        return []
    from app.services.app_registry import anonymous_spend_carry_apps
    apps = [a for a in sorted(anonymous_spend_carry_apps()) if app_id is None or a == app_id]
    now = datetime.now(timezone.utc)
    day, day_start = now.date().isoformat(), _day_start_iso(now)
    carried = []
    for app in apps:
        total = await (await db.execute(LIFETIME_SPEND_SQL, (user_id, app))).fetchone()
        today = await (await db.execute(
            "SELECT COALESCE(SUM(estimated_cost_usd), 0) FROM usage_log "
            "WHERE user_id = ? AND app_id = ? AND request_timestamp >= ?",
            (user_id, app, day_start))).fetchone()
        total, today = float(total[0] or 0.0), float(today[0] or 0.0)
        if total <= 0:
            continue
        await db.execute(
            """INSERT INTO anonymous_spend_carry
                   (sub_hash, app_id, lifetime_usd, day, day_usd, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(sub_hash, app_id) DO UPDATE SET
                   lifetime_usd = lifetime_usd + excluded.lifetime_usd,
                   day_usd = CASE WHEN day = excluded.day
                                  THEN day_usd + excluded.day_usd
                                  ELSE excluded.day_usd END,
                   day = excluded.day,
                   updated_at = excluded.updated_at""",
            (sub, app, total, day, today, now.isoformat()))
        carried.append(app)
    return carried


def _doc(remote_configs: dict | None, apps_registry: dict, app_id: str | None) -> dict:
    from app.services.app_budget import budget_config
    slug = budget_config(apps_registry, app_id).get("config_slug")
    doc = (remote_configs or {}).get(slug) if slug else None
    anon = doc.get("anonymous") if isinstance(doc, dict) else None
    return anon if isinstance(anon, dict) else {}


def _usd(value) -> float | None:
    """A positive dollar amount, or None for absent, -1, or unreadable."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v >= 0 and v != -1 else None


def caps(remote_configs: dict | None, apps_registry: dict,
         app_id: str | None) -> dict | None:
    """{'per_application': $ or None, 'per_install': $, 'daily': $ or None}
    when this app gives anonymous accounts an allowance, else None (no
    allowance, the ShoulderSurf rule). per_install stays REQUIRED: a client
    picks its own case_id, so a fresh id on every call would dodge the
    per-application cap, and the install's lifetime ceiling is what bounds
    that."""
    doc = _doc(remote_configs, apps_registry, app_id)
    per_install = _usd(doc.get("per_install_lifetime_usd"))
    if per_install is None:
        return None
    try:
        window = max(1, int(doc.get("per_ip_window_days") or 30))
    except (TypeError, ValueError):
        window = 30
    return {"per_application": _usd(doc.get("per_application_usd")),
            "per_install": per_install, "daily": _usd(doc.get("daily_all_installs_usd")),
            "per_ip": _usd(doc.get("per_ip_usd")), "per_ip_window_days": window}


def case_id(value) -> str | None:
    """The request's metadata.case_id as stored in usage_log (a lowercased
    UUID or 8 hex characters), or None when absent or malformed, so the gate and the meter agree
    on which bucket a call belongs to."""
    from app.services.usage_tracker import normalize_case_id
    return normalize_case_id(value)


def _day_start_iso(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()


def next_day_iso(now: datetime | None = None) -> str:
    """First instant of the next UTC day, ISO (formatting is the client's job)."""
    now = now or datetime.now(timezone.utc)
    return (now.replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(days=1)).isoformat()


async def check(db: aiosqlite.Connection, user_id: str, app_id: str,
                estimate_usd: float | None, caps_: dict,
                case: str | None = None, *, ip_key: str | None = None) -> tuple[str | None, dict]:
    """(code, info): code is CODE_APPLICATION, CODE_INSTALL or CODE_DAILY when
    this call must be refused, else None. Checked narrowest first (this
    application, then this install, then everyone today), so a user hears
    about their own allowance rather than "try tomorrow".

    An unpriceable call (estimate None) still cannot get an install that is
    ALREADY at its cap through; it can only let one final call cross it, the
    same rule as the flat app budget.
    """
    est = estimate_usd or 0.0
    info = {"app_id": app_id, "case_id": case, "estimate": estimate_usd, "carried": None,
            "per_application": caps_.get("per_application"), "application_spent": None,
            "per_install": caps_["per_install"], "daily": caps_.get("daily"),
            "daily_spent": None}
    per_app = caps_.get("per_application")
    if per_app is not None:
        row = await (await db.execute(APPLICATION_SPEND_SQL, (user_id, app_id, case))).fetchone()
        info["application_spent"] = a = float(row[0] or 0.0) if row else 0.0
        if a >= per_app or a + est > per_app:
            info["spent"] = a
            return CODE_APPLICATION, info
    row = await (await db.execute(LIFETIME_SPEND_SQL, (user_id, app_id))).fetchone()
    spent = float(row[0] or 0.0) if row else 0.0
    # What this install spent before a "Delete all my data" (Scott, 2026-10-08).
    row = await (await db.execute(CARRIED_SQL, (user_id, app_id))).fetchone()
    info["carried"] = carried = float(row[0] or 0.0) if row else 0.0
    spent += carried
    info["spent"] = spent
    if spent >= caps_["per_install"] or spent + est > caps_["per_install"]:
        return CODE_INSTALL, info
    # Other accounts on this network already used the allowance: answered
    # with the install code, so the client words it as this app having used
    # its free interview, with no client change. `reason` tells them apart
    # in the log.
    per_ip = caps_.get("per_ip")
    if per_ip is not None and ip_key:
        since = (datetime.now(timezone.utc)
                 - timedelta(days=caps_.get("per_ip_window_days") or 30)).isoformat()
        row = await (await db.execute(
            IP_OTHERS_SPEND_SQL, (app_id, ip_key, since, user_id))).fetchone()
        info["ip_spent_by_others"] = others = float(row[0] or 0.0) if row else 0.0
        info["per_ip"] = per_ip
        if others >= per_ip:
            info["reason"] = "ip"
            return CODE_INSTALL, info
    daily = caps_.get("daily")
    if daily is not None:
        row = await (await db.execute(
            DAILY_SPEND_SQL, (app_id, _day_start_iso(), ANONYMOUS_SUB_PREFIX))).fetchone()
        day = float(row[0] or 0.0) if row else 0.0
        row = await (await db.execute(
            CARRIED_TODAY_SQL, (app_id, _day_start_iso()[:10]))).fetchone()
        info["daily_spent"] = day = day + (float(row[0] or 0.0) if row else 0.0)
        if day >= daily or day + est > daily:
            return CODE_DAILY, info
    return None, info


def refusal_copy(remote_configs: dict | None, apps_registry: dict,
                 app_id: str | None, code: str) -> dict | None:
    """The served words for this refusal ({text: {locale: str}}), or None."""
    doc = _doc(remote_configs, apps_registry, app_id)
    key = {CODE_APPLICATION: "application_allowance_used",
           CODE_INSTALL: "install_allowance_used"}.get(code, "daily_capacity_reached")
    copy = doc.get(key)
    return copy if isinstance(copy, dict) else None


async def report_daily_cap(db, app_id: str, info: dict, *,
                           from_addr: str = "alerts@noreply.invalid") -> None:
    """Raise ONE incident per app per UTC day when the daily ceiling refuses a
    call, so Scott hears about a bad day while it is happening rather than
    from the dashboard later. Never raises: an alert must not fail the turn."""
    try:
        from app.services.alerting import report_incident
        await report_incident(
            db, category="anonymous_daily_cap",
            subject=f"{app_id}:{_day_start_iso()[:10]}",
            details={"app_id": app_id, "daily_cap_usd": info.get("daily"),
                     "spent_today_usd": round(info.get("daily_spent") or 0.0, 4)},
            from_addr=from_addr)
    except Exception as e:  # noqa: BLE001
        logger.warning("anonymous_daily_cap report failed (non-fatal): %s", e)
