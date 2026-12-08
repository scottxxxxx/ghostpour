"""Per-user offer-code dispense — the pool + reserve-once issuance behind a
`storekit_offer` promo CTA.

GP holds a pool of one-time-use App Store offer codes (minted via the Connect
API, see offer_codes.py) and hands out ONE code per user at promo-resolve time,
injected into the CTA's `action.value`. Design (agreed with SS):

- **Reserve-once, idempotent per user.** Promo resolve fires on every cold
  launch, so we never burn a fresh code per resolve — the first dispense reserves
  an unused code and binds it to the user, and every later resolve hands back
  that same reserved code. Only a SIGNED-IN user gets a code (QA H3,
  2026-12-08): the device_id fallback let an unauthenticated caller reserve one
  code per invented device id and drain the pool. A signed-out or anonymous
  caller gets the card with the offer CTA dropped, the same path as exhaustion.
- **Expiry.** A code past its batch's `expires_at` is never handed out.
- **Per-campaign pools.** A code belongs to an `(offer_id, environment)` pool.
  The `storekit_offer` CTA names both, so a sandbox test campaign draws sandbox
  codes and the live production campaign draws production codes — no client
  change, no cross-environment mixing.
- **Exhaustion → suppress.** `dispense` returns None; the caller (promo resolve)
  drops the CTA rather than shipping an empty `action.value` (the client also
  guards an empty value as a backstop).

v1 scope: a dispensed (reserved) code is terminal for the pool — we do NOT
reclaim un-redeemed reservations. That is safe (a one-time code that WAS redeemed
can never be re-handed-out) but means the pool depletes by distinct users who see
the offer, not by redemptions. Reclaiming abandoned reservations needs a per-user
redemption signal off ASSN and is the v2 before a high-volume production campaign.
"""

from datetime import datetime, timezone

import aiosqlite

_RESERVE_RETRIES = 5


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def dispense(
    db: aiosqlite.Connection,
    *,
    offer_id: str,
    environment: str,
    user_id: str | None = None,
    device_id: str | None = None,
) -> str | None:
    """Return the code reserved for this signed-in user, reserving a fresh one
    on first call. None with no user (never by device id alone, QA H3), when
    the pool is exhausted, or when every remaining code has expired.

    Idempotent: the same `(offer_id, environment, user)` always yields the
    same code while it is unexpired. `device_id` is accepted and ignored, so
    old callers keep their signature.
    """
    if not user_id:
        return None
    who_col, who_val = "reserved_by_user", user_id
    now = _now_iso()

    # Already reserved for this actor? Hand back the same code (idempotent).
    existing = await (await db.execute(
        f"SELECT code FROM offer_code_pool "
        f"WHERE offer_id = ? AND environment = ? AND {who_col} = ? AND status = 'reserved' "
        f"AND (expires_at IS NULL OR expires_at > ?) "
        f"ORDER BY reserved_at LIMIT 1",
        (offer_id, environment, who_val, now),
    )).fetchone()
    if existing:
        return existing[0]

    # Reserve an available code. SELECT-then-guarded-UPDATE so two concurrent
    # resolves can't hand the same code to two actors — the WHERE status='available'
    # guard makes the winner unique; the loser retries onto the next code.
    for _ in range(_RESERVE_RETRIES):
        cand = await (await db.execute(
            "SELECT code FROM offer_code_pool "
            "WHERE offer_id = ? AND environment = ? AND status = 'available' "
            "AND (expires_at IS NULL OR expires_at > ?) "
            "ORDER BY created_at, code LIMIT 1",
            (offer_id, environment, now),
        )).fetchone()
        if not cand:
            return None  # pool exhausted
        code = cand[0]
        cur = await db.execute(
            f"UPDATE offer_code_pool "
            f"SET status = 'reserved', {who_col} = ?, reserved_at = ? "
            f"WHERE code = ? AND status = 'available'",
            (who_val, _now_iso(), code),
        )
        if cur.rowcount == 1:
            await db.commit()
            return code
        # Lost the race for this specific code; try the next available one.
    await db.commit()
    return None


async def load_pool(
    db: aiosqlite.Connection,
    *,
    offer_id: str,
    environment: str,
    codes: list[str],
    batch_id: str | None = None,
    product_id: str | None = None,
    expires_at: str | None = None,
) -> dict:
    """Insert code strings as 'available'. Idempotent (`INSERT OR IGNORE` on the
    code PK) so re-loading a batch never duplicates a code or resets one that's
    already reserved. `expires_at` is the batch's expiry as Apple gave it
    (ISO-8601); a re-load fills it on rows that had none. Returns
    `{loaded, skipped}`."""
    now = _now_iso()
    seen = 0
    loaded = 0
    for raw in codes:
        code = (raw or "").strip()
        if not code:
            continue
        seen += 1
        cur = await db.execute(
            "INSERT OR IGNORE INTO offer_code_pool "
            "(code, offer_id, product_id, environment, batch_id, status, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, 'available', ?, ?)",
            (code, offer_id, product_id, environment, batch_id, now, expires_at),
        )
        loaded += cur.rowcount
        if not cur.rowcount and expires_at:
            await db.execute(
                "UPDATE offer_code_pool SET expires_at = ? WHERE code = ? AND expires_at IS NULL",
                (expires_at, code))
    await db.commit()
    return {"loaded": loaded, "skipped": seen - loaded}


async def pool_status(
    db: aiosqlite.Connection, *, offer_id: str, environment: str
) -> dict:
    """Available / reserved counts for an `(offer_id, environment)` pool."""
    rows = await (await db.execute(
        "SELECT status, COUNT(*) FROM offer_code_pool "
        "WHERE offer_id = ? AND environment = ? GROUP BY status",
        (offer_id, environment),
    )).fetchall()
    counts = {status: n for status, n in rows}
    return {
        "offer_id": offer_id,
        "environment": environment,
        "available": counts.get("available", 0),
        "reserved": counts.get("reserved", 0),
        "total": sum(counts.values()),
    }
