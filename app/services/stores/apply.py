"""What a verified non-Apple purchase is allowed to change, and nothing more.

Apple purchases keep their own long-standing paths (/v1/verify-receipt and
the Apple webhook); nothing here is reached for Apple. For every other store
a verified purchase is routed by what its product buys (stores.catalog):

    app_plan   an app's own plan: one app_entitlements row per (app, purchase),
               with store set, exactly the row Tech Rehearsal's Apple plan
               uses, so plan checks need no store awareness at all
    ledger     an app whose purchases are client-gated (apps.yml
               purchase_ledger): recorded in app_purchases, never granted
    tier       Shoulder Surf's users.tier: NOT granted from another store yet.
    unlock     Same. Both write users-level state that one Apple subscription
               slot governs today, and opening them to a second store is a
               product decision, not plumbing. The purchase is reported back
               as verified and not granted, and it is left unacknowledged, so
               Google refunds it after three days rather than keeping money
               for nothing.
    unknown    not configured: same as above.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import aiosqlite

from app.services.stores.base import (
    EVENT_EXPIRED, EVENT_REFUNDED, EVENT_REVOKED, KIND_ONE_TIME, ProductMapping,
    StoreNotification, VerifiedPurchase,
)

logger = logging.getLogger("ghostpour.stores.apply")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def record_ledger(db: aiosqlite.Connection, *, app_id: str,
                        purchase: VerifiedPurchase) -> str:
    """One row in app_purchases. recorded | duplicate."""
    cur = await db.execute(
        """INSERT OR IGNORE INTO app_purchases
             (transaction_id, original_transaction_id, app_id, bundle_id, product_id,
              app_account_token, purchased_at, price_milli, currency, storefront,
              environment, recorded_at, store)
           VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, ?)""",
        (ledger_transaction_id(purchase), purchase.purchase_id, app_id,
         purchase.app_ref or "", purchase.product_id,
         (purchase.account_ref or "").lower() or None, purchase.purchased_at,
         purchase.currency, purchase.environment, _now(), purchase.store))
    await db.commit()
    return "recorded" if cur.rowcount else "duplicate"


def ledger_transaction_id(purchase: VerifiedPurchase) -> str | None:
    """The app_purchases primary key record_ledger writes for a purchase."""
    return purchase.transaction_id or purchase.purchase_id


async def ledger_row(db: aiosqlite.Connection, *, app_id: str,
                     purchase: VerifiedPurchase) -> dict | None:
    """The ledger row this purchase wrote (or found), as stored."""
    cur = await db.execute(
        "SELECT app_account_token, price_milli, currency FROM app_purchases "
        "WHERE transaction_id = ? AND app_id = ? AND store = ?",
        (ledger_transaction_id(purchase), app_id, purchase.store))
    row = await cur.fetchone()
    return dict(row) if row else None


async def record_ledger_price(db: aiosqlite.Connection, *, app_id: str,
                              purchase: VerifiedPurchase, charge: dict | None) -> str:
    """Fill the price on a ledger row from what the store says was paid
    (Google's order total, in the same milli units Apple signs).
    priced | none. Only a row with no price yet is touched, so a retry or a
    restore never rewrites a price already on file."""
    if not charge or charge.get("price_milli") is None or not charge.get("currency"):
        return "none"
    cur = await db.execute(
        "UPDATE app_purchases SET price_milli = ?, currency = ? "
        "WHERE transaction_id = ? AND app_id = ? AND store = ? AND price_milli IS NULL",
        (int(charge["price_milli"]), str(charge["currency"]),
         ledger_transaction_id(purchase), app_id, purchase.store))
    await db.commit()
    return "priced" if cur.rowcount else "none"


async def record_charge(db: aiosqlite.Connection, *, app_id: str,
                        purchase: VerifiedPurchase, mapping: ProductMapping,
                        charge: dict | None) -> str:
    """One app_purchases row for a verified non-Apple app-plan transaction,
    the row #1319 writes for an Apple plan: per transaction (Google's order
    id), with the price and currency the STORE reported, its store, and the
    store's own date for the charge. Idempotent on the transaction id.
    recorded | duplicate | none. `charge` None (the store gave no price,
    which is always the case for Amazon RVS) records nothing, because an
    unknown price must never read as free."""
    from app.services import app_purchases
    if not charge:
        return "none"
    return await app_purchases.record_plan_charge(
        db, app_id=app_id, bundle_id=purchase.app_ref,
        transaction_id=purchase.transaction_id,
        original_transaction_id=purchase.purchase_id,
        product_id=mapping.canonical_product_id, price_milli=charge.get("price_milli"),
        currency=charge.get("currency"), purchased_at=charge.get("charged_at"),
        environment=purchase.environment,
        app_account_token=purchase.account_ref,
        purchased_at_signed=bool(charge.get("charged_at")), store=purchase.store)


async def _end_linked(db, *, app_id: str, purchase: VerifiedPurchase) -> None:
    """Google: an upgrade or re-signup carries the OLD token in
    linkedPurchaseToken. The old row ends so one person never holds two
    active plans for one subscription."""
    linked = (purchase.raw or {}).get("linkedPurchaseToken")
    if linked and linked != purchase.purchase_id:
        await db.execute(
            "UPDATE app_entitlements SET status = 'expired', updated_at = ? "
            "WHERE app_id = ? AND original_transaction_id = ? AND store = ? AND status = 'active'",
            (_now(), app_id, linked, purchase.store))


async def grant_verified(db: aiosqlite.Connection, *, user_id: str,
                         purchase: VerifiedPurchase, mapping: ProductMapping,
                         app_id: str | None) -> dict:
    """Apply a purchase a client just had verified. Returns what happened,
    in a shape the client can compare (rule 4: check the echo)."""
    from app.services import app_entitlements
    from app.services.stores import catalog
    if not purchase.entitled:
        # Before the ledger branch on purpose: a pending or canceled Google
        # purchase is not a sale, so a ledger app records nothing for it
        # (agreed with N-400 Android, 2026-12-09).
        return {"granted": False, "reason": "not_entitled", "status": purchase.status}
    if app_id and catalog.is_ledger_app(app_id):
        action = await record_ledger(db, app_id=app_id, purchase=purchase)
        return {"granted": False, "recorded": action, "reason": "client_gated_app"}
    if mapping.kind != "app_plan":
        return {"granted": False, "reason": ("unknown_product" if mapping.kind == "unknown"
                                             else f"{mapping.kind}_not_enabled_for_store")}
    if app_id and mapping.app_id != app_id:
        return {"granted": False, "reason": "product_belongs_to_another_app"}
    await _end_linked(db, app_id=mapping.app_id, purchase=purchase)
    row = await app_entitlements.record(
        db, app_id=mapping.app_id, user_id=user_id,
        original_transaction_id=purchase.purchase_id, product_id=mapping.canonical_product_id,
        expires_at=purchase.expires_at, trial=purchase.is_trial,
        environment=purchase.environment, transaction_id=purchase.transaction_id,
        source="verify_purchase", store=purchase.store)
    plan = app_entitlements.PAID if app_entitlements.row_is_active(row) else app_entitlements.FREE
    return {"granted": True,
            "entitlement": app_entitlements.read_back(mapping.app_id, plan, row)}


async def apply_notification(db: aiosqlite.Connection, *, note: StoreNotification,
                             app_id: str, purchase: VerifiedPurchase | None,
                             mapping: ProductMapping | None) -> dict:
    """Apply a server notification after the caller re-read the purchase from
    the store (`purchase`, None when the store has no record any more).

    Only rows this store already wrote are changed, plus one case that
    creates a row: an app plan whose purchase carries the GP user id as the
    store's account reference (Google obfuscatedExternalAccountId), the same
    way Apple's appAccountToken lets a notification beat the client."""
    from app.services import app_entitlements
    from app.services.stores import catalog
    token = note.purchase_id
    if not token:
        return {"action": "skipped", "reason": "no_purchase_id"}

    if note.event == EVENT_REFUNDED or (note.event == EVENT_REVOKED and purchase is None):
        status = "refunded" if note.event == EVENT_REFUNDED else "revoked"
        cur = await db.execute(
            "UPDATE app_entitlements SET status = ?, updated_at = ? "
            "WHERE app_id = ? AND original_transaction_id = ? AND store = ?",
            (status, _now(), app_id, token, note.store))
        # The store's own time for the void: voidedTimeMillis if Google sends
        # it, else the notification's eventTimeMillis (the RTDN voided payload
        # may carry only the latter), else now.
        cur2 = await db.execute(
            "UPDATE app_purchases SET revoked_at = ?, revoke_reason = ? "
            "WHERE revoked_at IS NULL AND store = ? AND app_id = ? "
            "AND (original_transaction_id = ? OR transaction_id = ?)",
            (note.voided_at or note.event_time or _now(), status, note.store, app_id, token, token))
        await db.commit()
        return {"action": f"entitlement_{status}", "rows": cur.rowcount + cur2.rowcount}

    if purchase is None:
        return {"action": "skipped", "reason": "store_has_no_record"}

    if catalog.is_ledger_app(app_id):
        if purchase.kind == KIND_ONE_TIME and purchase.entitled:
            return {"action": "ledger_" + await record_ledger(db, app_id=app_id, purchase=purchase)}
        return {"action": "none", "reason": "client_gated_app"}

    if mapping is None or mapping.kind != "app_plan" or mapping.app_id != app_id:
        return {"action": "none", "reason": "not_an_app_plan"}

    row = await (await db.execute(
        "SELECT * FROM app_entitlements WHERE app_id = ? AND original_transaction_id = ? AND store = ?",
        (app_id, token, note.store))).fetchone()
    row = dict(row) if row else None
    user_id = row["user_id"] if row else None
    if user_id is None and purchase.account_ref:
        hit = await (await db.execute(
            "SELECT id FROM users WHERE id = ?", (purchase.account_ref.lower(),))).fetchone()
        user_id = hit[0] if hit else None
    if user_id is None:
        logger.warning("store_notification_no_account store=%s app=%s event=%s",
                       note.store, app_id, note.event)
        return {"action": "skipped", "reason": "user_not_found"}
    if row and row.get("status") in ("revoked", "refunded"):
        return {"action": "ignored", "reason": "plan_" + row["status"]}

    status = "active" if purchase.entitled else (
        "revoked" if note.event == EVENT_REVOKED else "expired")
    if note.event == EVENT_EXPIRED and purchase.entitled:
        # The store says expired, its own record says live: trust the record
        # (it was read after the notification was sent).
        status = "active"
    if status == "active":
        await _end_linked(db, app_id=app_id, purchase=purchase)
    await app_entitlements.record(
        db, app_id=app_id, user_id=user_id, original_transaction_id=token,
        product_id=mapping.canonical_product_id,
        expires_at=purchase.expires_at or (row or {}).get("expires_at"),
        trial=purchase.is_trial, environment=purchase.environment,
        transaction_id=purchase.transaction_id, source=f"{note.store}_notification",
        status=status, store=note.store)
    return {"action": "entitlement_" + status}
