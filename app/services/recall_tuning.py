"""The recall timeout, as a dial you can turn without a deploy.

Scott, 2026-08-27: raised 500 -> 1500 after the degrade data showed the
budget was the binding constraint, not headroom (every degrade in the 3
days since #790 was a TIMEOUT on a FULL-scope recall; 44% of full-scope
recalls degraded on 08-27 against 0% of People-scoped ones, and CQ
measured the matching request at 740ms server-side). He also ruled that
it should be a served dial rather than an env var, so the next move is a
dashboard edit while CQ's traversal work lands, not an SSH session.

Resolution order, and why: the served dial when it is a sane integer,
else `cq_recall_timeout_ms` from settings (env `CZ_CQ_RECALL_TIMEOUT_MS`
in prod, else the code default). The dial wins because it is the thing
an operator can move in seconds; settings remain the floor so a missing
or malformed config can never leave the timeout undefined.

BOUNDS ARE NOT DECORATION. This number is a hold on every chat turn: a
fat-fingered 150000 would make every slow recall hang the user for two
and a half minutes, and a 0 would degrade every recall instantly and
silently (the exact failure #790 exists to surface). Out-of-range values
are refused and logged, and the settings value is used instead.
"""
from __future__ import annotations

import logging

logger = logging.getLogger("ghostpour.recall_tuning")

SLUG = "cq-recall"
FIELD = "timeout_ms"
MIN_MS, MAX_MS = 50, 10_000


def recall_timeout_ms(remote_configs: dict, settings) -> int:
    """The recall budget in force for this request, in milliseconds."""
    fallback = int(getattr(settings, "cq_recall_timeout_ms", 500) or 500)
    raw = ((remote_configs or {}).get(SLUG) or {}).get(FIELD)
    if raw is None:
        return fallback
    if isinstance(raw, bool) or not isinstance(raw, int):
        logger.warning("recall_timeout_dial_ignored reason=not_an_int value=%r", raw)
        return fallback
    if not (MIN_MS <= raw <= MAX_MS):
        logger.warning("recall_timeout_dial_ignored reason=out_of_bounds value=%d bounds=%d-%d",
                       raw, MIN_MS, MAX_MS)
        return fallback
    return raw


# --- observations -------------------------------------------------------------
#
# One row per recall attempt. The 08-27 question ("is 500ms the binding
# constraint?") could only be answered for a single day, because the
# denominator lived in a container log that resets on every deploy while
# the numerator lived in alert_incidents. This puts both in one durable
# place, per scope, with the budget each attempt ran under.

RETENTION_DAYS = 30


async def record_observation(db, *, app_id, user_id, tier, cq_result: dict) -> None:
    """Write one recall attempt. Never raises: a turn must not fail
    because its telemetry did."""
    import uuid
    from datetime import datetime, timezone
    if not isinstance(cq_result, dict) or "recall_scope" not in cq_result:
        return
    degraded = cq_result.get("degraded")
    await db.execute(
        """INSERT INTO recall_observations
           (id, created_at, app_id, user_id, tier, scope, outcome,
            duration_ms, timeout_ms, matched, patch_count)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(uuid.uuid4()), datetime.now(timezone.utc).isoformat(), app_id, user_id, tier,
         cq_result.get("recall_scope") or "full", degraded or "ok",
         cq_result.get("duration_ms"), cq_result.get("timeout_ms"),
         len(cq_result.get("matched_entities") or []), cq_result.get("patch_count")),
    )
    await db.commit()


async def purge_observations(db, retention_days: int = RETENTION_DAYS) -> int:
    """Drop rows past retention. Same 30-day posture as the rest."""
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    cur = await db.execute("DELETE FROM recall_observations WHERE created_at < ?", (cutoff,))
    await db.commit()
    if cur.rowcount:
        logger.info("recall_observations_purge rows=%d", cur.rowcount)
    return cur.rowcount or 0


# --- when a degraded recall is worth an email ----------------------------------
#
# 2026-12-08: the alert emailed on EVERY degraded recall. Over the 30 days
# before, that was 6 timeouts in 697 recalls (0.9%), every one a single
# full-scope recall for one account that healed on the next call minutes
# later, and never two in a row. Six emails, nothing anyone could act on.
# What the alert exists for is the 08-24 shape: a scope that fails over and
# over (eleven days of Free-lane 500s). So the email follows the pattern,
# not the single event. The incident row is still written every time, so
# the dashboard and the rate keep every one.
#
# Counted from recall_observations and not from the incident's own
# trigger_count on purpose: an open incident auto-resolves after 30 quiet
# minutes, and the people lane often runs slower than that, so a real
# outage there would reset to 1 forever and never email.

NOTIFY_STREAK = 3            # this many recalls in a row degraded in the scope
NOTIFY_PER_DAY = 5           # or this many degraded in the scope within 24 hours
NOTIFY_COOLDOWN_HOURS = 6    # and never more than one email per scope in this long


async def degraded_notify_reason(db, *, scope: str) -> str | None:
    """Why the degraded recall just recorded for `scope` deserves an email,
    or None when it does not. Call it AFTER record_observation."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)

    cur = await db.execute(
        "SELECT outcome FROM recall_observations WHERE scope = ? "
        "ORDER BY created_at DESC LIMIT ?", (scope, NOTIFY_STREAK))
    last = [r[0] for r in await cur.fetchall()]
    in_a_row = len(last) == NOTIFY_STREAK and all(o != "ok" for o in last)

    cur = await db.execute(
        "SELECT COUNT(*) FROM recall_observations WHERE scope = ? "
        "AND outcome != 'ok' AND created_at > ?",
        (scope, (now - timedelta(hours=24)).isoformat()))
    per_day = (await cur.fetchone())[0]

    if in_a_row:
        reason = f"{NOTIFY_STREAK} recalls in a row degraded"
    elif per_day >= NOTIFY_PER_DAY:
        reason = f"{per_day} recalls degraded in 24 hours"
    else:
        return None

    cur = await db.execute(
        "SELECT 1 FROM alert_incidents WHERE fingerprint = ? AND email_sent_at > ? LIMIT 1",
        (f"cq_recall_degraded:scope={scope}",
         (now - timedelta(hours=NOTIFY_COOLDOWN_HOURS)).isoformat()))
    if await cur.fetchone():
        return None
    return reason
