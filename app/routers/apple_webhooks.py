"""Apple App Store Server Notifications V2 webhook.

Receives signed notifications from Apple about subscription lifecycle events
(renewals, cancellations, refunds, billing failures, etc.) and updates user
tiers accordingly.

This endpoint is unauthenticated — Apple POSTs to it directly. Security comes
from JWS signature verification against Apple's certificate chain.

See: https://developer.apple.com/documentation/appstoreservernotifications
"""

import asyncio
import logging
from datetime import datetime, timezone

import aiosqlite
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import get_settings
from app.database import get_db
from app.services import context_quilt as cq
from app.services import subscriptions as subs
from app.services.allocation_reset import compute_next_reset
from app.services.apple_notifications import (
    AppleJWSError,
    decode_notification,
)

logger = logging.getLogger("ghostpour.apple_webhooks")

router = APIRouter()


def _ms_to_iso(ms) -> str | None:
    """Apple timestamps arrive as ms since epoch. Return ISO UTC, or None."""
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


class AppleNotificationRequest(BaseModel):
    signedPayload: str


# Notification types we handle
_UPGRADE_TYPES = {"SUBSCRIBED", "DID_RENEW"}
_DOWNGRADE_TYPES = {"EXPIRED", "REVOKE", "GRACE_PERIOD_EXPIRED"}
_REFUND_TYPES = {"REFUND"}
_BILLING_RETRY_TYPES = {"DID_FAIL_TO_RENEW"}


def _build_product_to_tier(tier_config) -> dict[str, str]:
    """Build a product_id → tier_name mapping from tier config (the shared
    implementation in stores.catalog, so every store maps tiers one way)."""
    from app.services.stores.catalog import tier_product_map
    return tier_product_map(tier_config)


async def _get_user_by_apple_sub(db: aiosqlite.Connection, apple_sub: str) -> dict | None:
    """Look up a user by their Apple subscription original_transaction_id or appAccountToken."""
    # First try apple_sub (Apple's 'sub' claim from Sign In with Apple)
    cursor = await db.execute(
        "SELECT id, tier, is_trial, monthly_used_usd FROM users WHERE apple_sub = ?",
        (apple_sub,),
    )
    row = await cursor.fetchone()
    if row:
        return {"id": row[0], "tier": row[1], "is_trial": row[2], "monthly_used_usd": row[3]}
    return None


async def _downgrade_to_free(db: aiosqlite.Connection, user_id: str, tier_config) -> str:
    """Downgrade a user to the free tier."""
    free_tier = tier_config.tiers.get("free")
    free_limit = free_tier.monthly_cost_limit_usd if free_tier else 0.05
    now = datetime.now(timezone.utc).isoformat()

    await db.execute(
        """UPDATE users SET
            tier = 'free',
            monthly_cost_limit_usd = ?,
            monthly_used_usd = ?,
            overage_balance_usd = 0,
            is_trial = 0,
            trial_start = NULL,
            trial_end = NULL,
            simulated_tier = NULL,
            simulated_exhausted = 0,
            updated_at = ?
           WHERE id = ?""",
        (free_limit, free_limit, now, user_id),
    )
    await db.commit()
    return "free"


async def _alert_if_still_unmatched(
    original_transaction_id, details: dict, grace_seconds: int | None = None,
) -> None:
    """Fire the assn_unmatched alert only if the transaction is STILL
    unmapped after the grace window (verify-receipt usually claims it
    within seconds; live-measured 17s on the 2026-07-27 production
    offer-code test). Own DB connection: runs as a detached task after
    the request's connection is gone. Best-effort, never raises."""
    try:
        settings = get_settings()
        if grace_seconds is None:
            grace_seconds = settings.assn_unmatched_grace_seconds
        if grace_seconds > 0:
            await asyncio.sleep(grace_seconds)
        db_path = settings.database_url.replace("sqlite+aiosqlite:///", "")
        db = await aiosqlite.connect(db_path)
        try:
            if original_transaction_id:
                row = await (await db.execute(
                    "SELECT id FROM users WHERE original_transaction_id = ?",
                    (original_transaction_id,))).fetchone()
                if row:
                    logger.info(
                        "assn_unmatched: otid=%s claimed within the %ss grace "
                        "window; no alert", original_transaction_id, grace_seconds)
                    return
            from app.services.alerting import report_incident
            await report_incident(
                db,
                category="assn_unmatched",
                subject=str(original_transaction_id or "no-otid"),
                details=details,
                from_addr=settings.alert_email_from,
            )
        finally:
            await db.close()
    except Exception:
        logger.exception("assn_unmatched grace check failed (non-fatal)")


async def _upgrade_to_tier(
    db: aiosqlite.Connection,
    user_id: str,
    tier_name: str,
    tier_config,
    apple_expires_date_ms: int | None = None,
) -> str:
    """Upgrade/set a user to a specific tier.

    When `apple_expires_date_ms` is provided, anchors `allocation_resets_at`
    to Apple's authoritative next-renewal timestamp (calendar-month aligned
    with all end-of-month edge cases handled by Apple). Otherwise falls back
    to `now + 1 calendar month`.
    """
    tier = tier_config.tiers.get(tier_name)
    if not tier:
        logger.error("Unknown tier %s for upgrade", tier_name)
        return tier_name

    now = datetime.now(timezone.utc)
    resets_at = compute_next_reset(now, apple_expires_date_ms).isoformat()

    await db.execute(
        """UPDATE users SET
            tier = ?,
            monthly_cost_limit_usd = ?,
            monthly_used_usd = 0,
            overage_balance_usd = 0,
            searches_used = 0,
            allocation_resets_at = ?,
            is_trial = 0,
            trial_start = NULL,
            trial_end = NULL,
            simulated_tier = NULL,
            simulated_exhausted = 0,
            updated_at = ?
           WHERE id = ?""",
        (tier_name, tier.monthly_cost_limit_usd, resets_at, now.isoformat(), user_id),
    )
    await db.commit()
    return tier_name


async def _renew_same_tier(
    db: aiosqlite.Connection,
    user_id: str,
    apple_expires_date_ms: int | None,
) -> None:
    """Apply DID_RENEW for a user already on the right tier.

    Resets `monthly_used_usd` and `searches_used` to 0 and advances
    `allocation_resets_at` to Apple's new `expiresDate`. This is the path
    that historically did nothing except log — leaving subscribers'
    allocations frozen forever.
    """
    now = datetime.now(timezone.utc)
    resets_at = compute_next_reset(now, apple_expires_date_ms).isoformat()
    await db.execute(
        """UPDATE users SET
            monthly_used_usd = 0,
            overage_balance_usd = 0,
            searches_used = 0,
            allocation_resets_at = ?,
            updated_at = ?
           WHERE id = ?""",
        (resets_at, now.isoformat(), user_id),
    )
    await db.commit()


def _is_other_subscription(matched_by_token: bool, user: dict,
                           original_transaction_id: str | None) -> bool:
    """True when an ENDING notification is about a subscription other than
    the one this account's plan rests on (QA D2, 2026-12-08).

    Only reachable through the appAccountToken fallback: the primary lookup
    matched on the notification's own id, so it is by definition the
    account's subscription. The token says WHOSE subscription it is, never
    WHICH: one person can hold a lapsed Production subscription beside a
    live one (2026-10-21, Scott's own account), or two subscriptions under
    two Apple IDs. An EXPIRED or REFUND for the old one must not take the
    plan the current one pays for. An account with NO subscription id on
    file keeps the old behavior: nothing says its plan comes from another
    subscription, and the token is the only link there is.
    """
    if not matched_by_token or not original_transaction_id:
        return False
    current = user.get("original_transaction_id")
    return bool(current) and current != original_transaction_id


def _kept_current_plan(user_id: str, old_tier: str, notification_type: str,
                       original_transaction_id: str | None) -> dict:
    logger.warning(
        "Apple notification: %s for subscription %s is not the one user %s's %s "
        "plan rests on; plan kept", notification_type, original_transaction_id,
        user_id, old_tier)
    return {"status": "received", "action": "none", "reason": "not_current_subscription",
            "tier": old_tier}

# The notifications that move a plan. Only one of these, applied and signed
# LATER, makes an older notification stale (qa-backend round 2 on #1287): a
# DID_RENEW that failed once and is retried after the user turned auto-renew
# off is still a real renewal, so a status-only notice (renewal status,
# billing retry, price increase, test) or a renewal preference change never
# blocks an older one.
_ORDERING_TYPES = ("SUBSCRIBED", "DID_RENEW", "EXPIRED", "GRACE_PERIOD_EXPIRED",
                   "REVOKE", "REFUND")


def _moves_plan(notification_type: str, subtype: str | None) -> bool:
    """True for a notification that moves the plan, so an older one is stale
    behind it. A DID_CHANGE_RENEWAL_PREF UPGRADE moves the plan now (#1277:
    Apple bills the higher plan immediately), so a Plus DID_RENEW retried
    after a Pro upgrade must not put the subscriber back on Plus, the shape
    of the 2026-12-03 case. A DOWNGRADE or crossgrade waits for the next
    renewal and never blocks."""
    if notification_type in _ORDERING_TYPES:
        return True
    return notification_type == "DID_CHANGE_RENEWAL_PREF" and subtype == "UPGRADE"


def _signed_ms(notification: dict) -> int | None:
    try:
        v = notification.get("signedDate")
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


async def _claim_notification(db: aiosqlite.Connection, request: Request,
                              notification: dict) -> dict | None:
    """Apply each notification once, and never after a newer one (QA D8,
    2026-12-08).

    Apple redelivers a notification it believes failed, for days, and
    redeliveries keep their notificationUUID and signedDate. Two things went
    wrong without this: a duplicate DID_RENEW reset the allocation a second
    time, and an EXPIRED that was delayed past a RESUBSCRIBE of the same
    subscription took the new plan away.

    Returns None when this notification should be processed (and records
    it), or the response to send instead. The record is released again if
    processing fails, so Apple's retry is applied rather than swallowed.
    """
    uuid_ = notification.get("notificationUUID")
    signed = _signed_ms(notification)
    data = notification.get("data") or {}
    txn = data.get("signedTransactionInfo")
    otid = txn.get("originalTransactionId") if isinstance(txn, dict) else None
    ntype = notification.get("notificationType") or ""
    if uuid_:
        seen = await (await db.execute(
            "SELECT state, received_at FROM apple_notification_log WHERE notification_uuid = ?",
            (uuid_,))).fetchone()
        if seen and seen[0] == _CLAIMED and uuid_ in _PENDING_MARK:
            # Applied and answered 200; only the 'applied' write is still
            # pending. It IS a duplicate.
            logger.info("Apple notification %s (%s) already applied (mark pending); ignored",
                        uuid_, ntype)
            return {"status": "received", "action": "duplicate"}
        if seen and seen[0] == _CLAIMED and uuid_ not in _PENDING_RELEASE:
            # Claimed and never marked applied: either another request is
            # processing it right now, or a process died (a deploy) between
            # the claim and the outcome. Only age tells them apart.
            if not _claim_is_stale(seen[1]):
                logger.warning(
                    "Apple notification %s (%s) is being processed by another request; "
                    "answering 503 so Apple retries", uuid_, ntype)
                return JSONResponse(status_code=503,
                                    content={"status": "in_progress", "retry": True})
            took = await db.execute(
                "UPDATE apple_notification_log SET received_at = ? "
                "WHERE notification_uuid = ? AND state = ? AND received_at = ?",
                (datetime.now(timezone.utc).isoformat(), uuid_, _CLAIMED, seen[1]))
            await db.commit()
            if took.rowcount != 1:
                return JSONResponse(status_code=503,
                                    content={"status": "in_progress", "retry": True})
            logger.warning(
                "Apple notification %s (%s) has a stale unapplied claim from %s "
                "(a restart before its outcome); processing the redelivery",
                uuid_, ntype, seen[1])
            request.state.assn_claim = uuid_
            seen = None   # not applied: the ordering check below still runs
        elif seen and uuid_ in _PENDING_RELEASE:
            # A claim whose processing FAILED and whose release could not be
            # written yet (the database was locked). The row is there but the
            # notification was never applied. Take the key's lock first so the
            # background release cannot delete the claim while (or after)
            # this redelivery applies it, then look again.
            lock = _claim_lock(uuid_)
            await lock.acquire()
            request.state.assn_claim_lock = lock
            seen = await (await db.execute(
                "SELECT state, received_at FROM apple_notification_log WHERE notification_uuid = ?",
                (uuid_,))).fetchone()
            if uuid_ in _PENDING_RELEASE and seen:
                _PENDING_RELEASE.discard(uuid_)   # the background release stands down
                logger.warning(
                    "Apple notification %s (%s) has an unreleased failed claim; "
                    "processing the redelivery", uuid_, ntype)
                seen = None   # not applied: the ordering check below still runs
        if seen:
            logger.info("Apple notification %s (%s) already applied; ignored", uuid_, ntype)
            return {"status": "received", "action": "duplicate"}
    if otid and signed is not None:
        # Applied rows, plus rows whose outcome committed but whose 'applied'
        # write is still being retried (QA r6 on #1350): those guard the
        # ordering exactly like applied ones.
        marks = sorted(_PENDING_MARK)
        pending_clause = (" OR notification_uuid IN (%s)" % ",".join("?" * len(marks))) if marks else ""
        newest = await (await db.execute(
            "SELECT MAX(signed_date_ms) FROM apple_notification_log "
            "WHERE original_transaction_id = ? AND (state IS NULL OR state = 'applied'%s) "
            "AND (moves_plan = 1 OR "
            "(moves_plan IS NULL AND notification_type IN (%s)))"
            % (pending_clause, ",".join("?" * len(_ORDERING_TYPES))),
            (otid, *marks, *_ORDERING_TYPES))).fetchone()
        if newest and newest[0] is not None and signed < newest[0]:
            logger.warning(
                "Apple notification %s for %s signed %s is older than one already "
                "applied (%s); ignored", ntype, otid, signed, newest[0])
            return {"status": "received", "action": "ignored", "reason": "older_than_applied"}
    if uuid_ or (otid and signed is not None):
        key = uuid_ or f"no-uuid:{otid}:{signed}:{ntype}"
        await db.execute(
            "INSERT OR IGNORE INTO apple_notification_log "
            "(notification_uuid, original_transaction_id, notification_type, "
            " signed_date_ms, received_at, moves_plan, state) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, otid, ntype, signed, datetime.now(timezone.utc).isoformat(),
             1 if _moves_plan(ntype, notification.get("subtype")) else 0, _CLAIMED))
        await db.commit()
        request.state.assn_claim = key
    return None


# Claims whose processing failed but whose release could not be written,
# usually "database is locked" past the busy timeout while another writer
# held the lock (QA r6). Until the release lands, a redelivery of one of
# these is processed rather than answered "duplicate", and a background task
# keeps retrying the delete. Process memory is enough: the lock is transient
# and Apple's first retry comes about an hour later.
_PENDING_RELEASE: set[str] = set()

# The claim row's lifecycle (QA r6 on #1350, b): written 'claimed' before
# processing, set 'applied' once the outcome is committed. Only an applied
# row (or a NULL one: every row from before this column was applied) is a
# duplicate or counts in the ordering MAX. A 'claimed' row that outlives a
# restart is taken over by the redelivery once it is older than this; a
# younger one is another request mid-flight and gets a 503 so Apple retries.
_CLAIMED = "claimed"
_APPLIED = "applied"
_CLAIM_STALE_SECONDS = 300


def _claim_is_stale(received_at: str | None) -> bool:
    try:
        then = datetime.fromisoformat(received_at)
    except (TypeError, ValueError):
        return True
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds() > _CLAIM_STALE_SECONDS


# Claims whose outcome committed (Apple got 200) but whose 'applied' write
# failed. Until the background retry lands they dedupe and guard the
# ordering as if applied; otherwise the row would stay 'claimed' forever
# after a 200 and a late older EXPIRED could take the plan (QA r6 on #1350).
_PENDING_MARK: set[str] = set()


async def _write_applied(db: aiosqlite.Connection, key: str) -> None:
    await db.execute(
        "UPDATE apple_notification_log SET state = ? WHERE notification_uuid = ?",
        (_APPLIED, key))
    await db.commit()


async def _mark_later(key: str) -> None:
    settings = get_settings()
    db_path = settings.database_url.replace("sqlite+aiosqlite:///", "")
    for delay in _RELEASE_RETRY_DELAYS:
        await asyncio.sleep(delay)
        if key not in _PENDING_MARK:
            return
        try:
            db = await aiosqlite.connect(db_path)
            try:
                await _write_applied(db, key)
            finally:
                await db.close()
        except Exception as e:
            logger.warning("retrying 'applied' mark of Apple notification claim %s: %s", key, e)
            continue
        _PENDING_MARK.discard(key)
        logger.info("marked Apple notification claim %s applied after a failed attempt", key)
        return
    logger.error(
        "could not mark Apple notification claim %s applied after %d retries; it "
        "guards the ordering in this process only until a restart", key,
        len(_RELEASE_RETRY_DELAYS))


async def _mark_applied(db: aiosqlite.Connection, key: str) -> None:
    """The outcome is committed: this claim is now a duplicate for any
    redelivery and counts in the ordering. If the write fails, the claim is
    treated as applied in this process and the write retried in the
    background, never left 'claimed' after a 200."""
    try:
        await _write_applied(db, key)
        _PENDING_MARK.discard(key)
        return
    except Exception:
        logger.exception("could not mark Apple notification claim %s applied; retrying in the background", key)
    try:
        await db.rollback()
    except Exception:
        pass
    _PENDING_MARK.add(key)
    asyncio.create_task(_mark_later(key))
_RELEASE_RETRY_DELAYS: tuple[float, ...] = (0.5, 2.0, 5.0, 15.0, 60.0)
_CLAIM_LOCKS: dict[str, asyncio.Lock] = {}


def _claim_lock(key: str) -> asyncio.Lock:
    """One lock per pending claim, shared by its background release and any
    redelivery, so the release never deletes a claim a redelivery applied."""
    lock = _CLAIM_LOCKS.get(key)
    if lock is None:
        lock = _CLAIM_LOCKS[key] = asyncio.Lock()
    return lock


async def _delete_claim(db: aiosqlite.Connection, key: str) -> None:
    await db.execute("DELETE FROM apple_notification_log WHERE notification_uuid = ?", (key,))
    await db.commit()


async def _release_later(key: str) -> None:
    """Retry a failed release on its own connection, with backoff. Runs as a
    detached task: the request's connection is gone by then."""
    settings = get_settings()
    db_path = settings.database_url.replace("sqlite+aiosqlite:///", "")
    for delay in _RELEASE_RETRY_DELAYS:
        await asyncio.sleep(delay)
        async with _claim_lock(key):
            if key not in _PENDING_RELEASE:
                _CLAIM_LOCKS.pop(key, None)
                return  # a redelivery took it over
            try:
                db = await aiosqlite.connect(db_path)
                try:
                    await _delete_claim(db, key)
                finally:
                    await db.close()
            except Exception as e:
                logger.warning("retrying release of Apple notification claim %s: %s", key, e)
                continue
            _PENDING_RELEASE.discard(key)
            _CLAIM_LOCKS.pop(key, None)
        logger.info("released Apple notification claim %s after a failed attempt", key)
        return
    logger.error(
        "could not release Apple notification claim %s after %d retries; a "
        "redelivery to this process is still processed, but after a restart it "
        "would be answered duplicate", key, len(_RELEASE_RETRY_DELAYS))


async def _release_claim(db: aiosqlite.Connection, request: Request) -> None:
    key = getattr(request.state, "assn_claim", None)
    # Roll back FIRST (QA r6 on #1350, c). A failed delivery can leave its
    # own writes pending on this connection, e.g. a renewal whose UPDATE ran
    # and whose COMMIT hit the lock. Releasing on the same connection would
    # commit that half-done renewal along with the DELETE, and Apple's
    # redelivery would then renew a second time (usage reset twice).
    try:
        await db.rollback()
    except Exception:
        logger.exception("rollback before releasing Apple notification claim %s failed", key)
    if not key:
        return
    try:
        await _delete_claim(db, key)
        _PENDING_RELEASE.discard(key)
        return
    except Exception:
        logger.exception("could not release Apple notification claim %s; retrying in the background", key)
    try:
        await db.rollback()
    except Exception:
        pass
    _PENDING_RELEASE.add(key)
    asyncio.create_task(_release_later(key))


@router.post("/apple-notifications")
async def apple_notifications(
    body: AppleNotificationRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
):
    """Receive and process Apple App Store Server Notifications V2, once each
    and in order (see `_claim_notification`). A failure or a 4xx releases the
    claim, so Apple's retry is processed."""
    request.state.assn_claim = None
    request.state.assn_claim_lock = None
    try:
        return await _handle_apple_notification(body, request, db)
    finally:
        lock = request.state.assn_claim_lock
        if lock is not None and lock.locked():
            lock.release()


async def _handle_apple_notification(body, request: Request, db: aiosqlite.Connection):
    try:
        result = await _process_apple_notification(body, request, db)
    except Exception:
        # Logged HERE, before the claim release and the 500, so a failed
        # delivery always leaves its cause in the log even if the release
        # (or the error middleware) fails too. CI saw a bare 500 without it.
        logger.exception(
            "Apple notification processing failed (claim %s); answering 500 so Apple redelivers",
            getattr(request.state, "assn_claim", None))
        await _release_claim(db, request)
        raise
    if isinstance(result, JSONResponse) and result.status_code >= 400:
        await _release_claim(db, request)
    elif request.state.assn_claim:
        await _mark_applied(db, request.state.assn_claim)
    return result


async def _process_apple_notification(
    body: AppleNotificationRequest,
    request: Request,
    db: aiosqlite.Connection,
):
    """Receive and process Apple App Store Server Notifications V2.

    Apple POSTs a signed JWS payload containing subscription lifecycle events.
    We verify the signature, decode the notification, and update the user's
    tier in the database.
    """
    settings = get_settings()

    # Verify and decode the JWS
    try:
        notification = decode_notification(body.signedPayload, settings.apple_bundle_id)
    except AppleJWSError as e:
        logger.warning("Apple notification JWS verification failed: %s", e)
        return JSONResponse(status_code=400, content={"error": f"JWS verification failed: {e}"})

    _already = await _claim_notification(db, request, notification)
    if _already is not None:
        return _already

    notification_type = notification.get("notificationType", "")
    subtype = notification.get("subtype", "")
    data = notification.get("data", {})

    # WHOSE app is this notification about? Nothing above answers that.
    # `decode_notification` takes a bundle_id, passes it to
    # `_verify_x5c_chain`, and that function never reads it, so all the
    # verification above establishes is "Apple signed this", not "Apple
    # signed this FOR US". This endpoint is unauthenticated by design
    # (Apple posts to it), so without this check anyone could relay a
    # genuine Apple-signed notification from another App Store app. The
    # reachable harm is a third-party developer setting appAccountToken
    # to one of our user ids in their own app and relaying an EXPIRED to
    # strip that user's entitlement.
    #
    # Verified against real payloads before adding: `data.bundleId` is
    # present on SUBSCRIBED, DID_CHANGE_RENEWAL_STATUS and EXPIRED in
    # Apple's Production notification history, and matches
    # apple_bundle_id, so this refuses nothing we legitimately receive.
    _ours = {b.strip() for b in (settings.apple_bundle_id or "").split(",") if b.strip()}
    _claimed = data.get("bundleId")
    # Client-gated apps (N-400) are recorded and never acted on: their
    # bundle stays OUT of apple_bundle_id, which also opens Sign in with
    # Apple, so they get their own door here and it leads only to a ledger.
    from app.services import app_purchases as _app_purchases
    _ledger = _app_purchases.ledger_bundles()
    if _claimed in _ledger and _claimed not in _ours:
        _txn = data.get("signedTransactionInfo")
        if not isinstance(_txn, dict):
            logger.error("Apple notification for %s: transaction not decoded (type=%s)",
                         _claimed, notification_type)
            return {"status": "received", "action": "skipped", "reason": "transaction_info_not_decoded"}
        action = await _app_purchases.record_notification(
            db, app_id=_ledger[_claimed], bundle_id=_claimed,
            notification_type=notification_type, transaction_info=_txn,
            environment=data.get("environment"))
        return {"status": "received", "action": "ledger_" + action}
    if _claimed not in _ours:
        logger.warning(
            "Apple notification for a bundle that is not ours: %r (type=%s)",
            _claimed, notification_type)
        # Loud on purpose. If this guard is ever wrong about where Apple
        # puts the field, the symptom is refused REAL notifications and
        # subscription state going stale with nothing in the product to
        # show for it, which is the same silent-degrade shape that let
        # a Free recall 500 for eleven days. Best-effort: alerting must
        # not be what breaks the endpoint.
        try:
            from app.services.alerting import report_incident
            await report_incident(
                db,
                category="assn_foreign_bundle",
                subject=str(_claimed),
                details={
                    "claimed_bundle_id": _claimed,
                    "our_bundle_ids": sorted(_ours),
                    "notification_type": notification_type,
                    "subtype": subtype,
                },
                from_addr=settings.alert_email_from,
            )
        except Exception as e:
            logger.warning("assn_foreign_bundle alert failed (non-fatal): %s", e)
        return JSONResponse(
            status_code=400,
            content={"error": f"notification is for bundleId {_claimed!r}"})

    transaction_info = data.get("signedTransactionInfo", {})
    # Renewal info rides on SUBSCRIBED, DID_CHANGE_RENEWAL_STATUS, EXPIRED and
    # more; it is where autoRenewStatus lives. Decoded by decode_notification.
    renewal_info = data.get("signedRenewalInfo", {})
    if not isinstance(renewal_info, dict):
        renewal_info = {}

    # Log the notification
    product_id = transaction_info.get("productId", "unknown") if isinstance(transaction_info, dict) else "undecoded"
    logger.info(
        "Apple notification: type=%s subtype=%s product=%s",
        notification_type, subtype or "none", product_id,
    )

    # If signedTransactionInfo wasn't decoded (verification failed), we can't proceed
    if not isinstance(transaction_info, dict):
        logger.error(
            "Cannot process notification: signedTransactionInfo not decoded (type=%s)",
            notification_type,
        )
        # Still return 200 so Apple doesn't retry
        return {"status": "received", "action": "skipped", "reason": "transaction_info_not_decoded"}

    # One-time unlocks (non-consumable, Scott 2026-10-13) never enter the
    # subscription path below: that path finds users by the ONE subscription
    # slot and downgrades on REFUND/REVOKE, so a refunded $9.99 unlock would
    # strip a Plus/Pro subscriber to free. Here a refund revokes the unlock
    # and nothing else, and a purchase (ONE_TIME_CHARGE) records it.
    from app.services import unlocks as _unlocks
    if _unlocks.is_unlock_product(product_id):
        _u_txn = transaction_info.get("transactionId")
        _u_otid = transaction_info.get("originalTransactionId")
        _u_env = transaction_info.get("environment") or data.get("environment")
        if notification_type in ("REFUND", "REVOKE"):
            touched = await _unlocks.revoke(
                db, transaction_id=_u_txn, original_transaction_id=_u_otid,
                reason=notification_type.lower())
            logger.info("Apple notification: unlock %s revoked (%s) users=%s",
                        product_id, notification_type, touched)
            return {"status": "received", "action": "unlock_revoked", "users": touched}
        if notification_type == "ONE_TIME_CHARGE":
            from app.services.subscriptions import money_fields_from_apple
            _u_money = money_fields_from_apple(transaction_info)
            _u_user = await _unlocks.find_user(
                db, transaction_id=_u_txn, original_transaction_id=_u_otid,
                app_account_token=transaction_info.get("appAccountToken"))
            if not _u_user:
                logger.warning("Apple notification: unlock %s with no user (txn=%s)", product_id, _u_txn)
                return {"status": "received", "action": "skipped", "reason": "user_not_found"}
            res = await _unlocks.record(
                db, user_id=_u_user, transaction_id=_u_txn, product_id=product_id,
                original_transaction_id=_u_otid, environment=_u_env,
                purchased_at=_ms_to_iso(transaction_info.get("purchaseDate")), source="assn",
                price_paid=_u_money.get("price_paid"), currency=_u_money.get("currency"))
            return {"status": "received", "action": "unlock_" + res["status"]}
        logger.info("Apple notification: unlock %s type=%s, no action", product_id, notification_type)
        return {"status": "received", "action": "none", "type": notification_type}

    # An app's own plan (Tech Rehearsal, 2026-11-30) is kept in
    # app_entitlements and handled here, before anything below can look for
    # the SS subscription slot. It never touches users.tier.
    from app.routers.config import load_apps as _load_apps_ent
    from app.services import app_entitlements as _app_ent
    _ent_app = _app_ent.app_for_product(_load_apps_ent(), product_id)
    if _ent_app:
        from app.services.subscriptions import money_fields_from_apple as _ent_money
        _ent_res = await _app_ent.apply_notification(
            db, app_id=_ent_app, notification_type=notification_type,
            transaction_info=transaction_info,
            expires_at=_ms_to_iso(transaction_info.get("expiresDate")),
            trial=_app_ent.is_trial(_ent_money(transaction_info)))
        # The money side (qa-ux, 2026-12-08): the plan's charge is written
        # to the per-app ledger, so revenue per app is truthful. Bookkeeping
        # never breaks the webhook.
        try:
            _charge = await _app_purchases.record_plan_notification(
                db, app_id=_ent_app, bundle_id=_claimed,
                notification_type=notification_type, transaction_info=transaction_info,
                environment=data.get("environment"))
        except Exception as e:
            logger.warning("app plan charge record failed (app=%s): %s", _ent_app, e)
            _charge = "failed"
        logger.info("Apple notification: %s plan %s type=%s -> %s charge=%s",
                    _ent_app, product_id, notification_type, _ent_res, _charge)
        return {"status": "received", **_ent_res}

    # Only ShoulderSurf's own subscription products may move users.tier
    # (TR, 2026-10-18). Tech Rehearsal's bundle is ours too, so its
    # notifications are accepted above, and TR shares one user row with SS and
    # sets appAccountToken to that user id. Without this, the first lapsed TR
    # trial (EXPIRED) or TR refund fell through to _downgrade_to_free and took
    # the same person's SS Plus or Pro to free: the upgrade branch below
    # checks the product, the downgrade and refund branches never did.
    from app.services import app_registry as _registry
    _tier_app = _registry.get_app(_registry.tier_app_id())
    _ss_bundle = _tier_app.bundle_id if _tier_app else None
    if (_claimed != _ss_bundle
            and product_id not in _build_product_to_tier(request.app.state.tier_config)):
        logger.info("Apple notification: %s for %s product %s never moves an SS tier",
                    notification_type, _claimed, product_id)
        return {"status": "received", "action": "skipped", "reason": "not_a_tier_product"}

    # Find the user by originalTransactionId (stored during /v1/verify-receipt),
    # then by appAccountToken. SS sets the token on every signed-in purchase
    # (`UUID(uuidString: userId)`, SubscriptionManager.purchase; this comment
    # said "future" until SS corrected it on 2026-09-24).
    original_transaction_id = transaction_info.get("originalTransactionId")
    app_account_token = transaction_info.get("appAccountToken")

    tier_config = request.app.state.tier_config

    user = None
    matched_by_token = False

    # Primary lookup: originalTransactionId stored in users table
    if original_transaction_id:
        cursor = await db.execute(
            "SELECT id, tier, is_trial, monthly_used_usd FROM users WHERE original_transaction_id = ?",
            (original_transaction_id,),
        )
        row = await cursor.fetchone()
        if row:
            user = {"id": row[0], "tier": row[1], "is_trial": row[2], "monthly_used_usd": row[3]}

    # Fallback: appAccountToken is the user id. Lowered, because our ids are
    # lowercase uuid4 strings (auth.py is the only INSERT; 171 of 171 in prod
    # on 2026-09-24) while Swift's uuidString is UPPERCASE, and which case
    # Apple echoes back has never been observed. Lowering the PARAMETER, not
    # the column, keeps the primary key index.
    if not user and isinstance(app_account_token, str) and app_account_token:
        cursor = await db.execute(
            "SELECT id, tier, is_trial, monthly_used_usd, original_transaction_id "
            "FROM users WHERE id = ?",
            (app_account_token.lower(),),
        )
        row = await cursor.fetchone()
        if row:
            user = {"id": row[0], "tier": row[1], "is_trial": row[2], "monthly_used_usd": row[3],
                    "original_transaction_id": row[4]}
            matched_by_token = True

    if not user:
        logger.warning(
            "Apple notification: no user found for originalTransactionId=%s appAccountToken=%s (type=%s)",
            original_transaction_id, app_account_token, notification_type,
        )
        # Alert the operator: a real Apple-side subscription event just got
        # dropped on the floor (2026-07-27: a friend-code redemption sat
        # invisible until a human noticed the tier hadn't flipped). Runs
        # after a grace window because Apple's notification routinely
        # arrives seconds before the client's verify-receipt; only a
        # transaction STILL unmatched after the grace is a real orphan.
        asyncio.create_task(_alert_if_still_unmatched(
            original_transaction_id,
            {
                "notification_type": notification_type,
                "subtype": subtype or None,
                "product_id": transaction_info.get("productId"),
                "offer_identifier": transaction_info.get("offerIdentifier"),
                "offer_type": transaction_info.get("offerType"),
                "original_transaction_id": original_transaction_id,
                "environment": (transaction_info.get("environment")
                                or data.get("environment")),
            },
        ))
        return {"status": "received", "action": "skipped", "reason": "user_not_found"}

    user_id = user["id"]
    old_tier = user["tier"]

    # Pull Apple's `expiresDate` so allocation_resets_at can anchor to
    # Apple's authoritative billing cycle (calendar-month with all the
    # end-of-month edge cases handled). Comes through as ms since epoch.
    apple_expires_ms = transaction_info.get("expiresDate")
    if apple_expires_ms is not None:
        try:
            apple_expires_ms = int(apple_expires_ms)
        except (TypeError, ValueError):
            apple_expires_ms = None

    # Common fields + a helper for the append-only subscription history log.
    # Bookkeeping must never break the webhook, so failures are swallowed.
    _txn_id = transaction_info.get("transactionId")
    _product_id = transaction_info.get("productId")
    _environment = transaction_info.get("environment") or data.get("environment")
    _expires_iso = _ms_to_iso(apple_expires_ms)
    # Offer attribution (2026-07-27): when the purchase redeemed an offer
    # (offer codes are offerType 3), Apple's transaction carries the OFFER's
    # reference name — never the individual code string, so the reference
    # name is the finest server-side grain. Capturing it here (not only on
    # verify-receipt) matters because codes can be redeemed directly in the
    # App Store app without Shoulder Surf ever launching.
    _offer_id = transaction_info.get("offerIdentifier")
    # What Apple ACTUALLY said about money and renewal (2026-09-10): price in
    # storefront currency (0 for a free trial or an offer code), the offer
    # type, and whether auto-renew is on. price_usd stays list-price
    # bookkeeping; these are the fields the dashboard recognises revenue on.
    _money = subs.money_fields_from_apple(transaction_info, renewal_info)
    if notification_type == "DID_CHANGE_RENEWAL_STATUS" and _money.get("auto_renew_status") is None:
        # The subtype is authoritative when the renewal payload is thin.
        _money["auto_renew_status"] = {"AUTO_RENEW_DISABLED": 0, "AUTO_RENEW_ENABLED": 1}.get(subtype)

    async def _record(event_type: str, *, from_tier: str | None, to_tier: str | None) -> None:
        try:
            await subs.record_subscription_event(
                db, user_id=user_id, event_type=event_type,
                from_tier=from_tier, to_tier=to_tier,
                notification_type=notification_type, subtype=subtype or None,
                product_id=_product_id,
                original_transaction_id=original_transaction_id,
                transaction_id=_txn_id, expires_at=_expires_iso,
                environment=_environment, source="assn",
                offer_id=_offer_id, **_money,
            )
        except Exception as e:
            logger.warning("subscription_event record failed (type=%s): %s", event_type, e)

    # Keep the per-subscription status row current on EVERY notification
    # that names a transaction, whatever branch below does with the tier.
    try:
        # REFUND is Apple status 5 (revoked), as REVOKE is (QA D6,
        # 2026-12-08): without it a refund left the row on 1 through the
        # COALESCE, and the dashboard counted a refunded subscriber as
        # paying and in MRR until someone pressed "refresh from Apple".
        # Types that say nothing about status stay None and keep the stored
        # value (DID_CHANGE_RENEWAL_STATUS, DID_CHANGE_RENEWAL_PREF).
        _status = {"SUBSCRIBED": 1, "DID_RENEW": 1, "DID_CHANGE_RENEWAL_STATUS": None,
                   "EXPIRED": 2, "GRACE_PERIOD_EXPIRED": 2, "REVOKE": 5, "REFUND": 5,
                   "DID_FAIL_TO_RENEW": 3}.get(notification_type)
        if original_transaction_id:
            await subs.upsert_subscription_status(
                db, original_transaction_id=original_transaction_id, source="assn",
                user_id=user_id, product_id=_product_id,
                tier=_build_product_to_tier(tier_config).get(_product_id or ""),
                environment=_environment, status=_status, expires_at=_expires_iso,
                transaction_id=_txn_id, commit=False, **_money,
            )
            # Committed here, not by whichever branch runs below: several
            # branches return without a commit, and the request's connection
            # closes WITHOUT committing, so the row was silently rolled back.
            # Apple's DID_CHANGE_RENEWAL_PREF UPGRADE for a Plus to Pro move
            # on 2026-12-03 arrived (Apple's history says SUCCESS) and left
            # the subscriber's plan reading Plus for four days.
            await db.commit()
    except Exception as e:
        logger.warning("subscription_status upsert failed (type=%s): %s", notification_type, e)

    # Handle notification by type
    if notification_type in _UPGRADE_TYPES:
        # SUBSCRIBED or DID_RENEW — set tier based on product_id
        product_to_tier = _build_product_to_tier(tier_config)
        new_tier_name = product_to_tier.get(transaction_info.get("productId", ""))

        if not new_tier_name:
            logger.warning(
                "Apple notification: unknown product %s for user %s",
                transaction_info.get("productId"), user_id,
            )
            return {"status": "received", "action": "skipped", "reason": "unknown_product"}

        # Matched by appAccountToken means the row holds some OTHER id (or
        # none), and Apple just signed this one as active. Adopt it, or the
        # reconcile sweep keeps asking Apple about the old subscription and
        # drops a paying user back to free (2026-10-21: Scott's account held
        # an August Production id that had lapsed, and a Sandbox RESUBSCRIBE
        # at 03:08Z was reconciled away at 03:57Z). No other row can hold
        # this id: the primary lookup above just found none.
        if matched_by_token and original_transaction_id:
            await db.execute(
                "UPDATE users SET original_transaction_id = ? WHERE id = ?",
                (original_transaction_id, user_id))

        if old_tier == new_tier_name and not user["is_trial"]:
            # DID_RENEW for same tier. Historically this path returned
            # without resetting — leaving monthly_used_usd accumulating
            # across renewals indefinitely. Fix: reset counters and roll
            # allocation_resets_at to Apple's new expiresDate.
            await _renew_same_tier(db, user_id, apple_expires_ms)
            await _record("renewed", from_tier=old_tier, to_tier=old_tier)
            logger.info(
                "Apple notification: renewal applied for user %s (tier=%s, expires_ms=%s)",
                user_id, old_tier, apple_expires_ms,
            )
            return {"status": "received", "action": "renewed", "tier": old_tier}

        new_tier = await _upgrade_to_tier(
            db, user_id, new_tier_name, tier_config, apple_expires_ms,
        )
        # A trial that converts to its first paid period arrives here as
        # a same-tier DID_RENEW (the is_trial guard above sends it down this
        # path so the trial flag clears). That is a renewal, not an upgrade:
        # labelling it "upgraded" logged a Plus to Plus upgrade for the
        # 12-02 trial conversion. Only a real tier change is an upgrade.
        if old_tier in ("free", None):
            _evt = "subscribed"
        elif old_tier == new_tier:
            _evt = "renewed"
        else:
            _evt = "upgraded"
        await _record(_evt, from_tier=old_tier, to_tier=new_tier)
        logger.info(
            "Apple notification: upgraded user %s from %s to %s (type=%s)",
            user_id, old_tier, new_tier, notification_type,
        )
        asyncio.create_task(cq.notify_tier_change(
            user_id=user_id, old_tier=old_tier, new_tier=new_tier, event_type="upgrade",
            offer_id=_offer_id, environment=_environment,
        ))
        return {"status": "received", "action": "upgraded", "old_tier": old_tier, "new_tier": new_tier}

    elif notification_type in _DOWNGRADE_TYPES:
        # EXPIRED, REVOKE, GRACE_PERIOD_EXPIRED — downgrade to free
        if old_tier == "free":
            return {"status": "received", "action": "none", "tier": "free"}
        if _is_other_subscription(matched_by_token, user, original_transaction_id):
            return _kept_current_plan(user_id, old_tier, notification_type,
                                      original_transaction_id)

        new_tier = await _downgrade_to_free(db, user_id, tier_config)
        await _record(
            "revoked" if notification_type == "REVOKE" else "expired",
            from_tier=old_tier, to_tier=new_tier,
        )
        logger.info(
            "Apple notification: downgraded user %s from %s to free (type=%s subtype=%s)",
            user_id, old_tier, notification_type, subtype,
        )
        asyncio.create_task(cq.notify_tier_change(
            user_id=user_id, old_tier=old_tier, new_tier=new_tier, event_type="expire",
        ))
        return {"status": "received", "action": "downgraded", "old_tier": old_tier, "new_tier": new_tier}

    elif notification_type in _REFUND_TYPES:
        # REFUND — downgrade to free immediately
        if old_tier == "free":
            return {"status": "received", "action": "none", "tier": "free"}
        if _is_other_subscription(matched_by_token, user, original_transaction_id):
            return _kept_current_plan(user_id, old_tier, notification_type,
                                      original_transaction_id)

        new_tier = await _downgrade_to_free(db, user_id, tier_config)
        await _record("refunded", from_tier=old_tier, to_tier=new_tier)
        logger.info(
            "Apple notification: refund for user %s, downgraded from %s to free",
            user_id, old_tier,
        )
        asyncio.create_task(cq.notify_tier_change(
            user_id=user_id, old_tier=old_tier, new_tier=new_tier, event_type="refund",
        ))
        return {"status": "received", "action": "refunded", "old_tier": old_tier, "new_tier": new_tier}

    elif notification_type in _BILLING_RETRY_TYPES:
        # DID_FAIL_TO_RENEW — billing issue, log but don't downgrade yet
        # Apple retries billing for up to 60 days. The user keeps access
        # during the grace period. We'll downgrade on GRACE_PERIOD_EXPIRED
        # or EXPIRED if billing never succeeds.
        await _record("billing_failed", from_tier=old_tier, to_tier=old_tier)
        logger.warning(
            "Apple notification: billing failed for user %s (tier=%s, subtype=%s). "
            "Keeping tier active during retry period.",
            user_id, old_tier, subtype,
        )
        return {"status": "received", "action": "billing_retry", "tier": old_tier}

    elif notification_type == "DID_CHANGE_RENEWAL_STATUS":
        # The user turned auto-renew off (cancelled, keeps access until the
        # period ends) or back on. No tier change. Until 2026-09-10 this fell
        # into the unhandled branch below and left no trace, so a cancelled
        # trial was indistinguishable from one still running; Apple had
        # sent five of these to Production and GP had recorded none.
        await _record("renewal_status_changed", from_tier=old_tier, to_tier=old_tier)
        await db.commit()
        logger.info(
            "Apple notification: renewal status for user %s auto_renew=%s (subtype=%s)",
            user_id, _money.get("auto_renew_status"), subtype,
        )
        return {"status": "received", "action": "renewal_status",
                "auto_renew_status": _money.get("auto_renew_status")}
    elif notification_type == "DID_CHANGE_RENEWAL_PREF":
        # The subscriber changed plan inside the group. Apple applies an
        # UPGRADE immediately (and bills the new plan now), so the account
        # moves now; a DOWNGRADE or crossgrade takes effect at the next
        # renewal, whose DID_RENEW sets the tier then. Both are recorded.
        # Until 2026-12-07 this fell into the unhandled branch: no event,
        # and the status row update was rolled back.
        new_tier_name = _build_product_to_tier(tier_config).get(_product_id or "")
        if subtype == "UPGRADE" and new_tier_name and new_tier_name != old_tier:
            new_tier = await _upgrade_to_tier(
                db, user_id, new_tier_name, tier_config, apple_expires_ms,
            )
            asyncio.create_task(cq.notify_tier_change(
                user_id=user_id, old_tier=old_tier, new_tier=new_tier, event_type="upgrade",
                offer_id=_offer_id, environment=_environment,
            ))
        await _record("renewal_pref_changed", from_tier=old_tier, to_tier=new_tier_name or old_tier)
        logger.info(
            "Apple notification: renewal preference for user %s subtype=%s product=%s",
            user_id, subtype, _product_id,
        )
        return {"status": "received", "action": "renewal_pref", "subtype": subtype or None,
                "tier": new_tier_name if subtype == "UPGRADE" and new_tier_name else old_tier}
    elif notification_type == "TEST":
        logger.info("Apple notification: test notification received")
        return {"status": "received", "action": "test"}

    else:
        # Other types (DID_CHANGE_RENEWAL_PREF, PRICE_INCREASE, etc.)
        # Log but take no action
        logger.info(
            "Apple notification: unhandled type=%s subtype=%s for user %s",
            notification_type, subtype, user_id,
        )
        return {"status": "received", "action": "none", "type": notification_type}
