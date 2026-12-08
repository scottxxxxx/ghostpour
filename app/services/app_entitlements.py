"""An app's own paid plan, held apart from the ShoulderSurf tier.

Tech Rehearsal 1.0 (Scott, 2026-11-30, the smaller version of the contract in
docs/handoffs/gp-tr-entitlement-contract-2026-10-18.md). TR sells its own
subscription, and its users share one user row with ShoulderSurf, so a TR
purchase must never write `users.tier`, the SS allocation or
`users.original_transaction_id` (the ONE SS subscription slot). It lives
here instead: one row per (app, Apple original transaction).

Until this existed TR's paid plan was the client's own `X-TR-Entitlement`
header, which is the least trustworthy input on the request deciding how
much the caller may spend. That header is now ignored for TR. The plan is:

    paid   an active row here, written only from a transaction Apple signed
    free   signed in with Apple, no active row
    none   anonymous, no active row: no allowance at all until a purchase
           binds one or the person signs in (Scott's rule for anonymous
           accounts, 2026-09-26, applied to TR on 2026-10-18)

Which products count is declared per app in apps.yml
(`apps.<id>.entitlement_products`), so a third product is one line there.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import aiosqlite

logger = logging.getLogger("ghostpour.app_entitlements")

PAID, FREE, NONE = "paid", "free", "none"

# An admin grant of the FREE plan to an account that could not earn it the
# normal way (Scott, 2026-12-02: a TR simulator test account that cannot sign
# in with Apple, "give you a free plan like a real user would have"). Stored
# as an app_entitlements row with this status, so it never reads as active
# and never wins over a real purchase. It grants exactly what signing in
# grants, never paid.
GRANTED_FREE = "granted_free"
GRANT_TRANSACTION_ID = "admin-free-grant"
CODE_PLAN_REQUIRED = "techrehearsal_plan_required"

# A plan stays active this long past Apple's expiresDate. A renewal reaches
# GP by the client re-posting its current transaction or by Apple's
# notification, and neither is instant; without slack a person mid-session
# at the renewal minute would drop to free. A lapsed trial costs at most
# one more day at the paid cap.
EXPIRY_GRACE = timedelta(hours=24)

_ENDED = {"EXPIRED": "expired", "GRACE_PERIOD_EXPIRED": "expired",
          "REVOKE": "revoked", "REFUND": "refunded"}
_LIVE = ("SUBSCRIBED", "DID_RENEW", "OFFER_REDEEMED", "DID_CHANGE_RENEWAL_PREF",
         "DID_CHANGE_RENEWAL_STATUS", "DID_FAIL_TO_RENEW", "RENEWAL_EXTENDED",
         "REFUND_REVERSED")

_DEFAULT_PLAN_REQUIRED_CTA = {"text": {
    "en": "Start your free week to use Tech Rehearsal AI, or sign in for the free plan."}}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def products(apps_registry: dict | None, app_id: str | None) -> dict[str, str]:
    """{product id: entitlement} this app sells as its own plan."""
    entry = ((apps_registry or {}).get("apps") or {}).get(app_id or "") or {}
    table = entry.get("entitlement_products") or {}
    return {str(k): str(v) for k, v in table.items()} if isinstance(table, dict) else {}


def app_for_product(apps_registry: dict | None, product_id: str | None) -> str | None:
    """The app whose plan this product buys, or None for anything else."""
    if not product_id:
        return None
    for app_id in ((apps_registry or {}).get("apps") or {}):
        if product_id in products(apps_registry, app_id):
            return app_id
    return None


def is_trial(money: dict | None) -> bool:
    """Apple's own word: an introductory offer whose discount is a free trial."""
    m = money or {}
    return m.get("offer_type") == 1 and (m.get("offer_discount_type") or "").upper() == "FREE_TRIAL"


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def row_is_active(row: dict | None, now: datetime | None = None) -> bool:
    if not row or row.get("status") != "active":
        return False
    expires = _parse(row.get("expires_at"))
    # No expiry on file is "Apple did not say", which only a signed
    # transaction with no expiresDate can produce. It reads as inactive: a
    # subscription always has one, so its absence is not a lifetime plan.
    if expires is None:
        return False
    return expires + EXPIRY_GRACE > (now or _now())


async def current_row(db: aiosqlite.Connection, user_id: str, app_id: str) -> dict | None:
    """The row that best describes this person's plan: an active one if any,
    else the most recently updated."""
    cur = await db.execute(
        "SELECT * FROM app_entitlements WHERE user_id = ? AND app_id = ? "
        "ORDER BY updated_at DESC", (user_id, app_id))
    rows = [dict(r) for r in await cur.fetchall()]
    for r in rows:
        if row_is_active(r):
            return r
    # A real plan's history (expired, refunded) describes the person better
    # than an admin grant, so the grant is the fallback of last resort.
    real = [r for r in rows if r.get("status") != GRANTED_FREE]
    return (real or rows or [None])[0]


async def plan_for(db: aiosqlite.Connection, user, app_id: str) -> str:
    """paid, free or none for this user in this app. See the module docstring."""
    row = await current_row(db, user.id, app_id)
    if row_is_active(row):
        return PAID
    if not getattr(user, "is_anonymous", False):
        return FREE
    if row and row.get("status") == GRANTED_FREE:
        return FREE
    return NONE


async def set_free_grant(db: aiosqlite.Connection, *, user_id: str, app_id: str,
                         granted: bool) -> dict | None:
    """Grant or remove the admin free plan for one account in one app.
    Returns the row as stored, or None after a removal."""
    if granted:
        return await record(
            db, app_id=app_id, user_id=user_id,
            original_transaction_id=f"{GRANT_TRANSACTION_ID}:{user_id}",
            product_id="", expires_at=None, trial=False, environment=None,
            transaction_id=None, source="admin", status=GRANTED_FREE)
    await db.execute(
        "DELETE FROM app_entitlements WHERE app_id = ? AND original_transaction_id = ?",
        (app_id, f"{GRANT_TRANSACTION_ID}:{user_id}"))
    await db.commit()
    return None


def read_back(app_id: str, plan: str, row: dict | None) -> dict:
    """What verify-receipt and GET /v1/entitlement both answer, so the client
    compares one shape (rule 4: check the echo, not the status)."""
    active = row_is_active(row)
    return {
        "app": app_id,
        "entitlement": plan,
        "status": ("active" if active else
                   ("expired" if row and row.get("status") == "active" else
                    (row or {}).get("status") or "none")),
        "is_trial": bool(row and row.get("is_trial")) and active,
        "expires_at": (row or {}).get("expires_at"),
        "original_transaction_id": (row or {}).get("original_transaction_id"),
        "product_id": (row or {}).get("product_id"),
    }


async def record(db: aiosqlite.Connection, *, app_id: str, user_id: str,
                 original_transaction_id: str, product_id: str,
                 expires_at: str | None, trial: bool, environment: str | None,
                 transaction_id: str | None, source: str,
                 status: str = "active", store: str = "apple") -> dict:
    """Write what Apple signed. The caller holds the signed transaction, so
    the row follows the caller: a restore on a second account moves it,
    because one Apple subscription is one plan, never two."""
    now = _now().isoformat()
    await db.execute(
        """INSERT INTO app_entitlements
           (app_id, original_transaction_id, user_id, product_id, status, is_trial,
            expires_at, environment, transaction_id, source, created_at, updated_at, store)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(app_id, original_transaction_id) DO UPDATE SET
             user_id = excluded.user_id, product_id = excluded.product_id,
             status = excluded.status, is_trial = excluded.is_trial,
             expires_at = excluded.expires_at,
             environment = COALESCE(excluded.environment, app_entitlements.environment),
             transaction_id = COALESCE(excluded.transaction_id, app_entitlements.transaction_id),
             source = excluded.source, updated_at = excluded.updated_at,
             store = excluded.store""",
        (app_id, original_transaction_id, user_id, product_id, status, int(trial),
         expires_at, environment, transaction_id, source, now, now, store))
    await db.commit()
    cur = await db.execute(
        "SELECT * FROM app_entitlements WHERE app_id = ? AND original_transaction_id = ?",
        (app_id, original_transaction_id))
    return dict(await cur.fetchone())


async def apply_notification(db: aiosqlite.Connection, *, app_id: str,
                             notification_type: str, transaction_info: dict,
                             expires_at: str | None, trial: bool) -> dict:
    """One Apple server notification for one of this app's plan products.

    The row is found by originalTransactionId, then made from
    appAccountToken (the client sets it to the GP user id) when the
    notification beats the client's own verify-receipt. An ending type that
    arrives after a later expiry is already on file is ignored, so an
    out-of-order EXPIRED cannot end a live plan.
    """
    otid = transaction_info.get("originalTransactionId")
    product_id = transaction_info.get("productId")
    if not otid:
        return {"action": "skipped", "reason": "no_original_transaction_id"}
    cur = await db.execute(
        "SELECT * FROM app_entitlements WHERE app_id = ? AND original_transaction_id = ?",
        (app_id, otid))
    found = await cur.fetchone()
    row = dict(found) if found else None

    user_id = row["user_id"] if row else None
    if user_id is None:
        token = transaction_info.get("appAccountToken")
        if isinstance(token, str) and token:
            hit = await (await db.execute(
                "SELECT id FROM users WHERE id = ?", (token.lower(),))).fetchone()
            user_id = hit[0] if hit else None
    if user_id is None:
        logger.warning("app_entitlement: %s for %s product %s names no account",
                       notification_type, app_id, product_id)
        return {"action": "skipped", "reason": "user_not_found"}

    env = transaction_info.get("environment")
    txn = transaction_info.get("transactionId")
    if notification_type in _ENDED:
        if notification_type in ("EXPIRED", "GRACE_PERIOD_EXPIRED") and row:
            on_file, said = _parse(row.get("expires_at")), _parse(expires_at)
            if on_file and said and on_file > said:
                return {"action": "ignored", "reason": "later_expiry_on_file"}
        await record(
            db, app_id=app_id, user_id=user_id, original_transaction_id=otid,
            product_id=product_id or (row or {}).get("product_id") or "",
            expires_at=expires_at or (row or {}).get("expires_at"),
            trial=bool((row or {}).get("is_trial")), environment=env,
            transaction_id=txn, source="assn", status=_ENDED[notification_type])
        return {"action": "entitlement_" + _ENDED[notification_type]}
    if notification_type in _LIVE:
        # These carry the plan's current transaction. A notification that
        # says nothing about expiry never shortens what is on file.
        if not expires_at:
            return {"action": "none", "type": notification_type}
        if row and row.get("status") in ("revoked", "refunded") \
                and notification_type != "REFUND_REVERSED":
            return {"action": "ignored", "reason": "plan_" + row["status"]}
        await record(
            db, app_id=app_id, user_id=user_id, original_transaction_id=otid,
            product_id=product_id or (row or {}).get("product_id") or "",
            expires_at=expires_at, trial=trial, environment=env,
            transaction_id=txn, source="assn")
        return {"action": "entitlement_active"}
    return {"action": "none", "type": notification_type}


async def merge(db: aiosqlite.Connection, anon_id: str, apple_id: str) -> dict:
    """Move an anonymous account's plans to the Apple account it merged into.

    The Apple account wins, as it does for the SS plan: an app's plan moves
    only when the Apple account has no active one of its own in that app.
    When both hold one, each keeps its own and the caller reports the
    conflict; the anonymous row stays on the closed account."""
    cur = await db.execute(
        "SELECT * FROM app_entitlements WHERE user_id = ?", (anon_id,))
    moved, conflict = 0, False
    for r in [dict(x) for x in await cur.fetchall()]:
        theirs = await current_row(db, apple_id, r["app_id"])
        if row_is_active(r) and row_is_active(theirs):
            conflict = True
            continue
        await db.execute(
            "UPDATE app_entitlements SET user_id = ?, updated_at = ? "
            "WHERE app_id = ? AND original_transaction_id = ?",
            (apple_id, _now().isoformat(), r["app_id"], r["original_transaction_id"]))
        moved += 1
    return {"moved": moved, "conflict": conflict}


def plan_required_code(app_id: str) -> str:
    """The wire code for "this needs a plan". Tech Rehearsal's is the one its
    client already branches on; any other app with its own plan gets the
    same shape under its own id, never TR's name."""
    return CODE_PLAN_REQUIRED if app_id == "techrehearsal" else f"{app_id}_plan_required"


def plan_required_cta(remote_configs: dict | None, app_id: str) -> dict:
    """Served copy for "this needs a plan", with a default when the config
    is unreadable, because a paywall with no words is worse."""
    doc = (remote_configs or {}).get(f"{app_id}/budget") or {}
    cta = doc.get("planRequiredCta")
    if isinstance(cta, dict) and cta.get("text"):
        return cta
    if app_id == "techrehearsal":
        return dict(_DEFAULT_PLAN_REQUIRED_CTA)
    # Another app's fallback must not name Tech Rehearsal (2026-12-08).
    from app.services.app_registry import display_name
    name = display_name(app_id) or app_id
    return {"text": {"en": f"Choose a plan to use {name} AI, or sign in for the free plan."}}


def plan_required_envelope(remote_configs: dict | None, app_id: str,
                           model: str | None, provider: str | None) -> dict:
    """The lean 200 a refused call answers. Never an SSE event: every gate
    that sends this runs before the stream opens."""
    return {
        "text": "",
        "model": model,
        "provider": provider,
        "feature_state": {
            "feature": "chat",
            "app": app_id,
            "entitlement": NONE,
            "budget_exhausted": True,
            "code": plan_required_code(app_id),
            "cta": plan_required_cta(remote_configs, app_id),
        },
    }
