"""Critical-failure alerting.

Operator-facing email alerts for system-level outages that have nothing
to do with a single user's query — managed-provider key revoked,
managed-provider monthly limit exhausted, CQ unreachable, etc. Targets
the "silent failure for 2 weeks" footgun that prompted the feature.

## Contract

Callers report an incident with three fields:

  - category: a stable token from `KNOWN_CATEGORIES`. Defines the
    semantic class (CQ unreachable vs provider auth vs budget).
  - subject: a short identifier of WHAT is broken inside that category.
    For provider failures, the provider id ("openai", "anthropic").
    For CQ, fixed string "cq". Becomes part of the dedup fingerprint.
  - details: an arbitrary dict captured for the incident record.
    Stringified to JSON; surfaces in the dashboard. **Must not contain
    secrets** — callers redact at call site.

The service:

  1. Computes `fingerprint = category + ":" + subject`.
  2. Looks for an OPEN incident (resolved_at IS NULL) with this
     fingerprint. If found, increments trigger_count + last_seen_at;
     does NOT re-email. This is the "once per incident" suppression.
  3. If no open incident, creates a row, looks up the recipient list,
     emails everyone subscribed to this category, records who got the
     email.

Auto-resolution: there is no explicit "I'm better now" hook. Instead,
on each `report_incident` call we sweep any open row whose
last_seen_at is older than `INCIDENT_AUTO_RESOLVE_MINUTES` and mark it
resolved. Next failure with the same fingerprint opens a fresh row
(and re-fires the alert). This is the "auto-clear after quiet
window" behavior promised in the PR design.

## Categories

  - cq_unreachable: CQ connection timeouts / connection-refused / 5xx
    from the CQ host. Wired in `app/routers/cq_proxy.py`.
  - provider_auth_failed: 401/403 from one of our MANAGED keys (NOT
    BYOK). Means our key rotated/revoked/billing lapsed.
  - provider_budget_exhausted: provider responded with a billing/quota
    error (HTTP 402, or 429 with `insufficient_quota` shape) on a
    managed-key call.

BYOK failures NEVER trigger an incident — those are end-user issues,
not system-level. Caller must distinguish at the wire site.

## Pure-function vs DB

`report_incident` writes to the DB and may dispatch HTTP (Resend). It
should be called from request-path code with the existing connection.
The auto-resolve sweep is bounded — a few rows max per call.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import aiosqlite

from app.services.email_send import send_email

logger = logging.getLogger(__name__)


# Auto-resolve any open incident whose last_seen_at is older than this.
# Chosen so a real outage that re-fires (last_seen rolls forward) stays
# open until ~30 min of quiet, then closes. Re-fire after auto-close
# re-emails — that's the "alert me again if it comes back" behavior.
INCIDENT_AUTO_RESOLVE_MINUTES = 30


# Single source of truth for the categories the dashboard renders, the
# recipient picker filters against, and the wire-site callers reference.
# Add a category here, wire it at the failure site, and the UI picks it
# up automatically.
KNOWN_CATEGORIES: dict[str, dict] = {
    "cq_unreachable": {
        "label": "Context Quilt unreachable",
        "description": (
            "GP's connection to the Context Quilt API is timing out or "
            "refused. Affects recall + capture for all users."
        ),
    },
    "cq_recall_degraded": {
        "label": "Context Quilt recall degraded",
        "description": (
            "A recall to Context Quilt failed (5xx, timeout, or bad "
            "response) and the turn answered WITHOUT its memory block. "
            "One incident per recall scope; resolves on the next healthy "
            "recall in that scope. Every degraded recall is recorded here, "
            "but the email goes out only when it is sustained: 3 recalls "
            "in a row degraded in a scope, or 5 within 24 hours, and at "
            "most one email per scope every 6 hours. Found 2026-08-24: "
            "every Free people-scoped recall had 500'd silently for "
            "eleven days."
        ),
    },
    "provider_auth_failed": {
        "label": "Managed LLM key rejected",
        "description": (
            "A 401/403 from one of our managed provider keys. Likely "
            "the key was rotated/revoked, or billing on that provider "
            "account lapsed. Does NOT include BYOK auth failures."
        ),
    },
    "provider_budget_exhausted": {
        "label": "Managed LLM budget exhausted",
        "description": (
            "A managed provider returned a quota/billing exceeded "
            "error (HTTP 402 or 429 with insufficient_quota / "
            "credit_balance_too_low). Time to top up that provider."
        ),
    },
    "automation_hourly_cap": {
        "label": "Test account paused: over 100 calls in an hour",
        "description": (
            "An automation (test) account passed 100 model calls in a rolling "
            "hour and was switched off (is_active = 0). It stays off until "
            "Scott clears it; the incident details carry the SQL to do so. "
            "Scott, 2026-09-29, after the spend-cap outage."
        ),
    },
    "anonymous_daily_cap": {
        "label": "Anonymous accounts hit the app's daily spend ceiling",
        "description": (
            "Every anonymous account in this app together reached the daily "
            "ceiling (daily_all_installs_usd in the app's budget doc), so "
            "anonymous calls are refused until the next UTC day. One incident "
            "per app per day. Raise the dial if the traffic is real."
        ),
    },
    "anthropic_fallback_to_or": {
        "label": "Anthropic call fell back to OpenRouter",
        "description": (
            "An Anthropic-direct call failed (auth, rate limit, 5xx, "
            "timeout, or network) and the wrapper transparently retried "
            "through OpenRouter. The user-facing call succeeded but the "
            "Anthropic-side issue needs investigation before our managed "
            "key path silently rots."
        ),
    },
    "config_decode_loop": {
        "tone": "attention",
        "label": "A client is stuck on its bundled config",
        "description": (
            "An app build has taken the full config payload over and "
            "over without ever advancing its version. That is the "
            "signature of a decode failure: iOS deletes the poisoned "
            "cache, falls back to the config compiled into the app, "
            "and repeats the whole cycle on the next launch. It does "
            "not self-heal and nothing about it reaches telemetry, so "
            "this alert is the only warning. Compare what changed in "
            "that config against what the reported build requires: "
            "removing or renaming a required field, changing a type, "
            "or restructuring a container are what break it. Adding "
            "fields does not."
        ),
    },
    "subscription_purchase": {
        "tone": "good_news",
        "label": "New paid subscription",
        "description": (
            "Someone paid: a new subscription, a trial start, or a "
            "trial converting to paid. One email per event (the "
            "incident subject embeds the timestamp, so these never "
            "dedup). Purely good news; unsubscribe this category if "
            "the volume ever makes it noise."
        ),
    },
    "user_cost_whale": {
        "tone": "attention",
        "label": "User cost crossed the whale threshold",
        "description": (
            "A single user's month-to-date provider cost crossed the "
            "configured threshold (usage_log ledger, tier-flip proof). "
            "Not a failure and not user-visible: review the user's "
            "usage mix and decide whether the attachment-allowance "
            "discussion in docs/decisions/cost-and-limits.md should "
            "move."
        ),
    },
    "assn_foreign_bundle": {
        "tone": "attention",
        "label": "Apple notification refused: not our app",
        "description": (
            "A notification arrived at /v1/apple-notifications whose "
            "data.bundleId is not one of ours, and it was refused. Two "
            "readings, both needing a human. Either someone is relaying a "
            "genuine Apple-signed notification from another App Store app "
            "at us (the endpoint is unauthenticated by design, so the "
            "bundleId check is the only thing standing there), or the "
            "guard added 2026-08-28 is wrong about where Apple puts the "
            "field and we are now REFUSING REAL NOTIFICATIONS, which "
            "makes subscription state go stale silently. Baseline when "
            "it shipped: 47 real notifications across 6 types in both "
            "environments, all carrying a bundleId of ours, none refused."
        ),
    },
    "receipt_unverified": {
        "tone": "attention",
        "label": "A purchase we could not verify with Apple",
        "description": (
            "A verify-receipt call arrived whose transaction identity we "
            "could not stand behind: either no Apple-signed transaction, "
            "a signature we refused (wrong bundle id, or a chain that is "
            "not Apple's root, which is what an Xcode StoreKit "
            "configuration file produces), or an id that cannot be an "
            "Apple id at all. Found 2026-08-28: a local Xcode run granted "
            "Pro and booked $14.99 of MRR for a purchase Apple has no "
            "record of, and stored original_transaction_id='0' over a "
            "good id. The tier grant still applied while the enforcement "
            "dial is off, so treat this as 'that subscription may not be "
            "real', not as a failed request. When the refused chain was a "
            "single certificate, details.cert_sha256 is its fingerprint: "
            "if that is one of the team's own Xcode StoreKit Test "
            "certificates, list it under verify-receipt."
            "trusted_storekit_test_certs and those runs verify as "
            "environment Xcode with no alert."
        ),
    },
    "assn_unmatched": {
        "tone": "attention",
        "label": "Apple notification with no matching user",
        "description": (
            "An App Store Server Notification arrived for a transaction "
            "GP has never seen (no stored originalTransactionId, no "
            "appAccountToken). Usually a purchase or offer-code "
            "redemption that happened before the client's first "
            "verify-receipt: the subscription is real on Apple's side "
            "but no tier flip applied. Self-heals when that user's app "
            "next calls verify-receipt; until then they're paying (or "
            "gifted) without entitlements. Deduped per transaction id "
            "while open."
        ),
    },
    "uncapped_and_reachable": {
        "label": "An app has NO spend ceiling and real users can reach it",
        "description": (
            "A flat-budget app resolved to no cap while its bundle id is in "
            "CZ_APPLE_BUNDLE_ID, so every SIGNUP has an unlimited allowance "
            "and an own_account_meter app has nothing behind it. Produced by "
            "two safe-looking changes made in the wrong ORDER, never by one "
            "bad one. Subject is the app id."
        ),
    },
    "attribution_sweep_stalled": {
        "label": "Apple Ads token exchange has stopped",
        "description": (
            "Attribution tokens are arriving but the exchange sweep is not "
            "clearing them, so `pending` rows are ageing. Apple's tokens are "
            "exchangeable for 24 HOURS ONLY and are unrecoverable after that, "
            "so this is a countdown rather than a backlog. Subject is the app "
            "id. Detected on the INGEST path on purpose: a dead sweep cannot "
            "report itself, and a token arriving is exactly the moment a dead "
            "sweep starts costing something. ⚠ Fires only when a row has been "
            "waiting AND the sweep has not ATTEMPTED it recently "
            "(`last_attempt_at`, stamped on every answer from Apple). A single "
            "token Apple has no record for 404s forever by design; a live sweep "
            "retries it every 60s and leaves a fresh stamp, so it never speaks "
            "for the sweep. Two earlier signals both fired on a healthy system: "
            "age of the oldest pending row alone (1 stuck row against 232 "
            "exchanged), then age of the last successful exchange (14 hours "
            "with no token arriving reads identically to a dead sweep). Both "
            "inferred the sweep's health from things other than its own work."
        ),
    },
    "attribution_tokens_expired": {
        "label": "Apple Ads attribution tokens expired unexchanged",
        "description": (
            "Rows passed the 24-hour window without being exchanged, so the "
            "campaign and keyword behind those installs are lost for good. "
            "This is the DAMAGE alert; attribution_sweep_stalled is the "
            "warning that precedes it. A non-zero count here means paid "
            "installs whose source can never be known."
        ),
    },
    "cert_pin_auto_republish": {
        "tone": "attention",
        "label": "Cert pin auto-republish needs attention",
        "description": (
            "The daily auto-republish task either failed outright or "
            "detected that the live TLS chain pins differ from the "
            "previously published manifest (LE rotated, or worse a MITM). "
            "Check /admin and the cert pin runbook before iOS picks up "
            "the new manifest."
        ),
    },
}


@dataclass
class IncidentReport:
    """Result of `report_incident`. Mostly for tests + dashboard
    feedback; production callers can ignore it."""
    incident_id: str
    is_new: bool
    emailed_to: list[str]
    suppressed_reason: str | None = None


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fingerprint(category: str, subject: str) -> str:
    return f"{category}:{subject}"


async def resolve_incident(
    db: aiosqlite.Connection, category: str, subject: str,
) -> bool:
    """Explicitly close any OPEN incident for (category, subject).

    Built for assn_unmatched (2026-07-28): SS's deferred receipt-replay
    queue can deliver a verify-receipt hours or days after the orphan
    alert legitimately fired, and that late claim is the alert HEALING,
    not a second failure. The claim site calls this so the incident
    closes the moment the transaction is mapped, instead of lingering
    open (or worse, reading as a fresh problem). Returns True when an
    open incident was resolved. Commits only its own change.
    """
    cursor = await db.execute(
        "UPDATE alert_incidents SET resolved_at = ? "
        "WHERE fingerprint = ? AND resolved_at IS NULL",
        (_utcnow_iso(), _fingerprint(category, subject)),
    )
    await db.commit()
    return cursor.rowcount > 0


async def _sweep_stale_incidents(db: aiosqlite.Connection) -> int:
    """Mark any open incident as resolved when its last_seen is older
    than INCIDENT_AUTO_RESOLVE_MINUTES. Returns count resolved.

    Called at the top of report_incident so a re-fire after a quiet
    window starts a fresh row (and re-emails). Cheap because the
    `idx_alert_incidents_open` partial index covers WHERE resolved_at
    IS NULL."""
    cutoff = (
        datetime.now(timezone.utc) - timedelta(minutes=INCIDENT_AUTO_RESOLVE_MINUTES)
    ).isoformat()
    cursor = await db.execute(
        "UPDATE alert_incidents SET resolved_at = ? "
        "WHERE resolved_at IS NULL AND last_seen_at < ?",
        (_utcnow_iso(), cutoff),
    )
    return cursor.rowcount or 0


async def _active_recipients_for(
    db: aiosqlite.Connection, category: str,
) -> list[tuple[str, str | None]]:
    """Return (email, display_name) tuples for active recipients
    subscribed to `category`. Recipients with no category filter
    (NULL or "[]") receive everything."""
    cursor = await db.execute(
        "SELECT email, display_name, categories FROM alert_recipients "
        "WHERE active = 1 ORDER BY email"
    )
    rows = await cursor.fetchall()
    out: list[tuple[str, str | None]] = []
    for row in rows:
        raw = row[2] if not isinstance(row, dict) else row["categories"]
        if raw is None or raw == "":
            out.append((row[0], row[1]))
            continue
        try:
            cats = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            cats = None
        if not cats:
            # Empty list = all categories (same as null).
            out.append((row[0], row[1]))
        elif category in cats:
            out.append((row[0], row[1]))
    return out


# Per-tone banner treatment. The service was born failure-only and every
# category inherited the "Critical failure detected" banner — which made a
# purchase email read like an outage (Scott, 2026-07-27). Categories opt
# into a tone via KNOWN_CATEGORIES["tone"]; unknown/absent = failure.
_TONES: dict[str, dict] = {
    "failure": {
        "banner": "Critical failure detected",
        "bg": "#fff4e5", "border": "#f59e0b", "fg": "#92400e",
        "footer_kind": "critical-failure",
    },
    "attention": {
        "banner": "Needs attention",
        "bg": "#fff4e5", "border": "#f59e0b", "fg": "#92400e",
        "footer_kind": "operational",
    },
    "good_news": {
        "banner": "Good news",
        "bg": "#ecfdf5", "border": "#10b981", "fg": "#065f46",
        "footer_kind": "good-news",
    },
}


def _render_email_html(
    category: str, subject: str, details: dict,
    incident_id: str, first_seen_at: str,
) -> tuple[str, str]:
    """Return (subject_line, html_body) for the outgoing alert email."""
    cat_label = KNOWN_CATEGORIES.get(category, {}).get("label", category)
    cat_desc = KNOWN_CATEGORIES.get(category, {}).get("description", "")
    tone = _TONES.get(
        KNOWN_CATEGORIES.get(category, {}).get("tone", "failure"),
        _TONES["failure"])
    subject_line = f"[GhostPour] {cat_label}: {subject}"

    detail_lines = ""
    for k, v in (details or {}).items():
        val = str(v)
        if len(val) > 500:
            val = val[:500] + "…"
        detail_lines += (
            f"<tr><td style='padding:4px 12px;color:#666;vertical-align:top'>"
            f"{k}</td><td style='padding:4px 12px;font-family:monospace;"
            f"word-break:break-all'>{val}</td></tr>"
        )

    html = f"""<!DOCTYPE html>
<html><body style="font-family:-apple-system,Helvetica,Arial,sans-serif;color:#222">
<div style="max-width:600px;margin:0 auto;padding:24px">
  <div style="background:{tone['bg']};border-left:4px solid {tone['border']};padding:16px 20px;margin-bottom:24px">
    <div style="font-size:14px;color:{tone['fg']};text-transform:uppercase;letter-spacing:0.05em;font-weight:600">
      {tone['banner']}
    </div>
    <div style="font-size:18px;font-weight:600;margin-top:6px">{cat_label}</div>
    <div style="font-size:14px;color:#555;margin-top:4px">Subject: {subject}</div>
  </div>
  <p style="color:#444;line-height:1.5">{cat_desc}</p>
  <div style="border:1px solid #e5e5e5;border-radius:4px;margin-top:20px">
    <table style="width:100%;border-collapse:collapse;font-size:13px">
      <tr><td style="padding:4px 12px;color:#666">First seen</td><td style="padding:4px 12px">{first_seen_at}</td></tr>
      <tr><td style="padding:4px 12px;color:#666">Incident ID</td><td style="padding:4px 12px;font-family:monospace">{incident_id}</td></tr>
      <tr><td style="padding:4px 12px;color:#666">Category</td><td style="padding:4px 12px;font-family:monospace">{category}</td></tr>
      {detail_lines}
    </table>
  </div>
  <p style="color:#888;font-size:12px;margin-top:32px">
    Sent because you're subscribed to GhostPour {tone['footer_kind']} alerts. The
    next email for this same fingerprint won't fire until at least
    {INCIDENT_AUTO_RESOLVE_MINUTES} minutes of quiet pass.
  </p>
</div>
</body></html>
"""
    return subject_line, html


async def report_incident(
    db: aiosqlite.Connection,
    *,
    category: str,
    subject: str,
    details: dict | None = None,
    from_addr: str = "alerts@noreply.invalid",
    notify: bool = True,
) -> IncidentReport:
    """Report a critical failure. Idempotent per (category, subject)
    fingerprint while the incident is open.

    `notify=False` records the incident (the dashboard shows it) without
    the email or the operator push. A later report for the same open
    incident with `notify=True` sends them then, once. Built for
    cq_recall_degraded (2026-12-08): one slow recall that healed two
    minutes later was emailing the operator every time.

    Returns an `IncidentReport` describing what happened — useful for
    tests, dashboard wiring, and unit-level verification. Production
    callers can call-and-forget; this function never raises out of
    band for downstream failures (e.g., Resend transport errors are
    logged-but-swallowed because alerting must not break the
    request that triggered it).

    `from_addr` defaults to a noreply placeholder; production callers
    should pass settings.alert_email_from. We accept the placeholder
    so unit tests don't need to wire env."""
    if category not in KNOWN_CATEGORIES:
        logger.warning(
            "alerting.report_incident: unknown category=%r — recording anyway",
            category,
        )

    details = details or {}
    fingerprint = _fingerprint(category, subject)
    now = _utcnow_iso()

    # 1) Auto-resolve stale opens so a re-fire after quiet starts fresh.
    try:
        await _sweep_stale_incidents(db)
    except Exception as exc:
        logger.warning("alerting.sweep_failed reason=%s", exc)

    # 2) Look up open incident by fingerprint.
    cursor = await db.execute(
        "SELECT id, trigger_count, first_seen_at, notified_at FROM alert_incidents "
        "WHERE fingerprint = ? AND resolved_at IS NULL",
        (fingerprint,),
    )
    row = await cursor.fetchone()

    if row is not None:
        # Existing open incident — bump counter, no re-email.
        await db.execute(
            "UPDATE alert_incidents "
            "SET last_seen_at = ?, trigger_count = trigger_count + 1, "
            "    details_json = ? "
            "WHERE id = ?",
            (now, json.dumps(details), row[0]),
        )
        await db.commit()
        # Opened quietly (notify=False) and now sustained: say so, once.
        if notify and row[3] is None:
            emailed, _why = await _notify_incident(
                db, incident_id=row[0], category=category, subject=subject,
                details=details, first_seen_at=row[2], now=now, from_addr=from_addr)
            return IncidentReport(incident_id=row[0], is_new=False,
                                  emailed_to=emailed, suppressed_reason=_why)
        return IncidentReport(
            incident_id=row[0],
            is_new=False,
            emailed_to=[],
            suppressed_reason="incident_already_open",
        )

    # 3) New incident — insert row.
    incident_id = str(uuid.uuid4())

    await db.execute(
        "INSERT INTO alert_incidents "
        "(id, category, subject, fingerprint, first_seen_at, last_seen_at, "
        " trigger_count, details_json) "
        "VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
        (
            incident_id, category, subject, fingerprint,
            now, now, json.dumps(details),
        ),
    )
    await db.commit()

    if not notify:
        return IncidentReport(
            incident_id=incident_id,
            is_new=True,
            emailed_to=[],
            suppressed_reason="notify_withheld",
        )

    emailed, why = await _notify_incident(
        db, incident_id=incident_id, category=category, subject=subject,
        details=details, first_seen_at=now, now=now, from_addr=from_addr)
    return IncidentReport(
        incident_id=incident_id,
        is_new=True,
        emailed_to=emailed,
        suppressed_reason=why,
    )


async def _notify_incident(
    db: aiosqlite.Connection, *, incident_id: str, category: str, subject: str,
    details: dict, first_seen_at: str, now: str, from_addr: str,
) -> tuple[list[str], str | None]:
    """The operator push and the emails for one incident. Returns who was
    emailed and, when nobody was, why. Never raises."""
    # Stamped first and unconditionally: "notified" means we tried once, so
    # a repeat of the open incident never pushes or emails again, even when
    # there were no recipients or the send failed.
    await db.execute("UPDATE alert_incidents SET notified_at = ? WHERE id = ?",
                     (now, incident_id))
    await db.commit()
    recipients = await _active_recipients_for(db, category)

    # The operator's phone, independent of the email recipients: an outage
    # the only person who can fix it never hears about is the 2026-09-29 one.
    try:
        from app.config import get_settings
        from app.services.operator_push import push_incident
        await push_incident(db, category=category,
                            label=KNOWN_CATEGORIES.get(category, {}).get("label", category),
                            subject=subject, settings=get_settings())
    except Exception:  # noqa: BLE001
        logger.exception("alerting: operator push failed (email path continues)")

    if not recipients:
        return [], "no_recipients"

    subject_line, html = _render_email_html(
        category, subject, details, incident_id, first_seen_at,
    )

    emailed: list[str] = []
    for email, _name in recipients:
        try:
            result = await send_email(
                db,
                to=email,
                subject=subject_line,
                html=html,
                from_addr=from_addr,
                tags=[
                    {"name": "purpose", "value": "critical-alert"},
                    {"name": "category", "value": category},
                    # `stack` tag partitions traffic on the shared
                    # Resend account so analytics can cleanly split
                    # GP alerts from CQ alerts (CQ uses stack=cq on
                    # their side; coordinated with CQ team 2026-05-21).
                    {"name": "stack", "value": "gp"},
                ],
            )
            if result.sent:
                emailed.append(email)
        except Exception as exc:
            # Never propagate alerting failures out — log loudly so
            # we don't swallow forever, but the request that triggered
            # this alert must not be impacted by Resend transport
            # issues or anything else downstream.
            logger.exception(
                "alerting.send_failed category=%s subject=%s recipient=%s reason=%s",
                category, subject, email, exc,
            )

    if emailed:
        await db.execute(
            "UPDATE alert_incidents SET email_sent_at = ?, "
            "emailed_recipients = ? WHERE id = ?",
            (now, json.dumps(emailed), incident_id),
        )
        await db.commit()
        logger.info(
            "alerting.incident_opened category=%s subject=%s incident_id=%s "
            "emailed=%d",
            category, subject, incident_id, len(emailed),
        )

    return emailed, None


async def list_incidents(
    db: aiosqlite.Connection, *, limit: int = 100,
) -> list[dict]:
    """For dashboard history view. Includes open + resolved, newest first.

    Sweeps stale opens first (same rule and threshold as `report_incident`).
    Without this, an incident that goes quiet but never gets a re-fire to
    trigger the sweep stays flagged open forever — e.g. a one-off
    `openrouter_low_balance` with nothing alerting after it. Sweeping on load
    means viewing the dashboard reflects the real resolved state.
    """
    await _sweep_stale_incidents(db)
    cursor = await db.execute(
        "SELECT id, category, subject, fingerprint, first_seen_at, "
        "       last_seen_at, trigger_count, details_json, "
        "       email_sent_at, emailed_recipients, resolved_at "
        "FROM alert_incidents ORDER BY first_seen_at DESC LIMIT ?",
        (limit,),
    )
    rows = await cursor.fetchall()
    out: list[dict] = []
    for r in rows:
        out.append({
            "id": r[0],
            "category": r[1],
            "subject": r[2],
            "fingerprint": r[3],
            "first_seen_at": r[4],
            "last_seen_at": r[5],
            "trigger_count": r[6],
            "details": json.loads(r[7]) if r[7] else None,
            "email_sent_at": r[8],
            "emailed_recipients": json.loads(r[9]) if r[9] else [],
            "resolved_at": r[10],
            "status": "open" if r[10] is None else "resolved",
        })
    return out
