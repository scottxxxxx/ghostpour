"""Record-only purchase ledger for apps whose pay sheet is client-gated
(Scott, 2026-10-18: N-400 purchase stats with no N-400 code change).

N-400 sells one consumable per application and decides on the phone what it
unlocks, so no purchase ever reached GP. Apple's App Store Server
Notifications do, once the app's notification URL points here: every
ONE_TIME_CHARGE and REFUND, signed by Apple, with the time, price and
storefront. This module writes them down and nothing else. It never touches
users, tiers, grants or `purchases` (SS's unlocks).

What a row can NOT say is who bought. The client's appAccountToken is a hash
of the applicant's A-Number, and the A-Number is masked before it leaves the
phone, so GP holds nothing that token can be matched to. The same token on
two rows is the same A-Number, and that is all it says. Which case a purchase
belongs to is inferred in `n400_stats`, and labelled there as inferred.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import aiosqlite

logger = logging.getLogger(__name__)


def ledger_bundles() -> dict[str, str]:
    """{bundle_id: app_id} for every app that opted in with
    `purchase_ledger: true` in apps.yml."""
    from app.routers.config import load_apps
    out: dict[str, str] = {}
    for app_id, spec in (load_apps().get("apps") or {}).items():
        if isinstance(spec, dict) and spec.get("purchase_ledger") and spec.get("bundle_id"):
            out[str(spec["bundle_id"])] = app_id
    return out


def _ms_to_iso(ms) -> str | None:
    if not isinstance(ms, (int, float)):
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


async def record_notification(db: aiosqlite.Connection, *, app_id: str, bundle_id: str,
                              notification_type: str, transaction_info: dict,
                              environment: str | None, store: str = "apple") -> str:
    """Write one Apple notification into app_purchases. Returns the action
    taken: recorded | duplicate | revoked | none."""
    txn = transaction_info.get("transactionId")
    if notification_type == "ONE_TIME_CHARGE":
        if not txn:
            # A NULL TEXT primary key would insert a fresh row on every retry.
            logger.warning("app_purchase with no transactionId app=%s", app_id)
            return "none"
        cur = await db.execute(
            """INSERT OR IGNORE INTO app_purchases
                 (transaction_id, original_transaction_id, app_id, bundle_id, product_id,
                  app_account_token, purchased_at, price_milli, currency, storefront,
                  environment, recorded_at, store)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (txn, transaction_info.get("originalTransactionId"), app_id, bundle_id,
             transaction_info.get("productId"),
             (transaction_info.get("appAccountToken") or "").lower() or None,
             _ms_to_iso(transaction_info.get("purchaseDate")),
             transaction_info.get("price"), transaction_info.get("currency"),
             transaction_info.get("storefront"),
             transaction_info.get("environment") or environment,
             datetime.now(timezone.utc).isoformat(), store))
        await db.commit()
        action = "recorded" if cur.rowcount else "duplicate"
        logger.info("app_purchase_%s app=%s txn=%s product=%s",
                    action, app_id, txn, transaction_info.get("productId"))
        return action
    if notification_type in ("REFUND", "REVOKE"):
        keys = [k for k in (txn, transaction_info.get("originalTransactionId")) if k]
        if not keys:
            return "none"
        marks = ",".join("?" * len(keys))
        when = (_ms_to_iso(transaction_info.get("revocationDate"))
                or datetime.now(timezone.utc).isoformat())
        cur = await db.execute(
            f"UPDATE app_purchases SET revoked_at = ?, revoke_reason = ? "
            f"WHERE revoked_at IS NULL AND (transaction_id IN ({marks}) "
            f"OR original_transaction_id IN ({marks}))",
            (when, notification_type.lower(), *keys, *keys))
        await db.commit()
        logger.info("app_purchase_revoked app=%s txn=%s rows=%s", app_id, txn, cur.rowcount)
        return "revoked"
    return "none"


# --- charges for an app's own plan (Tech Rehearsal and any non-SS app) ---
#
# qa-ux, 2026-12-08: a TR plan charge reached app_entitlements and nothing
# else, so no revenue record ever carried its price and the Portfolio showed
# TR at $0 in with a red margin. The plan path still never touches
# subscription_events, which is Shoulder Surf's tier history (several SS
# reports read a user's events for their environment and first purchase);
# instead every TRANSACTION of the plan becomes one row here, the per-app,
# per-store charge ledger the Portfolio already reads by app_id. One row per
# transaction id (a renewal is a new transaction), price as Apple signed it
# (0 for a free trial, which the money reads skip), refunded rows marked.

async def record_plan_charge(db: aiosqlite.Connection, *, app_id: str,
                             bundle_id: str | None, transaction_id: str | None,
                             original_transaction_id: str | None,
                             product_id: str | None, price_milli: int | None,
                             currency: str | None, purchased_at: str | None,
                             environment: str | None, storefront: str | None = None,
                             app_account_token: str | None = None,
                             purchased_at_signed: bool = False,
                             store: str = "apple") -> str:
    """One plan transaction, once. recorded | duplicate | none.

    `purchased_at` is kept only when the store signed it
    (`purchased_at_signed`); otherwise the row stores NULL and the money
    reads fall back to recorded_at until a signed date arrives. A signed
    date for a row already on file fills a NULL purchased_at and touches
    nothing else: never the price, never revoked_at (QA on #1319)."""
    if not transaction_id or price_milli is None:
        # No id would insert a fresh row on every retry; no price is "the
        # store did not say", which must never read as free.
        return "none"
    if not purchased_at_signed:
        purchased_at = None
    cur = await db.execute(
        """INSERT OR IGNORE INTO app_purchases
             (transaction_id, original_transaction_id, app_id, bundle_id, product_id,
              app_account_token, purchased_at, price_milli, currency, storefront,
              environment, recorded_at, store)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(transaction_id), original_transaction_id, app_id, bundle_id or "", product_id,
         (app_account_token or "").lower() or None, purchased_at, int(price_milli), currency,
         storefront, environment, datetime.now(timezone.utc).isoformat(), store))
    recorded = bool(cur.rowcount)
    if not recorded and purchased_at:
        await db.execute(
            "UPDATE app_purchases SET purchased_at = ? "
            "WHERE transaction_id = ? AND purchased_at IS NULL",
            (purchased_at, str(transaction_id)))
    await db.commit()
    return "recorded" if recorded else "duplicate"


async def revoke_plan_charge(db: aiosqlite.Connection, *, transaction_id: str | None,
                             reason: str, when: str | None = None) -> int:
    """Mark the ONE refunded transaction. Not by original id: a plan's
    earlier renewals were not refunded."""
    if not transaction_id:
        return 0
    cur = await db.execute(
        "UPDATE app_purchases SET revoked_at = ?, revoke_reason = ? "
        "WHERE transaction_id = ? AND revoked_at IS NULL",
        (when or datetime.now(timezone.utc).isoformat(), reason, str(transaction_id)))
    await db.commit()
    return cur.rowcount


def _price_milli(transaction_info: dict) -> int | None:
    try:
        return int(transaction_info["price"]) if transaction_info.get("price") is not None else None
    except (TypeError, ValueError):
        return None


async def record_plan_notification(db: aiosqlite.Connection, *, app_id: str,
                                   bundle_id: str | None, notification_type: str,
                                   transaction_info: dict,
                                   environment: str | None) -> str:
    """The charge side of one Apple notification for an app's plan. Every
    notification carries a transaction; recording it is idempotent, so a
    SUBSCRIBED, DID_RENEW or UPGRADE adds its charge and the rest are
    duplicates. REFUND and REVOKE mark the named transaction."""
    txn = transaction_info.get("transactionId")
    if notification_type in ("REFUND", "REVOKE"):
        n = await revoke_plan_charge(
            db, transaction_id=txn, reason=notification_type.lower(),
            when=_ms_to_iso(transaction_info.get("revocationDate")))
        return "revoked" if n else "none"
    if notification_type == "REFUND_REVERSED" and txn:
        cur = await db.execute(
            "UPDATE app_purchases SET revoked_at = NULL, revoke_reason = NULL "
            "WHERE transaction_id = ? AND revoked_at IS NOT NULL", (str(txn),))
        await db.commit()
        return "restored" if cur.rowcount else "none"
    return await record_plan_charge(
        db, app_id=app_id, bundle_id=bundle_id, transaction_id=txn,
        original_transaction_id=transaction_info.get("originalTransactionId"),
        product_id=transaction_info.get("productId"),
        price_milli=_price_milli(transaction_info), currency=transaction_info.get("currency"),
        purchased_at=_ms_to_iso(transaction_info.get("purchaseDate")),
        environment=transaction_info.get("environment") or environment,
        storefront=transaction_info.get("storefront"),
        app_account_token=transaction_info.get("appAccountToken"),
        purchased_at_signed=True)
