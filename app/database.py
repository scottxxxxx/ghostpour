import hashlib
import logging
import os
from datetime import datetime, timezone
from collections.abc import AsyncGenerator

import aiosqlite

_db_path: str = ""

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    apple_sub TEXT UNIQUE NOT NULL,
    email TEXT,
    tier TEXT NOT NULL DEFAULT 'free',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    monthly_cost_limit_usd REAL,
    monthly_used_usd REAL NOT NULL DEFAULT 0,
    overage_balance_usd REAL NOT NULL DEFAULT 0,
    allocation_resets_at TEXT,
    metadata TEXT
);

CREATE INDEX IF NOT EXISTS idx_users_apple_sub ON users(apple_sub);

CREATE TABLE IF NOT EXISTS refresh_tokens (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    token_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_refresh_tokens_user ON refresh_tokens(user_id);

CREATE TABLE IF NOT EXISTS usage_log (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    estimated_cost_usd REAL,
    request_timestamp TEXT NOT NULL,
    response_time_ms INTEGER,
    status TEXT NOT NULL DEFAULT 'success',
    error_message TEXT,
    call_type TEXT,
    prompt_mode TEXT,
    image_count INTEGER DEFAULT 0,
    session_duration_sec INTEGER,
    cached_tokens INTEGER,
    metadata TEXT
);

CREATE INDEX IF NOT EXISTS idx_usage_user_date ON usage_log(user_id, request_timestamp);
"""


class PyMigration:
    """A migration step that needs Python around its SQL.

    Every other entry in MIGRATIONS is a bare string, and that stays the
    default. This exists for the one shape a string cannot express: a step
    that must do a write, LOOK at what the write did, and then do a second
    statement inside the same transaction. `sql` is the text that goes into
    the migrations fingerprint, so editing it forces one sweep exactly as
    editing a string entry does. `run(db)` does the work and is held to the
    same contract as a string entry: idempotent, and safe on a database
    that already has rows.
    """

    def __init__(self, sql: str, run):
        self.sql = sql
        self.run = run

    def __str__(self) -> str:
        return self.sql


# v41 (2026-09-13): one transcript per (user, meeting).
#
# app/routers/cq_proxy.py stores an upload with INSERT OR REPLACE and a
# fresh uuid4() as the primary key. OR REPLACE fires only on a uniqueness
# conflict, the table's only uniqueness was that primary key, and a fresh
# uuid never conflicts, so the REPLACE had never once fired: a repeated
# upload of the same meeting APPENDED a second row. Two inserts against an
# in-memory copy of the production DDL produced two rows. It never bit
# because 0 of 265 production rows share a (user_id, meeting_id), but the
# client's ledger replays an orphaned upload under the SAME meeting_id on
# the strength of a comment saying GP is "idempotent per meeting_id
# (last-write-wins)". This index is what makes that comment true; the
# INSERT statement is already correct once it exists.
#
# The dedupe and the CREATE UNIQUE INDEX run back to back in ONE
# transaction, by construction rather than by luck. A read-then-index in
# two steps leaves a window in which a device that is offline right now
# replays an upload between "we counted 0 duplicates" and "the index
# exists", and the CREATE then fails on a duplicate nobody counted. The
# DELETE takes the write lock before the CREATE runs, so nothing can land
# between them, and a DELETE that finds nothing is a no-op that costs one
# scan. Latest created_at wins, tie broken on the highest rowid: not a
# guess, it is the exact semantics the index guarantees going forward,
# applied once to the past. Deduping is logged at WARNING with the count,
# because on prod today the expected count is zero and a non-zero number
# is a fact somebody should see.
_TRANSCRIPT_DUP_MEETINGS_SQL = """
SELECT COUNT(*) FROM (
    SELECT 1 FROM meeting_transcripts
    GROUP BY user_id, meeting_id HAVING COUNT(*) > 1
)
"""

# A row loses when a sibling with the same (user_id, meeting_id) is later
# by created_at, or equal on created_at and later by rowid. Exactly one row
# per group survives: the one with no later sibling.
_TRANSCRIPT_DELETE_LOSERS_SQL = """
DELETE FROM meeting_transcripts
WHERE EXISTS (
    SELECT 1 FROM meeting_transcripts AS o
    WHERE o.user_id = meeting_transcripts.user_id
      AND o.meeting_id = meeting_transcripts.meeting_id
      AND (o.created_at > meeting_transcripts.created_at
           OR (o.created_at = meeting_transcripts.created_at
               AND o.rowid > meeting_transcripts.rowid))
)
"""

# The old idx_transcripts_meeting (meeting_id only) STAYS. reports.py and
# webhooks.py look transcripts up by meeting_id alone, and an index whose
# leading column is user_id cannot serve that lookup.
_TRANSCRIPT_UNIQUE_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_transcripts_user_meeting "
    "ON meeting_transcripts(user_id, meeting_id)"
)


async def _dedupe_transcripts_then_unique_index(db) -> None:
    dup_meetings = (await (await db.execute(_TRANSCRIPT_DUP_MEETINGS_SQL)).fetchone())[0]
    cur = await db.execute(_TRANSCRIPT_DELETE_LOSERS_SQL)
    deleted = cur.rowcount
    if deleted > 0 or dup_meetings > 0:
        # rows_deleted is authoritative (it is what the DELETE did under the
        # write lock); meetings is the count read just before it.
        logging.getLogger("app.database").warning(
            "meeting_transcripts_deduped meetings=%d rows_deleted=%d "
            "rule=latest_created_at_then_highest_rowid", dup_meetings, deleted)
    await db.execute(_TRANSCRIPT_UNIQUE_INDEX_SQL)


MIGRATIONS = [
    # v1: Add metadata column to usage_log
    "ALTER TABLE usage_log ADD COLUMN metadata TEXT",
    # v2: Add query tracking columns to usage_log
    "ALTER TABLE usage_log ADD COLUMN call_type TEXT",
    "ALTER TABLE usage_log ADD COLUMN prompt_mode TEXT",
    "ALTER TABLE usage_log ADD COLUMN image_count INTEGER DEFAULT 0",
    "ALTER TABLE usage_log ADD COLUMN session_duration_sec INTEGER",
    "ALTER TABLE usage_log ADD COLUMN cached_tokens INTEGER",
    # v3: Add monthly allocation tracking to users
    "ALTER TABLE users ADD COLUMN monthly_cost_limit_usd REAL",
    "ALTER TABLE users ADD COLUMN monthly_used_usd REAL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN overage_balance_usd REAL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN allocation_resets_at TEXT",
    # v4: Add tier simulation columns
    "ALTER TABLE users ADD COLUMN simulated_tier TEXT",
    "ALTER TABLE users ADD COLUMN simulated_exhausted INTEGER DEFAULT 0",
    # v5: Add trial tracking columns
    "ALTER TABLE users ADD COLUMN is_trial INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN trial_start TEXT",
    "ALTER TABLE users ADD COLUMN trial_end TEXT",
    # v6: Add display_name for CQ user identity passthrough
    "ALTER TABLE users ADD COLUMN display_name TEXT",
    # v7: Store Apple originalTransactionId for server notification lookups
    "ALTER TABLE users ADD COLUMN original_transaction_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_users_original_txn ON users(original_transaction_id)",
    # v8: Add meeting_id to usage_log for per-meeting indexing (report generation)
    "ALTER TABLE usage_log ADD COLUMN meeting_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_usage_meeting ON usage_log(meeting_id)",
    # v9: Store transcripts for meeting report generation
    """CREATE TABLE IF NOT EXISTS meeting_transcripts (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id),
        meeting_id TEXT NOT NULL,
        transcript TEXT NOT NULL,
        project TEXT,
        project_id TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_transcripts_meeting ON meeting_transcripts(meeting_id)",
    # v10: Cache generated reports for recovery (30-day retention)
    """CREATE TABLE IF NOT EXISTS meeting_reports (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id),
        meeting_id TEXT NOT NULL UNIQUE,
        report_json TEXT NOT NULL,
        report_html TEXT NOT NULL,
        model TEXT,
        input_tokens INTEGER,
        output_tokens INTEGER,
        cost_usd REAL,
        generation_ms INTEGER,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_reports_meeting ON meeting_reports(meeting_id)",
    "CREATE INDEX IF NOT EXISTS idx_reports_created ON meeting_reports(created_at)",
    # v11: Persist tier-derived ai_tier label at generation time so cached
    # GETs return a stable label that survives model swaps.
    "ALTER TABLE meeting_reports ADD COLUMN ai_tier TEXT",
    # v12: Project Chat per-user quota tracking (calendar-month period, lazy reset)
    "ALTER TABLE users ADD COLUMN project_chat_used_this_period INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN project_chat_period TEXT",
    # v13: Memory capture quota + last-meeting CTA flags. Mirrors Project
    # Chat's lazy-reset pattern. memory_last_origin_id + memory_last_cta_kind
    # are written at /v1/capture-transcript time and consumed (then cleared)
    # by the next /v1/quilt/{user_id} fetch so the synthetic upsell card
    # only appears once per meeting.
    "ALTER TABLE users ADD COLUMN memory_used_this_period INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN memory_period TEXT",
    "ALTER TABLE users ADD COLUMN memory_last_origin_id TEXT",
    "ALTER TABLE users ADD COLUMN memory_last_cta_kind TEXT",
    # v14: meeting-report placeholder tracking. NULL report_status means
    # "real generated report"; any other value (e.g. 'placeholder_budget_blocked')
    # marks a canned upsell response that iOS should treat as non-editable
    # and surface under a 'Hide samples' toggle. is_editable is set explicitly
    # at persist time; NULL on legacy rows is treated as editable=true.
    "ALTER TABLE meeting_reports ADD COLUMN report_status TEXT",
    "ALTER TABLE meeting_reports ADD COLUMN is_editable INTEGER",
    # v15: email webhook event audit log. One row per delivered Resend webhook,
    # keyed by svix-id for idempotent ingest. Stores the full payload so we
    # can replay analysis without re-fetching from Resend.
    """CREATE TABLE IF NOT EXISTS email_events (
        id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        recipient TEXT,
        email_id TEXT,
        bounce_type TEXT,
        payload TEXT NOT NULL,
        received_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_email_events_recipient ON email_events(recipient)",
    "CREATE INDEX IF NOT EXISTS idx_email_events_type ON email_events(event_type, received_at)",
    # v16: active email suppression list. Recipients here are blocked from all
    # future sends. Populated by hard bounces and spam complaints. PK is the
    # lowercased recipient — normalize at write time so case-only differences
    # don't slip past `is_suppressed`.
    """CREATE TABLE IF NOT EXISTS email_suppression (
        recipient TEXT PRIMARY KEY,
        reason TEXT NOT NULL,
        source_event_id TEXT,
        suppressed_at TEXT NOT NULL
    )""",
    # v17: per-user marketing email opt-in state. Source of truth for
    # "may we send tips/news to this user." Default 0 (off) — GDPR
    # explicit-opt-in. Source distinguishes how the value was set (ios
    # toggle / unsubscribe link / spam complaint webhook / admin) so
    # we can audit unexpected flips.
    "ALTER TABLE users ADD COLUMN marketing_opt_in INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN marketing_opt_in_updated_at TEXT",
    "ALTER TABLE users ADD COLUMN marketing_opt_in_source TEXT",
    # v18: per-user web-search cap counter + audit log. searches_used is
    # the rolling counter for the current allocation period — reset by
    # the same lazy-reset path as monthly_used_usd. The search_usage
    # table is a per-search audit row written after each search-bearing
    # Anthropic response: enables per-user usage display in the admin
    # dashboard and offline reconciliation if the counter ever drifts
    # (e.g., Anthropic returned a search but our DB increment failed).
    "ALTER TABLE users ADD COLUMN searches_used INTEGER NOT NULL DEFAULT 0",
    """CREATE TABLE IF NOT EXISTS search_usage (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id),
        request_timestamp TEXT NOT NULL,
        meeting_id TEXT,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        searches_count INTEGER NOT NULL DEFAULT 1,
        search_cost_usd REAL,
        usage_log_id TEXT REFERENCES usage_log(id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_search_usage_user_date ON search_usage(user_id, request_timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_search_usage_meeting ON search_usage(meeting_id)",
    # v19: drop Project Chat count-quota columns. Replaced by the budget gate
    # (PRs #109-#121). SQLite 3.35+ supports DROP COLUMN; older runtimes
    # raise and the init_db try/except moves on (the columns simply remain
    # — they're unused by the code from this point on).
    "ALTER TABLE users DROP COLUMN project_chat_used_this_period",
    "ALTER TABLE users DROP COLUMN project_chat_period",
    # v20: critical-failure alert recipients. Operator-facing email list
    # for system-level outages (CQ unreachable, managed-provider auth
    # rejected, managed-provider monthly limit exhausted). Each row is
    # one address opted into the alert flow. `categories` is a JSON
    # array of category strings the recipient wants — empty/null = all.
    """CREATE TABLE IF NOT EXISTS alert_recipients (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        display_name TEXT,
        active INTEGER NOT NULL DEFAULT 1,
        categories TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    # v21: open-incident state. One row per (category, subject)
    # fingerprint while the incident is open; resolved rows stay for
    # the history view until purged by retention. fingerprint is unique
    # only WHERE resolved_at IS NULL — a resolved+re-opened incident
    # gets a fresh row, so the table doubles as immutable history.
    """CREATE TABLE IF NOT EXISTS alert_incidents (
        id TEXT PRIMARY KEY,
        category TEXT NOT NULL,
        subject TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        trigger_count INTEGER NOT NULL DEFAULT 1,
        details_json TEXT,
        email_sent_at TEXT,
        emailed_recipients TEXT,
        resolved_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_alert_incidents_open ON alert_incidents(fingerprint) WHERE resolved_at IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_alert_incidents_created ON alert_incidents(first_seen_at DESC)",
    # v22: Persist server-cleaned transcript alongside the report so cached
    # GETs return the same cleaned text the original POST did. Populated
    # when transcript_source is "ocr_captions" (or future modes) AND the
    # cleanup feature flag is enabled; NULL otherwise. iOS reads this
    # field optionally and falls back to its raw transcript when absent.
    "ALTER TABLE meeting_reports ADD COLUMN cleaned_transcript TEXT",
    # 2026-08-26: the language a report was GENERATED in (primary subtag the
    # LANGUAGE directive was built from, "en" when none) and the client's
    # stated transcript_language, raw. Echoed on generate and fetch so SS can
    # tag each stored report and refuse a cross-language sync overwrite (a
    # build-335 regeneration replaced a Spanish report with an English one).
    # v2026-08-27: every recall attempt, so "is the timeout right" is a
    # query rather than a guess. The container log answered it until now
    # and resets on every deploy, which is why the 08-27 degrade rate
    # (44% of full-scope recalls) could only be computed for one day.
    # `timeout_ms` records the budget each row RAN UNDER, so a later
    # change to the dial stays legible in the same table.
    """CREATE TABLE IF NOT EXISTS recall_observations (
        id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        app_id TEXT,
        user_id TEXT,
        tier TEXT,
        scope TEXT NOT NULL,
        outcome TEXT NOT NULL,
        duration_ms INTEGER,
        timeout_ms INTEGER,
        matched INTEGER,
        patch_count INTEGER
    )""",
    "CREATE INDEX IF NOT EXISTS idx_recall_obs_created ON recall_observations(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_recall_obs_scope ON recall_observations(scope, outcome)",
    "ALTER TABLE meeting_reports ADD COLUMN report_language TEXT",
    "ALTER TABLE meeting_reports ADD COLUMN transcript_language TEXT",
    # When the operator was told about an incident (email and/or push). NULL
    # on an incident recorded with notify withheld (2026-12-08, a single
    # degraded recall), so a later sustained report can notify exactly once.
    "ALTER TABLE alert_incidents ADD COLUMN notified_at TEXT",
    # Persist the cleaned transcript canonically beside the raw one, so the
    # served transcript can be the cleaned version and the dashboard can show
    # original-vs-cleaned. `transcript` stays raw; `cleaned_transcript` is the
    # cleanup output (null until cleanup runs).
    "ALTER TABLE meeting_transcripts ADD COLUMN cleaned_transcript TEXT",
    "ALTER TABLE meeting_transcripts ADD COLUMN cleaned_at TEXT",
    # v23: Unauthenticated telemetry events for app/meeting lifecycle
    # tracking. iOS pings on app_start, meeting_start, meeting_stop with
    # an anonymous device_id (identifierForVendor) and, when logged in,
    # an optional user_id so we can attribute pre-login activity to a
    # user retroactively. Raw events purge at 30 days; aggregates kept
    # forever in telemetry_daily_rollups. ip_hash is SHA256 of the
    # source IP (not stored raw) for per-IP abuse detection.
    """CREATE TABLE IF NOT EXISTS telemetry_events (
        id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        device_id TEXT NOT NULL,
        user_id TEXT,
        meeting_id TEXT,
        model_id TEXT,
        app_version TEXT,
        os_version TEXT,
        duration_seconds INTEGER,
        ip_hash TEXT,
        received_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_device ON telemetry_events(device_id)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_user ON telemetry_events(user_id) WHERE user_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_event ON telemetry_events(event_type, received_at)",
    # Daily rollup table — one row per (day, metric) pair, INSERT OR
    # REPLACE for idempotency. Metric keys are flat strings like
    # 'app_starts', 'distinct_devices', 'meetings_started',
    # 'meetings_stopped', 'meetings_per_model:<model_id>',
    # 'duration_avg_sec', 'duration_min_sec', 'duration_max_sec'.
    # Kept indefinitely (tiny table, useful for long-term trend lines).
    """CREATE TABLE IF NOT EXISTS telemetry_daily_rollups (
        day TEXT NOT NULL,
        metric TEXT NOT NULL,
        value REAL NOT NULL,
        PRIMARY KEY (day, metric)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_rollups_day ON telemetry_daily_rollups(day)",
    # v24: Signed cert pin manifests served at /v1/config/cert-pins.
    # iOS fetches the latest manifest, verifies the signature against a
    # baked-in public key, and uses the resulting pins. This decouples
    # pin updates from app releases: when Let's Encrypt rotates the cert
    # chain we sign and publish a new manifest, the app picks it up next
    # launch. Version is a monotonic integer (next_version = MAX + 1)
    # so iOS can refuse any version older than what it has already seen
    # (rollback protection). See app/services/cert_pin_signing.py for
    # the signing implementation and the wire-contract proposal at
    # /Users/scottguida/ShoulderSurf/docs/CERT_PINNING_PROPOSAL.md.
    """CREATE TABLE IF NOT EXISTS cert_pin_manifest (
        version INTEGER PRIMARY KEY,
        pins_json TEXT NOT NULL,
        issued_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        signature TEXT NOT NULL,
        created_at TEXT NOT NULL,
        created_by_admin_key_suffix TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_cert_pin_manifest_version_desc ON cert_pin_manifest(version DESC)",
    # v25: Richer telemetry dimensions for the dashboard. `device_model`
    # is the raw Apple hw.machine code from iOS (e.g. "iPhone17,3"); the
    # server maps it to a marketing name at query time. `app_locale` is
    # BCP-47ish (e.g. "en_US"). Both are optional on the wire so older
    # iOS builds that don't send them still validate.
    "ALTER TABLE telemetry_events ADD COLUMN device_model TEXT",
    "ALTER TABLE telemetry_events ADD COLUMN app_locale TEXT",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_device_model ON telemetry_events(device_model) WHERE device_model IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_app_version ON telemetry_events(app_version) WHERE app_version IS NOT NULL",
    # v26: Persist app identity (X-App-ID) for per-app segmented analytics.
    # Middleware sets request.state.app_id; threaded into the usage_log and
    # telemetry inserts. "unknown" when the header is absent. Lets the admin
    # dashboard split users/usage/models by app (shouldersurf vs techrehearsal).
    "ALTER TABLE usage_log ADD COLUMN app_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_usage_app ON usage_log(app_id) WHERE app_id IS NOT NULL",
    "ALTER TABLE telemetry_events ADD COLUMN app_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_app ON telemetry_events(app_id) WHERE app_id IS NOT NULL",
    # Coarse geo derived from the IP at ingestion (country + region only; never
    # the raw IP, never city). See app/services/geoip.py. Null until the geo DB
    # is installed. Powers Phase 2 region targeting.
    "ALTER TABLE telemetry_events ADD COLUMN country TEXT",
    "ALTER TABLE telemetry_events ADD COLUMN region TEXT",
    # v29: Distribution channel (2026-07-20). Sourced client-side from
    # StoreKit 2 AppTransaction.environment, which is Apple-signed and
    # present for every install even for non-purchasers: "production" =
    # App Store, "sandbox" = TestFlight, "xcode" = local dev build. Lets
    # the dashboard split TestFlight vs App Store usage as both channels
    # ship new versions. NULL for older builds that don't send it.
    "ALTER TABLE telemetry_events ADD COLUMN distribution TEXT",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_distribution ON telemetry_events(distribution) WHERE distribution IS NOT NULL",
    # v27: Per-call scenario sub-dimension. Tech Rehearsal is scenario-driven
    # (interview / negotiation / personal conversations) under ONE app_id, so
    # the client tags each call via metadata.scenario and we persist it here.
    # Lets analytics slice scenarios cleanly without splitting app_id. NULL
    # when the client doesn't send it (e.g. SS, or older TR builds).
    "ALTER TABLE usage_log ADD COLUMN scenario TEXT",
    "CREATE INDEX IF NOT EXISTS idx_usage_scenario ON usage_log(scenario) WHERE scenario IS NOT NULL",
    # v28: Server-decided promo campaigns (#promo). GP is the brains: campaigns
    # are authored here, GP decides per device what/whether/how-often to show via
    # the app_start ping, and the client is a thin view that renders + reports.
    # promo_campaigns = the authored definitions (targeting/frequency/schedule are
    # GP-internal JSON; variants carry the SS-facing render payload).
    """CREATE TABLE IF NOT EXISTS promo_campaigns (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft',     -- draft|active|paused|archived
        app_id TEXT NOT NULL,                      -- which app (X-App-ID) it targets
        starts_at TEXT,
        expires_at TEXT,
        priority INTEGER NOT NULL DEFAULT 0,
        mutual_exclusion_group TEXT,
        targeting TEXT,                            -- JSON: locales/app_version/usage/devices/tiers/...
        frequency TEXT,                            -- JSON: max_impressions/min_interval/cooldown/...
        placements TEXT,                           -- JSON array of {placement,priority}
        variants TEXT,                             -- JSON array (SS-facing render contract)
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_promo_campaigns_app ON promo_campaigns(app_id, status)",
    # promo_presentations = per (device, campaign) aggregate the decision engine
    # reads to enforce frequency. Written from the client's impression/dismiss/
    # click/convert events. device_id is the IDFV anchor (works pre-sign-in).
    """CREATE TABLE IF NOT EXISTS promo_presentations (
        device_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL,
        variant_id TEXT,
        app_id TEXT,
        shown_count INTEGER NOT NULL DEFAULT 0,
        first_shown_at TEXT,
        last_shown_at TEXT,                        -- drives min_interval
        last_dismissed_at TEXT,                    -- drives cooldown_after_dismiss
        last_clicked_at TEXT,
        converted_at TEXT,                         -- drives stop_after_convert
        PRIMARY KEY (device_id, campaign_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_promo_pres_campaign ON promo_presentations(campaign_id)",
    # promo_events = raw event log for analytics: macro funnel, avg view time
    # (visible_ms), and per-CTA click attribution (cta_id). Per-user history too.
    """CREATE TABLE IF NOT EXISTS promo_events (
        id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        device_id TEXT,
        user_id TEXT,
        campaign_id TEXT,
        variant_id TEXT,
        app_id TEXT,
        event_type TEXT NOT NULL,                  -- impression|dismiss|click|convert
        visible_ms INTEGER,                        -- impression/dismiss: time visible
        cta_id TEXT                                -- click: which CTA was tapped
    )""",
    "CREATE INDEX IF NOT EXISTS idx_promo_events_campaign ON promo_events(campaign_id, event_type)",
    "CREATE INDEX IF NOT EXISTS idx_promo_events_device ON promo_events(device_id)",
    # subscription_events = append-only log of every subscription lifecycle
    # transition. users.tier holds only the CURRENT tier; this is the history
    # that answers "ever subscribed?", "first subscribed when?", and the
    # month-by-month tier report (bookkeeping). Fed in real time by the Apple
    # Server Notifications webhook + verify-receipt, and by the reconciliation
    # sweep when it corrects drift. Truth is the event log; users.ever_subscribed
    # / first_subscribed_at are denormalized caches for the hot path.
    """CREATE TABLE IF NOT EXISTS subscription_events (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        event_type TEXT NOT NULL,                  -- normalized: subscribed|renewed|upgraded|downgraded|expired|revoked|refunded|billing_failed|reconciled|renewal_status_changed|renewal_pref_changed
        notification_type TEXT,                    -- raw Apple notificationType
        subtype TEXT,                              -- raw Apple subtype
        from_tier TEXT,
        to_tier TEXT,
        product_id TEXT,
        original_transaction_id TEXT,
        transaction_id TEXT,
        expires_at TEXT,                           -- Apple expiresDate (ISO), the period end
        environment TEXT,                          -- Production|Sandbox
        source TEXT NOT NULL DEFAULT 'assn',       -- assn|verify_receipt|reconciliation
        price_usd REAL,                            -- list price for the period (bookkeeping)
        effective_at TEXT NOT NULL,                -- Apple's event timestamp (or now)
        recorded_at TEXT NOT NULL,                 -- when GP wrote the row
        raw TEXT,                                  -- decoded transaction JSON, for audit
        offer_id TEXT                              -- ASC offer reference (StoreKit transaction.offer.id); per-pool redemption attribution
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sub_events_user ON subscription_events(user_id, effective_at)",
    "CREATE INDEX IF NOT EXISTS idx_sub_events_type ON subscription_events(event_type)",
    "CREATE INDEX IF NOT EXISTS idx_sub_events_effective ON subscription_events(effective_at)",
    # ASC offer attribution (SS emailed offer codes, 2026-07-17): client sends
    # offer_id on /v1/verify-receipt; "which accounts redeemed from the email
    # offer" = GET /webhooks/admin/subscriptions/redemptions.
    "ALTER TABLE subscription_events ADD COLUMN offer_id TEXT",
    # 2026-09-10: what Apple ACTUALLY said about the transaction, beside the
    # list-price bookkeeping in price_usd. Scott asked why the dashboard
    # showed $34.97 MRR when no Production subscription had ever been
    # charged; Apple's notification history showed every transaction was a
    # FREE_TRIAL or an offer code at price 0, while GP had recorded 9.99 on
    # each one. price_paid is the storefront amount (Apple sends milliunits;
    # stored as a decimal), currency its ISO code, offer_type Apple's 1..4,
    # offer_discount_type FREE_TRIAL|PAY_AS_YOU_GO|PAY_UP_FRONT, and
    # auto_renew_status the renewal-info flag (0 = the user has cancelled).
    "ALTER TABLE subscription_events ADD COLUMN price_paid REAL",
    "ALTER TABLE subscription_events ADD COLUMN currency TEXT",
    "ALTER TABLE subscription_events ADD COLUMN offer_type INTEGER",
    "ALTER TABLE subscription_events ADD COLUMN offer_discount_type TEXT",
    "ALTER TABLE subscription_events ADD COLUMN auto_renew_status INTEGER",
    # One row per subscription (Apple's originalTransactionId), refreshed
    # from Apple's subscription-status endpoint and from each notification
    # as it arrives. The dashboard's per-subscriber truth: trialing or
    # paying, auto-renew on or off, what the current period cost.
    """CREATE TABLE IF NOT EXISTS subscription_status (
        original_transaction_id TEXT PRIMARY KEY,
        user_id TEXT,
        product_id TEXT,
        tier TEXT,
        environment TEXT,
        status INTEGER,                 -- Apple: 1 active, 2 expired, 3 billing retry, 4 grace, 5 revoked
        auto_renew_status INTEGER,      -- 1 on, 0 off (cancelled), NULL unknown
        offer_type INTEGER,
        offer_discount_type TEXT,
        price_paid REAL,                -- the CURRENT period's charge, storefront currency
        currency TEXT,
        expires_at TEXT,
        paid_ever INTEGER NOT NULL DEFAULT 0,   -- any known transaction with price_paid > 0
        transaction_id TEXT,
        checked_at TEXT NOT NULL,
        source TEXT NOT NULL            -- apple_status|assn|verify_receipt
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sub_status_user ON subscription_status(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_sub_events_offer ON subscription_events(offer_id) WHERE offer_id IS NOT NULL",
    # Denormalized caches on users for the offer-code eligibility hot path
    # (never-subscribed targeting) and fast dashboard reads. Source of truth is
    # subscription_events; these are kept in lockstep by the same writers.
    "ALTER TABLE users ADD COLUMN ever_subscribed INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN first_subscribed_at TEXT",
    # offer_code_pool = the pool of one-time-use App Store offer codes GP holds
    # and hands out, one per user, behind a storekit_offer promo CTA. Loaded from
    # a Connect-API-minted batch (offer_codes.py); dispensed reserve-once at promo
    # resolve time (offer_dispense.py) and injected into the CTA's action.value.
    # A code belongs to an (offer_id, environment) pool so a sandbox test campaign
    # and the live production campaign never cross-contaminate. reserved_by_user is
    # the idempotency key (device fallback when signed out): the same actor always
    # gets the same code back rather than burning a new one each cold-launch resolve.
    """CREATE TABLE IF NOT EXISTS offer_code_pool (
        code TEXT PRIMARY KEY,                     -- redeemable one-time-use code string
        offer_id TEXT NOT NULL,                    -- ASC subscriptionOfferCodes id
        product_id TEXT,                           -- e.g. com.weirtech.shouldersurf.sub.pro.monthly
        environment TEXT NOT NULL,                 -- sandbox|production
        batch_id TEXT,                             -- ASC one-time-use batch id (provenance)
        status TEXT NOT NULL DEFAULT 'available',  -- available|reserved
        reserved_by_user TEXT,                     -- user_id the code is reserved to
        reserved_by_device TEXT,                   -- device_id fallback when unauthenticated
        reserved_at TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_offer_pool_dispense ON offer_code_pool(offer_id, environment, status)",
    "CREATE INDEX IF NOT EXISTS idx_offer_pool_user ON offer_code_pool(reserved_by_user, offer_id, environment)",
    "CREATE INDEX IF NOT EXISTS idx_offer_pool_device ON offer_code_pool(reserved_by_device, offer_id, environment)",
    # Fine-grained scenario kind alongside the coarse `scenario` bucket. TR's
    # prompts branch on ScenarioKind (jobInterview / payNegotiation /
    # hardConversation / ...), the client sends metadata.scenario_kind on every
    # call (additive, 2026-07-02), and server-side assembly selects guidance by
    # it — persist it so analytics and prompt debugging see the same axis the
    # assembly used. Case is preserved (camelCase enum values from TR).
    "ALTER TABLE usage_log ADD COLUMN scenario_kind TEXT",
    "CREATE INDEX IF NOT EXISTS idx_usage_scenario_kind ON usage_log(scenario_kind) WHERE scenario_kind IS NOT NULL",
    # Request labels (Scott, 2026-11-26: "categorize better to further
    # understand the query types they send"). Fixed vocabulary the client
    # owns, labels only and never the user's text; Tech Rehearsal is the
    # first sender. Before these columns an unknown metadata key was
    # accepted and silently dropped.
    #   round_format    interview round chips, comma joined
    #   phase           prep | practice | live | review
    #   grounding       jd_resume | jd_only | resume_only | none | described | sample
    #   practice_focus  standard | weak_answer | drifted_questions | retake
    "ALTER TABLE usage_log ADD COLUMN round_format TEXT",
    "ALTER TABLE usage_log ADD COLUMN phase TEXT",
    "ALTER TABLE usage_log ADD COLUMN grounding TEXT",
    "ALTER TABLE usage_log ADD COLUMN practice_focus TEXT",
    # City joins country/region per the approved targeting design (#318 §9:
    # city targeting on from day one, min-audience floor 25 enforced at
    # campaign authoring AND resolve). Derived from IP at ingestion like the
    # other two; raw IP still never stored. NULL until the client's next ping.
    "ALTER TABLE telemetry_events ADD COLUMN city TEXT",
    # Phase-2a document generation staging (docs/design/documents-phase2-
    # returned-files.md §4): NOT a file store — a 6h fetch window. The client
    # downloads on response-land and keeps the durable copy; a purge sweep
    # (startup + hourly) deletes expired rows and their bytes.
    """CREATE TABLE IF NOT EXISTS generated_files (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        app_id TEXT,
        name TEXT NOT NULL,
        media_type TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        storage_path TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_generated_files_user ON generated_files(user_id, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_generated_files_expiry ON generated_files(expires_at)",
    # Meeting share via iMessage (2026-08-21): SS's .shouldersurf archive
    # stored as uploaded and served back by share id; token is the URL and
    # carries no user id. Rows and bytes are deleted on expiry or revoke
    # by the retention sweep. See docs/design/meeting-share-scoping.md.
    """CREATE TABLE IF NOT EXISTS meeting_shares (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        app_id TEXT,
        token TEXT NOT NULL UNIQUE,
        storage_path TEXT NOT NULL,
        media_type TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        title TEXT NOT NULL,
        meeting_date TEXT,
        duration_seconds INTEGER,
        summary_line TEXT,
        transcript_included INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        revoked_at TEXT,
        view_count INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_meeting_shares_user ON meeting_shares(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_meeting_shares_expiry ON meeting_shares(expires_at)",
    # Meeting translations cache (2026-08-24): content-hash idempotency
    # for /v1/translations. cache_key already carries source+target+
    # engine_version. TRANSCRIPT rows inherit transcript retention and
    # are purged by the startup sweep; summary/report rows follow report
    # retention. See docs/wire-contracts/meeting-translations.md.
    """CREATE TABLE IF NOT EXISTS translations_cache (
        cache_key TEXT PRIMARY KEY,
        artifact TEXT NOT NULL,
        source_language TEXT NOT NULL,
        target_language TEXT NOT NULL,
        engine_version INTEGER NOT NULL,
        response_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_translations_artifact_age ON translations_cache(artifact, created_at)",
    # Generation turn records (phase 2 rescue, handoff Part 4): terminal
    # state of confirmed generation turns keyed by the CLIENT-minted
    # generation_id, same 6h clock as staging. files_json snapshots the
    # generated_files wire entries so the rescue returns them verbatim.
    """CREATE TABLE IF NOT EXISTS generations (
        generation_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        app_id TEXT,
        status TEXT NOT NULL,
        text TEXT,
        error_json TEXT,
        files_json TEXT,
        started_at TEXT NOT NULL,
        completed_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        PRIMARY KEY (generation_id, user_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_generations_expiry ON generations(expires_at)",
    # Generation DISCOVERY (2026-09-05, SS contract), AFTER the table above
    # so the adds see it on a fresh database too: the row is written at
    # begin() now, carrying where the turn belongs, so a project entry can
    # find a file GP built after a reinstall, a second device, or a closed
    # window. acked_at marks a done row the client has presented.
    "ALTER TABLE generations ADD COLUMN project_id TEXT",
    "ALTER TABLE generations ADD COLUMN meeting_id TEXT",
    "ALTER TABLE generations ADD COLUMN session_id TEXT",
    "ALTER TABLE generations ADD COLUMN question TEXT",
    "ALTER TABLE generations ADD COLUMN acked_at TEXT",
    "CREATE INDEX IF NOT EXISTS idx_generations_project ON generations(user_id, project_id)",
    "CREATE INDEX IF NOT EXISTS idx_generations_meeting ON generations(user_id, meeting_id)",
    # APNs device tokens (SS contract 2026-09-05). The PRIMARY KEY is the
    # device token ALONE: a token that moves to another user must REPLACE
    # its row, and a composite (user_id, device_token) key would keep both,
    # so one phone would take two pushes and one would name the wrong
    # account's file. bundle_id rides here because it is the APNs topic and
    # N-400 will want this table with a different one.
    """CREATE TABLE IF NOT EXISTS device_tokens (
        device_token TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        app_id TEXT,
        environment TEXT NOT NULL,
        bundle_id TEXT NOT NULL,
        app_build TEXT,
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_device_tokens_user ON device_tokens(user_id)",
    # Chat turn records (2026-08-30). Same shape and same 6h clock as
    # `generations` above, separate table because the semantics differ: this
    # one stores the WHOLE response body so a replay is indistinguishable
    # from the original answer, and it carries no expected-duration field
    # because we hold no honest estimate for a chat turn.
    #
    # Exists because three identical answers were built and paid for on
    # 2026-08-29 ($0.7995) and none reached the phone. A retry keyed on
    # turn_id costs a lookup instead of a second model call and a second
    # 400 KB upload.
    """CREATE TABLE IF NOT EXISTS chat_turns (
        turn_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        app_id TEXT,
        status TEXT NOT NULL,
        body_json TEXT,
        error_json TEXT,
        started_at TEXT NOT NULL,
        completed_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        PRIMARY KEY (turn_id, user_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chat_turns_expiry ON chat_turns(expires_at)",
    # Quiet per-tier monthly generation count cap (2026-07-19).
    # generations_used mirrors searches_used: rolling counter for the
    # current allocation period, incremented on each DONE generation and
    # reset by the same lazy-reset path as monthly_used_usd. Counting
    # from the generations table won't work — its rows expire on the 6h
    # staging clock. Deliberately NO client surface (unlike search's
    # "N of M" counter): at cap the generation lane goes dormant and
    # file asks get the inline-chat alternative.
    "ALTER TABLE users ADD COLUMN generations_used INTEGER NOT NULL DEFAULT 0",
    # v30: Onboarding funnel telemetry (2026-07-20). One row per finished-or-
    # abandoned first-run onboarding, emitted on the anonymous ping as
    # event_type='onboarding_completed'. All behavioral, no PII: the name and
    # the voice-enrollment audio never leave the device, only booleans. Keyed
    # by device_id so it JOINs to future usage + conversion (the ping carries
    # user_id once signed in, bridging device -> account). `steps` is a JSON
    # array of {step, dwell_ms} for the per-page funnel; the flat columns are
    # the cohort dimensions we correlate against retention/conversion.
    """CREATE TABLE IF NOT EXISTS onboarding_events (
        id TEXT PRIMARY KEY,
        device_id TEXT NOT NULL,
        app_id TEXT,
        received_at TEXT NOT NULL,
        total_duration_ms INTEGER,
        completed INTEGER,                         -- 1 completed, 0 abandoned
        tour_skipped INTEGER,
        name_provided INTEGER,
        voice_enrolled INTEGER,
        auth_choice TEXT,                          -- apple | on_device | NULL
        abandoned_at_step TEXT,                    -- NULL when completed
        steps TEXT,                                -- JSON [{step, dwell_ms}, ...]
        app_version TEXT,
        os_version TEXT,
        device_model TEXT,
        app_locale TEXT,
        distribution TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_onboarding_device ON onboarding_events(device_id)",
    "CREATE INDEX IF NOT EXISTS idx_onboarding_received ON onboarding_events(received_at)",
    # v31: Apple Ads install attribution (2026-07-21). One row per (device,
    # app): the AdServices token iOS posts on first launch, exchanged at
    # Apple's AdServices API for campaign/ad group/keyword by the sweep
    # daemon (app/services/apple_ads_attribution.py). status vocabulary:
    # pending (awaiting exchange), attributed, organic (attribution=false),
    # no_token (authenticated link call arrived before any token), expired
    # (>24h unexchanged), error (Apple rejected the token).
    # standard_payload=1 marks personalized-ads-off installs whose ids are
    # the literal placeholder 1234567890 ("Apple Ads, keyword unknown").
    # user_id is backfilled by the authenticated link call and joins to
    # subscription_events / users.ever_subscribed for CAC. token is cleared
    # after any terminal exchange outcome. No purge: rows are tiny and CAC
    # analysis wants history.
    """CREATE TABLE IF NOT EXISTS ad_attribution (
        id TEXT PRIMARY KEY,
        device_id TEXT NOT NULL,
        app_id TEXT NOT NULL,
        user_id TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        attribution INTEGER,
        campaign_id INTEGER,
        ad_group_id INTEGER,
        keyword_id INTEGER,
        ad_id INTEGER,
        conversion_type TEXT,
        click_date TEXT,
        country_or_region TEXT,
        standard_payload INTEGER NOT NULL DEFAULT 0,
        token TEXT,
        app_version TEXT,
        first_launch_at TEXT,
        created_at TEXT NOT NULL,
        exchanged_at TEXT,
        last_attempt_at TEXT,
        UNIQUE(device_id, app_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ad_attribution_status ON ad_attribution(status)",
    "CREATE INDEX IF NOT EXISTS idx_ad_attribution_user ON ad_attribution(user_id)",
    # v32: Detailed gantt v1 (2026-07-21). project_prefs = per-(user,
    # project) preferences resolved server-side; first key gantt_style
    # ("simple"|"detailed"), set by the user's reply word at a gantt offer.
    # plan_snapshots = the extracted task list of every rendered gantt
    # (both styles), the dated history v2 slip tracking computes against.
    # No purge on either: prefs are tiny, slip wants the full trail.
    """CREATE TABLE IF NOT EXISTS project_prefs (
        user_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, project_id, key)
    )""",
    """CREATE TABLE IF NOT EXISTS plan_snapshots (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        app_id TEXT,
        project_id TEXT,
        template_id TEXT NOT NULL,
        project_name TEXT,
        meeting_date TEXT,
        tasks_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_plan_snapshots_user ON plan_snapshots(user_id, project_id, created_at)",
    # v33: telemetry build number (2026-07-22). CFBundleVersion on pings,
    # closing the same-marketing-version blind spot: builds 749 and 777
    # were both "1.14" and indistinguishable on the wire.
    "ALTER TABLE telemetry_events ADD COLUMN app_build TEXT",
    # v34: durable device first-seen (2026-07-27), feeding the dashboard's
    # new-installs trend. Raw telemetry purges at 30 days, so first-seen
    # computed from raw events would mark any device quiet for a month as
    # new again. One row per device, pinned forever. Anonymous (device_id
    # only, no user linkage) — intentionally NOT in the account-deletion
    # purge list, same standing as telemetry_daily_rollups. Backfilled at
    # startup from surviving raw events, so pre-existing devices carry a
    # first_seen_at capped by the 30-day purge horizon.
    """CREATE TABLE IF NOT EXISTS telemetry_devices (
        device_id TEXT PRIMARY KEY,
        first_seen_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_devices_first_seen ON telemetry_devices(first_seen_at)",
    # v35: welcome-email queue (2026-07-28). A subscriber's personal
    # thank-you letter sends ~1h after the first paid event (immediate
    # send reads as automation; the delay buys the letter authenticity).
    # Durable queue + sweep because deploys restart the container often;
    # users.welcome_email_sent_at is the once-ever guard that outlives
    # the queue row.
    """CREATE TABLE IF NOT EXISTS welcome_email_queue (
        user_id TEXT PRIMARY KEY,
        tier TEXT NOT NULL,
        is_trial INTEGER NOT NULL DEFAULT 0,
        due_at TEXT NOT NULL,
        enqueued_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0
    )""",
    "ALTER TABLE users ADD COLUMN welcome_email_sent_at TEXT",
    # Demo and test accounts kept out of the dashboard's counts and usage
    # analytics without touching their entitlements (Scott, 2026-10-13: the
    # Meeting Memory demo account for shouldersurf.com screenshots).
    "ALTER TABLE users ADD COLUMN exclude_from_stats INTEGER NOT NULL DEFAULT 0",
    # v36: per-app account deletion (2026-08-01, TR App Review 5.1.1(v)).
    #
    # `users` is keyed on apple_sub, and Apple issues that subject per
    # developer TEAM rather than per app — so the same Apple ID signing
    # into Shoulder Surf and Tech Rehearsal is ONE row, and an unscoped
    # delete from either app took the other app's data with it. This
    # ledger is the membership fact the purge scopes against: which apps
    # has this account actually signed into. Upserted on every token
    # issue (app/routers/auth.py).
    """CREATE TABLE IF NOT EXISTS user_apps (
        user_id TEXT NOT NULL REFERENCES users(id),
        app_id TEXT NOT NULL,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        PRIMARY KEY (user_id, app_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_user_apps_app ON user_apps(app_id)",
    # Sessions and search metering were the two user-keyed tables with no
    # app attribution, so a scoped delete could neither revoke only the
    # deleting app's sessions nor drop only its metering rows.
    "ALTER TABLE refresh_tokens ADD COLUMN app_id TEXT",
    "ALTER TABLE search_usage ADD COLUMN app_id TEXT",
    # Backfill membership for accounts that predate the ledger, from the
    # two tables that already carried app_id. INSERT OR IGNORE keeps this
    # idempotent across boots and never resurrects an app the user has
    # since deleted (that purge takes these rows with it).
    """INSERT OR IGNORE INTO user_apps (user_id, app_id, first_seen_at, last_seen_at)
       SELECT user_id, app_id, MIN(request_timestamp), MAX(request_timestamp)
       FROM usage_log
       WHERE user_id IS NOT NULL AND app_id IS NOT NULL AND app_id != 'unknown'
       GROUP BY user_id, app_id""",
    """INSERT OR IGNORE INTO user_apps (user_id, app_id, first_seen_at, last_seen_at)
       SELECT user_id, app_id, MIN(received_at), MAX(received_at)
       FROM telemetry_events
       WHERE user_id IS NOT NULL AND app_id IS NOT NULL AND app_id != 'unknown'
       GROUP BY user_id, app_id""",
    # v37: poisoned-config-cache detection (2026-08-02, SS RemoteConfigManager
    # loadConfig:147/162).
    #
    # When a served config fails to decode, iOS deletes the cached copy and
    # falls back to the bundled one. The next sync then negotiates from the
    # bundled version, we hand back the full payload, and it fails to decode
    # again. That is not a one-time revert, it is a loop that repeats on every
    # launch for as long as the build is installed, and the only trace on the
    # device is a local log line that never reaches telemetry.
    #
    # It is visible from here for free, though: a healthy client advances its
    # X-Config-Version and starts getting "not changed", while a looping one
    # presents the SAME version forever and takes a full payload every time.
    # One row per (user, app, config, stuck version); `occurrences` and the
    # first/last timestamps are what separate a real loop from the single
    # full-payload fetch every healthy client makes after we publish.
    """CREATE TABLE IF NOT EXISTS config_stalls (
        user_id TEXT NOT NULL,
        app_id TEXT NOT NULL,
        config_name TEXT NOT NULL,
        client_version INTEGER NOT NULL,
        server_version INTEGER NOT NULL,
        app_build TEXT,
        app_version TEXT,
        occurrences INTEGER NOT NULL DEFAULT 1,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        alerted_at TEXT,
        PRIMARY KEY (user_id, app_id, config_name, client_version)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_config_stalls_last_seen ON config_stalls(last_seen_at)",
    # v38: client-reported config decode failures (2026-08-02). SS ships a
    # `config_decode_failed` telemetry event carrying the file, a
    # schema-only reason ("typeMismatch expected=String at=
    # providers[0].apiFormat") and the payload size. It fires once per file
    # per process, because repetition across launches is the signal and
    # repetition within one launch is noise.
    #
    # This is the precise counterpart to config_stalls: that one infers a
    # problem from a user whose config version never advances, this one is
    # the client telling us outright what broke and where. It is anonymous
    # (device_id, no account), and it only exists on builds new enough to
    # send it, which is why both signals are kept: build 803 is frozen and
    # will never report this.
    """CREATE TABLE IF NOT EXISTS config_decode_failures (
        id TEXT PRIMARY KEY,
        device_id TEXT NOT NULL,
        app_id TEXT NOT NULL,
        config_name TEXT NOT NULL,
        reason TEXT NOT NULL,
        byte_count INTEGER,
        app_version TEXT,
        app_build TEXT,
        os_version TEXT,
        received_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_cfg_decode_fail_seen ON config_decode_failures(received_at)",
    "CREATE INDEX IF NOT EXISTS idx_cfg_decode_fail_what ON config_decode_failures(config_name, app_build)",
    # v39: config test audience (2026-08-03, Scott). A named set of accounts
    # that receive `tester/` config variants before the rest of the base
    # does. Every served config is a live change to an app we cannot roll
    # back per user, so the ability to prove one on a real device first is
    # the missing safety step, not a convenience. One row per tester;
    # `active=0` retires an account without losing the record of who was
    # testing when something shipped.
    # v40: feature-gate events (2026-08-04). Gate CTAs reported nothing, so
    # the copy we most wanted to A/B test was the copy we could not measure.
    # `feature` is the entitlement key the user was blocked on; `surface` is
    # where the ask rendered. Both are NULL for ordinary campaign events, and
    # campaign_id is NULL for a baseline gate event with no campaign behind
    # it, which is what makes control and variant comparable on one key.
    "ALTER TABLE promo_events ADD COLUMN feature TEXT",
    "ALTER TABLE promo_events ADD COLUMN surface TEXT",
    "CREATE INDEX IF NOT EXISTS idx_promo_events_feature ON promo_events(feature, event_type) WHERE feature IS NOT NULL",
    # Why the user was blocked. Without it a signed-out user hitting People
    # is indistinguishable from a Free user hitting Project Chat, and those
    # belong in different denominators: the funnel ends in "subscribed" and
    # signing in is not subscribing. SS caught this.
    "ALTER TABLE promo_events ADD COLUMN block_reason TEXT",
    """CREATE TABLE IF NOT EXISTS config_testers (
        user_id TEXT PRIMARY KEY,
        label TEXT,
        active INTEGER NOT NULL DEFAULT 1,
        added_at TEXT NOT NULL,
        added_by TEXT
    )""",
    # v31b (2026-09-09): ad_attribution.last_attempt_at is stamped every time
    # the sweep gets an ANSWER from Apple for a row that stays pending (a 404
    # retry, an unexpected status). It is the sweep's own footprint. Without
    # it a 404 retry wrote nothing, so a sweep retrying one unexchangeable
    # token every 60s and a sweep that was not running left identical rows,
    # and the liveness alert had to infer the sweep's health from exchanges
    # that only happen when new tokens arrive. Fired falsely twice that way.
    "ALTER TABLE ad_attribution ADD COLUMN last_attempt_at TEXT",
    # v41 (2026-09-13): one transcript per (user, meeting). See the note
    # above _dedupe_transcripts_then_unique_index for the mechanism.
    PyMigration(
        _TRANSCRIPT_DELETE_LOSERS_SQL + _TRANSCRIPT_UNIQUE_INDEX_SQL,
        _dedupe_transcripts_then_unique_index,
    ),
    # Time to first token (2026-09-13). Integer milliseconds from the
    # moment the streaming request left the process to the first content
    # delta, stamped in the Anthropic stream adapter. NULL on every
    # non-streaming call, on every provider whose stream is a
    # non-streaming call in disguise, and on a stream that erred before
    # its first token: the column says "not measurable here" rather than
    # borrowing response_time_ms, so a coverage figure on the dashboard
    # stays honest about how much traffic this number describes.
    # response_time_ms is unchanged and still the whole wall clock.
    "ALTER TABLE usage_log ADD COLUMN ttft_ms INTEGER",
    # TypeSafe (Jev) judgments (2026-09-20). One row per attempt to use Jev
    # for a decision Haiku used to make, INCLUDING the attempts that never
    # reached it: `outcome` is ok, low_confidence, error, timeout or
    # breaker_open, and `fell_back` says whether Haiku made the decision in
    # the end. Its own table and not usage_log on purpose: a Jev failure is
    # not a failed user request (Haiku answers the turn), and usage_log's
    # status column feeds error rates and alerts that would read it as one.
    # No user text is stored here, only what was decided and how it went.
    """CREATE TABLE IF NOT EXISTS typesafe_calls (
        id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        app_id TEXT,
        judgment TEXT NOT NULL,
        mode TEXT NOT NULL,
        outcome TEXT NOT NULL,
        error_type TEXT,
        fell_back INTEGER NOT NULL DEFAULT 0,
        jev_ms INTEGER,
        fallback_ms INTEGER,
        input_tokens INTEGER,
        cost_usd REAL,
        confidence REAL,
        agreed INTEGER
    )""",
    "CREATE INDEX IF NOT EXISTS idx_typesafe_calls_created ON typesafe_calls(created_at)",
    # How many facts a judgment was asked about and how many it marked, so the
    # dashboard can say "marks per turn" (Scott, 2026-09-22). Written by the
    # N-400 evidence check; NULL for judgments that have no facts to count.
    "ALTER TABLE typesafe_calls ADD COLUMN facts_checked INTEGER",
    "ALTER TABLE typesafe_calls ADD COLUMN facts_marked INTEGER",
    # The flat app budget sums this user's spend in this app this month on
    # EVERY turn (app_budget.MONTH_SPEND_SQL). Without a covering index that
    # fetched every one of the user's rows from a table whose rows carry ~63 KB
    # of metadata: about seven seconds on a cold disk for the N-400 QA account
    # (3,710 rows), measured 2026-09-21. All four columns the statement touches,
    # in the order it filters, so the table is never read.
    "CREATE INDEX IF NOT EXISTS idx_usage_user_app_date_cost ON usage_log(user_id, app_id, request_timestamp, estimated_cost_usd)",
    # The whale check (cost_alerts.MONTH_COST_SQL, TOP_CALL_TYPES_SQL) filters
    # by user and month WITHOUT app_id, so the index above is not a prefix
    # match for it and SQLite fell back to (user_id, request_timestamp) plus
    # a table fetch per row: 0.6 s and 7.4 s cool on the N-400 QA account,
    # measured on prod 2026-09-22, inline before the streamed envelope. Every
    # column both statements touch, filter order first, so the table is
    # never read.
    "CREATE INDEX IF NOT EXISTS idx_usage_user_date_cost_calltype ON usage_log(user_id, request_timestamp, estimated_cost_usd, call_type)",
    # An anonymous purchase account merged into an existing Apple account at
    # Sign in with Apple (2026-09-26). The receipt of what moved, and the
    # record Scott asked for so ContextQuilt's Memory can be merged LATER: no
    # CQ call is made at merge time for iOS 1.18.
    """CREATE TABLE IF NOT EXISTS anonymous_merges (
        anonymous_user_id TEXT PRIMARY KEY,
        into_user_id TEXT NOT NULL,
        merged_at TEXT NOT NULL,
        plan_moved INTEGER NOT NULL,
        plan_conflict INTEGER NOT NULL,
        original_transaction_id TEXT,
        moved_json TEXT NOT NULL,       -- {table: rows moved}; rows that would collide stay behind
        cq_merged_at TEXT               -- NULL until a Memory merge runs
    )""",
    # Accounts that are ONE PERSON (Scott, 2026-09-26: "show them, but track
    # it is the same account on two devices"). A verified restore that moves
    # a plan links the account it left to the one it reached; a merge links
    # the anonymous account to the Apple account. The dashboard groups by
    # these links, so a buyer on two devices counts once.
    # Anonymous allowance spend that outlives "Delete all my data" (Scott,
    # 2026-10-08: "Caps survive"). The caps are sums over usage_log, and a
    # delete removes those rows, so without this a delete handed the same
    # install a fresh allowance. Keyed on the account's apple_sub, which for an
    # anonymous account is already a one-way hash of the app and install id
    # (auth.anonymous_sub); no user_id, no content, no case id. Written only
    # at delete (account_deletion), read by anonymous_budget.check.
    """CREATE TABLE IF NOT EXISTS anonymous_spend_carry (
        sub_hash TEXT NOT NULL,
        app_id TEXT NOT NULL,
        lifetime_usd REAL NOT NULL DEFAULT 0,
        day TEXT,                       -- UTC date of day_usd, YYYY-MM-DD
        day_usd REAL NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (sub_hash, app_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_spend_carry_app_day ON anonymous_spend_carry(app_id, day)",
    """CREATE TABLE IF NOT EXISTS account_links (
        from_user_id TEXT NOT NULL,
        to_user_id TEXT NOT NULL,
        reason TEXT NOT NULL,           -- restore|merge
        original_transaction_id TEXT,
        linked_at TEXT NOT NULL,
        PRIMARY KEY (from_user_id, to_user_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_account_links_to ON account_links(to_user_id)",
    # Async meeting reports (2026-10-01, SS contract): one row per
    # (meeting, user) while a job runs or after it fails. Success deletes it,
    # so no row means "nothing pending, read meeting_reports".
    """CREATE TABLE IF NOT EXISTS report_jobs (
        meeting_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        status TEXT NOT NULL,           -- running|failed
        error_json TEXT,
        started_at TEXT NOT NULL,
        completed_at TEXT,
        PRIMARY KEY (meeting_id, user_id)
    )""",
    # Shoulder Surf Companion (Mac + Windows) telemetry (2026-09-29, agreed
    # with SS). Its OWN tables, never telemetry_events or telemetry_devices:
    # those feed the iPhone's new-installs trend and distinct_devices, and a
    # companion ping there would count as an iPhone install and an iPhone
    # active device. Companions carry no account (user_id NULL); only the
    # phone's own companion_linked row names a user.
    """CREATE TABLE IF NOT EXISTS companion_events (
        id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,       -- companion_start|companion_linked|companion_session_start|companion_session_stop
        device_id TEXT NOT NULL,        -- the companion's install id, or the PHONE's on the phone's companion_linked
        user_id TEXT,                   -- only on the phone's companion_linked
        app_id TEXT,
        platform TEXT,                  -- mac|windows (the sender's platform; ios on the phone's row)
        arch TEXT,
        first_run INTEGER,
        app_version TEXT,
        app_build TEXT,
        os_version TEXT,
        app_locale TEXT,
        meeting_id TEXT,
        duration_seconds INTEGER,
        companion_device_id TEXT,       -- phone's companion_linked: which companion it linked
        companion_platform TEXT,
        companion_version TEXT,
        ip_hash TEXT,
        country TEXT,
        received_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_companion_events_type ON companion_events(event_type, received_at)",
    "CREATE INDEX IF NOT EXISTS idx_companion_events_device ON companion_events(device_id)",
    "CREATE INDEX IF NOT EXISTS idx_companion_events_user ON companion_events(user_id) WHERE user_id IS NOT NULL",
    # One row per companion install, kept after the raw events purge so
    # install counts and versions in use survive it. Anonymous, like
    # telemetry_devices.
    """CREATE TABLE IF NOT EXISTS companion_installs (
        device_id TEXT PRIMARY KEY,
        platform TEXT,
        arch TEXT,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        last_version TEXT,
        last_build TEXT
    )""",
    # Website downloads through GET /v1/companion/download/{platform}.
    """CREATE TABLE IF NOT EXISTS companion_downloads (
        id TEXT PRIMARY KEY,
        platform TEXT NOT NULL,
        arch TEXT,
        ip_hash TEXT,
        country TEXT,
        ua_family TEXT,
        referrer_host TEXT,
        received_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_companion_downloads_at ON companion_downloads(received_at)",
    # N-400 by place and by case (Scott, 2026-10-05: sell in every state,
    # measure per state later, and track state AND city from both sources).
    # Filled on n400 calls only (usage_tracker.log_usage). `jurisdiction` is
    # the state the user picked ("US-CA", or "US-unknown"); `case_id` a random
    # per-application UUID from the client, so "per interview" stops being a
    # time-gap guess; geo_* come from the request IP (app/services/geoip.py,
    # the same lookup telemetry uses); form_city is the applicant's city the
    # client sends as metadata.city (onboarding or Part 4). No form state:
    # the state is jurisdiction.
    "ALTER TABLE usage_log ADD COLUMN jurisdiction TEXT",
    "ALTER TABLE usage_log ADD COLUMN case_id TEXT",
    "ALTER TABLE usage_log ADD COLUMN geo_country TEXT",
    "ALTER TABLE usage_log ADD COLUMN geo_region TEXT",
    "ALTER TABLE usage_log ADD COLUMN geo_city TEXT",
    "ALTER TABLE usage_log ADD COLUMN form_city TEXT",
    "CREATE INDEX IF NOT EXISTS idx_usage_jurisdiction ON usage_log(jurisdiction) WHERE jurisdiction IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_usage_case ON usage_log(case_id) WHERE case_id IS NOT NULL",
    # The anonymous daily ceiling (anonymous_budget.DAILY_SPEND_SQL) sums one
    # app's spend since midnight on EVERY anonymous turn. Every usage_log
    # column it touches, filter order first, so the table (rows of ~63 KB of
    # metadata) is never read; the lesson of idx_usage_user_app_date_cost.
    "CREATE INDEX IF NOT EXISTS idx_usage_app_date_user_cost ON usage_log(app_id, request_timestamp, user_id, estimated_cost_usd)",
    # Meetings in progress (Scott, 2026-10-09). A meeting_stop the user never
    # pressed is marked by the client ("recovered": sent on next launch for a
    # meeting the app died in, with the duration of its last heartbeat), so
    # the drop-off count can tell a lost meeting from a late one. A meeting
    # resumed through crash recovery mints a NEW meeting_id and names the one
    # it continues, so the two halves can be read as one meeting.
    "ALTER TABLE telemetry_events ADD COLUMN stop_reason TEXT",
    "ALTER TABLE telemetry_events ADD COLUMN resumed_from_meeting_id TEXT",
    # One row per meeting, upserted by every meeting_heartbeat ping (once a
    # minute while recording), never one row per beat: a four-hour meeting
    # would otherwise add 240 rows to a table whose every KPI is COUNT(*).
    # duration_seconds is the phone's clock, the same one meeting_stop sends.
    # One-time IAP unlocks (non-consumable), Scott 2026-10-13. Kept apart
    # from users.original_transaction_id on purpose: that column is the ONE
    # subscription slot, and an unlock's transaction written there would
    # break renewal matching. One row per Apple transaction; `grants` is the
    # JSON list of features this row turns on (for the "complete" pack, the
    # pack it resolved to). status: granted | pending | refund_flagged.
    """CREATE TABLE IF NOT EXISTS purchases (
        transaction_id TEXT PRIMARY KEY NOT NULL,
        original_transaction_id TEXT,
        user_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        grants TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'granted',
        environment TEXT,
        purchased_at TEXT,
        recorded_at TEXT NOT NULL,
        revoked_at TEXT,
        revoke_reason TEXT,
        source TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_purchases_user ON purchases(user_id)",
    # What Apple charged for an unlock, off the signed transaction only, so
    # the dashboard can show money (Scott, 2026-10-22). None = Apple did not say.
    "ALTER TABLE purchases ADD COLUMN price_paid REAL",
    "ALTER TABLE purchases ADD COLUMN currency TEXT",
    # An app's own paid plan (Tech Rehearsal 1.0, Scott 2026-11-30), one row
    # per (app, Apple original transaction). Apart from users.tier and
    # users.original_transaction_id on purpose: TR shares the user row with
    # ShoulderSurf, and a TR purchase must never move an SS plan.
    # status: active | expired | revoked | refunded.
    """CREATE TABLE IF NOT EXISTS app_entitlements (
        app_id TEXT NOT NULL,
        original_transaction_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        is_trial INTEGER NOT NULL DEFAULT 0,
        expires_at TEXT,
        environment TEXT,
        transaction_id TEXT,
        source TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (app_id, original_transaction_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_app_entitlements_user ON app_entitlements(user_id, app_id)",
    # The free monthly Project Chat taste (Scott 2026-10-13): one
    # CONVERSATION a month on SS AI, counted as distinct metadata.session_id
    # per UTC calendar month. New builds only; see project_chat_policy.
    """CREATE TABLE IF NOT EXISTS project_chat_taste (
        user_id TEXT NOT NULL,
        period TEXT NOT NULL,
        session_id TEXT NOT NULL,
        first_at TEXT NOT NULL,
        PRIMARY KEY (user_id, period, session_id)
    )""",
    """CREATE TABLE IF NOT EXISTS meeting_heartbeats (
        meeting_id TEXT PRIMARY KEY,
        device_id TEXT NOT NULL,
        app_id TEXT,
        first_at TEXT NOT NULL,
        received_at TEXT NOT NULL,
        duration_seconds INTEGER,
        paused INTEGER NOT NULL DEFAULT 0,
        beats INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_meeting_heartbeats_received ON meeting_heartbeats(received_at)",
    # The live view pairs each start with its stop by meeting_id; until now
    # that pairing was only ever done in aggregate (GROUP BY user_id).
    "CREATE INDEX IF NOT EXISTS idx_telemetry_meeting ON telemetry_events(meeting_id) WHERE meeting_id IS NOT NULL",
    # The I-765 Helper card inside N-400 Helper (Scott, 2026-10-09). The
    # campaign IS the "I-765 is ready" flag: it ships as a draft so the N-400
    # client's resolve on completion answers {} and nothing shows, and Scott
    # flips it to active from the Campaigns tab once I-765 has an App Store
    # id (the creative carries a placeholder id until then). INSERT OR IGNORE
    # so a dashboard edit is never overwritten by a boot; one row, one app.
    """INSERT OR IGNORE INTO promo_campaigns
         (id, name, status, app_id, priority, targeting, frequency, placements,
          variants, created_at, updated_at)
       VALUES ('n400_i765_crosspromo', 'I-765 Helper card after the N-400 is complete',
               'draft', 'n400', 10, '{}', '{"max_impressions": 3}',
               '[{"placement": "n400_complete", "priority": 10}]',
               '[{"variant_id": "card", "weight": 100, "render": "html", "html_url": "https://cz.shouldersurf.com/v1/promo/assets/n400-i765-complete.html", "content_locales": {"es": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/n400-i765-complete.html?lang=es"}, "pt": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/n400-i765-complete.html?lang=pt"}}}]',
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))""",
    # The mirror: the N-400 Helper card inside I-765 Helper (the I-765 lead's
    # ask, 2026-10-09). Same mechanism, same draft-until-ready rule; this one
    # flips active once N-400 Helper has an App Store id.
    """INSERT OR IGNORE INTO promo_campaigns
         (id, name, status, app_id, priority, targeting, frequency, placements,
          variants, created_at, updated_at)
       VALUES ('i765_n400_crosspromo', 'N-400 Helper card after the I-765 is complete',
               'draft', 'i765', 10, '{}', '{"max_impressions": 3}',
               '[{"placement": "i765_complete", "priority": 10}]',
               '[{"variant_id": "card", "weight": 100, "render": "html", "html_url": "https://cz.shouldersurf.com/v1/promo/assets/i765-n400-complete.html", "content_locales": {"es": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/i765-n400-complete.html?lang=es"}, "pt": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/i765-n400-complete.html?lang=pt"}}}]',
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))""",
    # The share card on N-400 Helper's Form screen (Scott via the auditor,
    # 2026-10-13): copy and link served as HTML so the share target can move
    # from the website to the App Store listing, and later carry links to
    # other apps, without a release. ACTIVE on purpose: only builds that ask
    # for placement n400_share ever see it, and they show the built-in card
    # when resolve returns nothing. Always on: no impression cap, and
    # repeat_after_convert so no device is ever suppressed.
    """INSERT OR IGNORE INTO promo_campaigns
         (id, name, status, app_id, priority, targeting, frequency, placements,
          variants, created_at, updated_at)
       VALUES ('n400_share_card', 'Share N-400 Helper card on the Form screen',
               'active', 'n400', 10, '{}', '{"repeat_after_convert": true}',
               '[{"placement": "n400_share", "priority": 10}]',
               '[{"variant_id": "card", "weight": 100, "render": "html", "html_url": "https://cz.shouldersurf.com/v1/promo/assets/n400-share.html", "content_locales": {"es": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/n400-share.es.html"}, "pt": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/n400-share.pt.html"}}}]',
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))""",
    # The "Other forms" section on N-400 Helper's Home screen (Scott via the
    # auditor, 2026-10-13): whether it shows and what it offers come from GP.
    # PAUSED on purpose: no answer means no section, which is what the app
    # shows today, and Scott turns it on from the dashboard once every card
    # links somewhere real (App Store guideline 2.1). Always on once active:
    # no impression cap, never suppressed after a convert.
    """INSERT OR IGNORE INTO promo_campaigns
         (id, name, status, app_id, priority, targeting, frequency, placements,
          variants, created_at, updated_at)
       VALUES ('n400_home_forms', 'Other forms section on the N-400 Home screen',
               'paused', 'n400', 10, '{}', '{"repeat_after_convert": true}',
               '[{"placement": "n400_home_forms", "priority": 10}]',
               '[{"variant_id": "section", "weight": 100, "render": "html", "html_url": "https://cz.shouldersurf.com/v1/promo/assets/n400-home-forms.html", "content_locales": {"es": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/n400-home-forms.es.html"}, "pt": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/n400-home-forms.pt.html"}}}]',
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))""",
    # Record-only ledger of Apple's purchase notifications for client-gated
    # apps (Scott, 2026-10-18; app/services/app_purchases.py). Never joined
    # to a grant. app_account_token is N-400's A-Number hash, so it ties
    # purchases to each other and to nothing GP holds.
    """CREATE TABLE IF NOT EXISTS app_purchases (
        transaction_id TEXT PRIMARY KEY NOT NULL,
        original_transaction_id TEXT,
        app_id TEXT NOT NULL,
        bundle_id TEXT NOT NULL,
        product_id TEXT,
        app_account_token TEXT,
        purchased_at TEXT,
        price_milli INTEGER,
        currency TEXT,
        storefront TEXT,
        environment TEXT,
        recorded_at TEXT NOT NULL,
        revoked_at TEXT,
        revoke_reason TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_app_purchases_app ON app_purchases(app_id, purchased_at)",
    # The dashboard's per-case usage read (app/services/case_stats.py).
    # Partial, so it holds only the form apps' rows that carry a case.
    "CREATE INDEX IF NOT EXISTS idx_usage_app_case_ts ON usage_log(app_id, case_id, request_timestamp, user_id) WHERE case_id IS NOT NULL",
    # The per-IP anonymous allowance (Scott, 2026-10-19: "block on ip if they
    # go over $2"). A salted hash of the IPv4 address or IPv6 /64, written on
    # form-app turns only (usage_tracker.n400_place_columns); never the IP.
    "ALTER TABLE usage_log ADD COLUMN ip_hash TEXT",
    "CREATE INDEX IF NOT EXISTS idx_usage_app_ip ON usage_log(app_id, ip_hash, request_timestamp, user_id, estimated_cost_usd) WHERE ip_hash IS NOT NULL",
    # I-765 Helper's own share card and "Other forms" section (the I-765
    # lead, 2026-10-18), mirrored from n400_share_card and n400_home_forms.
    # BOTH PAUSED, unlike N-400's active share card: there is no I-765
    # website and no App Store id yet, so the share link is the same
    # id0000000000 placeholder the cross-promo cards carry. Scott turns each
    # on from the Campaigns tab once its link is real (guideline 2.1).
    """INSERT OR IGNORE INTO promo_campaigns
         (id, name, status, app_id, priority, targeting, frequency, placements,
          variants, created_at, updated_at)
       VALUES ('i765_share_card', 'Share I-765 Helper card on the Form screen',
               'paused', 'i765', 10, '{}', '{"repeat_after_convert": true}',
               '[{"placement": "i765_share", "priority": 10}]',
               '[{"variant_id": "card", "weight": 100, "render": "html", "html_url": "https://cz.shouldersurf.com/v1/promo/assets/i765-share.html", "content_locales": {"es": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/i765-share.es.html"}, "pt": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/i765-share.pt.html"}}}]',
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))""",
    """INSERT OR IGNORE INTO promo_campaigns
         (id, name, status, app_id, priority, targeting, frequency, placements,
          variants, created_at, updated_at)
       VALUES ('i765_home_forms', 'Other forms section on the I-765 Home screen',
               'paused', 'i765', 10, '{}', '{"repeat_after_convert": true}',
               '[{"placement": "i765_home_forms", "priority": 10}]',
               '[{"variant_id": "section", "weight": 100, "render": "html", "html_url": "https://cz.shouldersurf.com/v1/promo/assets/i765-home-forms.html", "content_locales": {"es": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/i765-home-forms.es.html"}, "pt": {"html_url": "https://cz.shouldersurf.com/v1/promo/assets/i765-home-forms.pt.html"}}}]',
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
               strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))""",
    # The admin dashboard's windowed aggregates (webhooks.dashboard: totals,
    # by provider and model, by call type, by scenario, top users, today,
    # the latency list, cache savings, the daily trend, and the TTFT
    # percentile reads) filter usage_log on request_timestamp ALONE. Every
    # composite index above leads with user_id or app_id, so each of those
    # eleven statements was a full scan of a table whose rows carry the raw
    # request and response text. Measured on the live dashboard 2026-11-01:
    # GET /admin/dashboard?days=7 took 0.4 to 1.5 s warm and 24 to 29 s on
    # the first call after a container restart, which is every deploy, as
    # eleven scans read most of a 636 MB file off a cold disk. With this one
    # index every one of them plans as SEARCH USING COVERING INDEX. Measured
    # 2026-11-01 on a 50k-row, 645 MB local copy (SSD, so the cold figure is
    # smaller than prod's HDD-backed one): 4.1 to 4.4 s cold and 0.6 to
    # 0.7 s warm became 0.09 s cold and 0.03 s warm, same numbers out.
    # /admin/latency-trends (request_timestamp >= ?, no user or app) is
    # covered by it too. Column order: the range column first, then every
    # column those statements read, so the table is never touched.
    # Insert cost: one more b-tree per usage_log write (the thirteenth
    # secondary index on the table), about 150 to 200 bytes per row against
    # rows of several KB to 63 KB; timestamps are monotonic, so the entry
    # lands on the rightmost leaf (an append, no random page), which is the
    # cheapest shape a secondary index can have. Measured on the 50k-row
    # copy: the index is 7.1 MB, about 1% of the file, and building it on
    # the existing rows took 1.1 s, which is what the first boot after this
    # deploys pays once.
    "CREATE INDEX IF NOT EXISTS idx_usage_date_dash ON usage_log(request_timestamp, status, app_id, user_id, provider, model, call_type, scenario, input_tokens, output_tokens, cached_tokens, estimated_cost_usd, response_time_ms, ttft_ms)",
    # The dashboard's users list (GET /admin/users; webhooks._list_users_sql,
    # 2026-11-01) rolls usage_log up per user in ONE pass. What made the
    # old query slow was metadata: it holds a 24 KB raw_request for 30
    # days, and the list ran json_extract over it four times per row per
    # user for two small counts (files generated, documents attached).
    # Receipt: 15.8 s and 16.9 s right after a restart, 2 to 3 s warm,
    # 2026-10-31. The two counts now live in plain columns, written by
    # usage_tracker.log_usage from the same dict that becomes metadata, and
    # backfilled here once from the JSON. 0 means "none", never NULL, so
    # the backfill is one-shot: after it, no row matches `IS NULL` and the
    # partial index below (empty from then on) answers the re-run in one
    # probe instead of a table scan on every later sweep. json_valid guards
    # the json_extract so one malformed blob cannot abort the whole
    # UPDATE; such a row gets 0, as a SUM over it would have treated NULL.
    # An expression index on json_extract(metadata, ...) was tried first
    # and dropped: SQLite then refuses to DROP any usage_log column ("error
    # in index ... after drop column"), which the schema-heal test does.
    "ALTER TABLE usage_log ADD COLUMN generated_count INTEGER",
    "ALTER TABLE usage_log ADD COLUMN documents_count INTEGER",
    "CREATE INDEX IF NOT EXISTS idx_usage_rollup_unfilled ON usage_log(generated_count) WHERE generated_count IS NULL",
    "UPDATE usage_log SET "
    "generated_count = COALESCE(CASE WHEN json_valid(metadata) THEN json_extract(metadata, '$.generated.count') END, 0), "
    "documents_count = COALESCE(CASE WHEN json_valid(metadata) THEN json_extract(metadata, '$.documents.count') END, 0) "
    "WHERE generated_count IS NULL",
    # Every column the roll-up reads, so SQLite answers it from this index
    # and never opens a row (SCAN ... USING COVERING INDEX, pinned by
    # tests/test_admin_users_query.py). Built after the backfill so the
    # UPDATE does not maintain it row by row.
    "CREATE INDEX IF NOT EXISTS idx_usage_user_rollup ON usage_log("
    "user_id, request_timestamp, status, app_id, call_type, input_tokens, "
    "output_tokens, estimated_cost_usd, image_count, generated_count, "
    "documents_count)",
    # The Users tab's location fallback (Scott, 2026-11-26): the latest
    # request IP place per account, for accounts whose app sends no
    # telemetry ping (N-400 and I-765 send none). Partial and covering, so
    # the read is this index alone and never a usage_log row.
    "CREATE INDEX IF NOT EXISTS idx_usage_user_geo ON usage_log("
    "user_id, request_timestamp, geo_country, geo_region, geo_city) "
    "WHERE geo_country IS NOT NULL",
    # Free-tier meeting report counts (Scott, 2026-11-15). One row per
    # (account, meeting) a REAL report was stored for; the bucket is the
    # model the client had selected. Not meeting_reports, which purges at
    # 30 days and could not hold the lifetime Apple-model count.
    """CREATE TABLE IF NOT EXISTS report_quota_ledger (
        user_id TEXT NOT NULL,
        meeting_id TEXT NOT NULL,
        bucket TEXT NOT NULL,
        month TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (user_id, meeting_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_report_quota_user_bucket ON report_quota_ledger(user_id, bucket, month)",
    # MetricKit crash and hang reports from Shoulder Surf (2026-11-24,
    # contract proposed by SS). POST /v1/diagnostics/crash, no auth. The
    # App Privacy label says "Crash Data, not linked to you", so this table
    # has NO user_id, device id, IP or IP hash column, and nothing joins it
    # to accounts. app_id is the X-App-ID header (an app, not a person).
    # report_id is client generated and is the dedupe key: a repeat is
    # ignored, never overwritten. `payload` is the exact JSON text of the
    # payload member as it arrived in the request body (see
    # app/routers/diagnostics.py). Purged at 180 days by
    # app/services/retention.py.
    """CREATE TABLE IF NOT EXISTS crash_reports (
        report_id TEXT PRIMARY KEY,
        received_at TEXT NOT NULL,
        app_id TEXT,
        kind TEXT NOT NULL,
        crash_time TEXT,
        app_version TEXT,
        app_build TEXT,
        os_version TEXT,
        device_model TEXT,
        signal TEXT,
        exception_type TEXT,
        exception_code TEXT,
        termination_reason TEXT,
        signature TEXT NOT NULL,
        payload TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_crash_reports_received ON crash_reports(received_at)",
    "CREATE INDEX IF NOT EXISTS idx_crash_reports_signature ON crash_reports(signature, received_at)",
    "CREATE INDEX IF NOT EXISTS idx_crash_reports_build ON crash_reports(app_build, received_at)",
    # Promo calls served off the allowance (Scott, 2026-11-25; first one is
    # SS's compare_summary). One row per (account, promo, UTC month): the
    # primary key IS the monthly cap, claimed with one INSERT so two
    # simultaneous taps cannot both be free. status 'claimed' until a
    # provider response exists, then 'served'; an unserved claim is deleted
    # when the request fails. See app/services/promo_metering.py.
    """CREATE TABLE IF NOT EXISTS promo_redemptions (
        user_id TEXT NOT NULL,
        promo TEXT NOT NULL,
        month TEXT NOT NULL,
        status TEXT NOT NULL,
        claim_token TEXT NOT NULL,
        claimed_at TEXT NOT NULL,
        served_at TEXT,
        app_id TEXT,
        PRIMARY KEY (user_id, promo, month)
    )""",
    # The promo a usage_log row was served under, NULL on every metered row.
    # A column rather than a metadata key so the allowance's own sums can
    # exclude promo rows with a plain `promo IS NULL` (app/services/allowance.py).
    "ALTER TABLE usage_log ADD COLUMN promo TEXT",
    # Help and "How Shoulder Surf Works" tour views (Shoulder Surf 1.21,
    # 2026-11-25). One row per help_viewed or tour_viewed ping on
    # /v1/events/ping, apart from telemetry_events so the lifecycle KPIs do
    # not count them. `payload` is the validated help or tour block as JSON:
    # slugs, bounded numbers and booleans, plus the Help search text
    # (normalized, personal-looking searches dropped at intake, see
    # app/routers/telemetry.py). user_id is there so flagged test accounts
    # can be left out of the numbers and so the rows go with the account.
    # Purged at 180 days by app/services/retention.py, search text included:
    # it lives nowhere else.
    """CREATE TABLE IF NOT EXISTS help_tour_events (
        id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,                  -- help_viewed | tour_viewed
        device_id TEXT NOT NULL,
        user_id TEXT,
        app_id TEXT,
        received_at TEXT NOT NULL,
        app_version TEXT,
        app_build TEXT,
        os_version TEXT,
        device_model TEXT,
        app_locale TEXT,
        distribution TEXT,
        payload TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_help_tour_received ON help_tour_events(received_at)",
    # The dashboard's first-view-per-device lookup groups on these.
    "CREATE INDEX IF NOT EXISTS idx_help_tour_device ON help_tour_events(event_type, device_id, received_at)",
    "CREATE INDEX IF NOT EXISTS idx_help_tour_user ON help_tour_events(user_id) WHERE user_id IS NOT NULL",
    # Help Ask (POST /v1/help/ask, 2026-11-26): one row per question GP sent
    # to the model. It is two things at once. It is the feature's spend
    # ledger: the row is written BEFORE the model call holding a worst-case
    # cost (cost_final = 0), and the same statement refuses to write it once
    # the UTC day's total has reached the cap, so the cap check and the
    # reservation are one atomic step (app/services/help_ask.py). And it is
    # the owner's "what did Help fail to answer" record: the question in its
    # normalized form (NULL with question_dropped = 1 when it looked like an
    # email, a link or a phone number), whether the articles covered it and
    # which were offered and used. Device only: no user_id and no IP, so no
    # account's allowance, cost or deletion touches it. Purged at 180 days
    # by app/services/retention.py.
    """CREATE TABLE IF NOT EXISTS help_ask_events (
        id TEXT PRIMARY KEY,
        received_at TEXT NOT NULL,
        day TEXT NOT NULL,                         -- UTC date, the spend bucket
        app_id TEXT,
        device_id TEXT NOT NULL,
        app_locale TEXT,
        app_version TEXT,
        app_build TEXT,
        question TEXT,
        question_dropped INTEGER NOT NULL DEFAULT 0,
        offered_article_ids TEXT NOT NULL,         -- JSON array, client rank order
        used_article_ids TEXT,                     -- JSON array, after the id guard
        covered INTEGER,
        outcome TEXT NOT NULL DEFAULT 'pending',   -- pending | answered | not_covered | fallback | model_error
        model TEXT,
        input_tokens INTEGER,
        output_tokens INTEGER,
        cost_usd REAL NOT NULL DEFAULT 0,
        cost_final INTEGER NOT NULL DEFAULT 0,     -- 0 while cost_usd is the reserved worst case
        latency_ms INTEGER
    )""",
    "CREATE INDEX IF NOT EXISTS idx_help_ask_day ON help_ask_events(day)",
    "CREATE INDEX IF NOT EXISTS idx_help_ask_received ON help_ask_events(received_at)",
    # Every Apple server notification applied, by notificationUUID, with its
    # signedDate (QA D8, 2026-12-08; app/routers/apple_webhooks.py
    # _claim_notification). A redelivery is recognised and skipped, and a
    # notification signed before one already applied to the same
    # subscription is ignored. A row without a UUID (older test payloads)
    # is keyed on the subscription, the date and the type.
    """CREATE TABLE IF NOT EXISTS apple_notification_log (
        notification_uuid TEXT PRIMARY KEY NOT NULL,
        original_transaction_id TEXT,
        notification_type TEXT,
        signed_date_ms INTEGER,
        received_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_apple_notification_log_otid ON apple_notification_log(original_transaction_id, signed_date_ms)",
    # Whether the logged notification moved the plan, so a renewal preference
    # UPGRADE (which moves it now) makes an older DID_RENEW stale and a
    # DOWNGRADE does not. NULL on rows from before this column: the ordering
    # query falls back to the type list for those.
    "ALTER TABLE apple_notification_log ADD COLUMN moves_plan INTEGER",
    # The claim's lifecycle (QA r6 on #1350): 'claimed' before processing,
    # 'applied' once the outcome committed. NULL on every row from before
    # this column, and those were all applied, so NULL reads as applied and
    # nothing is backfilled. Additive; a re-run is "duplicate column name".
    "ALTER TABLE apple_notification_log ADD COLUMN state TEXT",
    # Which store a purchase or subscription row came from (multi-store,
    # 2026-12-08; app/services/stores). Every row written before this column
    # existed is Apple's, because Apple was the only store, so the default is
    # 'apple' and nothing has to be backfilled. Additive and idempotent: a
    # re-run fails with "duplicate column name", which the sweep treats as
    # already applied. Every writer names its columns, so none of them has to
    # change for Apple rows to keep landing as 'apple'.
    "ALTER TABLE subscription_events ADD COLUMN store TEXT NOT NULL DEFAULT 'apple'",
    "ALTER TABLE subscription_status ADD COLUMN store TEXT NOT NULL DEFAULT 'apple'",
    "ALTER TABLE purchases ADD COLUMN store TEXT NOT NULL DEFAULT 'apple'",
    "ALTER TABLE app_entitlements ADD COLUMN store TEXT NOT NULL DEFAULT 'apple'",
    "ALTER TABLE app_purchases ADD COLUMN store TEXT NOT NULL DEFAULT 'apple'",
    # Which app a subscription belongs to. NULL on every existing row and on
    # every row the Apple tier paths write, and NULL means the tier app
    # (Shoulder Surf), because those paths only ever move users.tier. A
    # writer for another app's subscription sets it.
    "ALTER TABLE subscription_status ADD COLUMN app_id TEXT",
    # When a pooled offer code stops working (QA H3, 2026-12-08), from the
    # batch's expirationDate in App Store Connect. NULL = unknown, which
    # dispenses as before; a code past it is never handed out.
    "ALTER TABLE offer_code_pool ADD COLUMN expires_at TEXT",
    # Which identity provider made the account (2026-12-08, Android and Fire
    # TV sign-in). NULL on every row from before: those are Sign in with
    # Apple, or anonymous when apple_sub starts with "anonymous:". Google
    # and Amazon accounts set it, and their subject sits in apple_sub
    # namespaced ("google:<sub>", "amazon:<user_id>"), so the UNIQUE index
    # still holds and no provider's subject can collide with Apple's.
    "ALTER TABLE users ADD COLUMN auth_provider TEXT",
    # Comped plans (Scott, 2026-12-09, asked that one of our own accounts
    # stay Pro whether or not it pays). comp_tier is
    # a FLOOR: the account never sits below it, whatever Apple, the device
    # or an admin call says. NULL on every row = no comp.
    #
    # Held by a trigger, not by guards in each writer, because seven paths
    # lower users.tier today (ASSN EXPIRED/REVOKE/REFUND, sync-subscription
    # with no product or a lower one, verify-receipt to a lower product or a
    # trial, admin set-tier) and an eighth added later would not know about
    # a per-writer guard. Any UPDATE that leaves the tier below the floor is
    # put back to the floor with the plan values the row had before the
    # write, so a downgrade's "meter set to the cap" never strands a comped
    # account at zero allowance. Recursive triggers are off (SQLite's
    # default), so the restoring UPDATE does not fire this again.
    "ALTER TABLE users ADD COLUMN comp_tier TEXT",
    """CREATE TRIGGER IF NOT EXISTS users_comp_floor
       AFTER UPDATE OF tier ON users
       WHEN NEW.comp_tier IS NOT NULL
        AND (CASE NEW.tier WHEN 'plus' THEN 1 WHEN 'pro' THEN 2 WHEN 'admin' THEN 3 ELSE 0 END)
          < (CASE NEW.comp_tier WHEN 'plus' THEN 1 WHEN 'pro' THEN 2 WHEN 'admin' THEN 3 ELSE 0 END)
       BEGIN
         UPDATE users SET
           tier = NEW.comp_tier,
           monthly_cost_limit_usd = CASE WHEN OLD.tier = NEW.comp_tier
             THEN OLD.monthly_cost_limit_usd ELSE NEW.monthly_cost_limit_usd END,
           monthly_used_usd = CASE WHEN OLD.tier = NEW.comp_tier
             THEN OLD.monthly_used_usd ELSE 0 END,
           overage_balance_usd = OLD.overage_balance_usd,
           is_trial = 0, trial_start = NULL, trial_end = NULL
         WHERE id = NEW.id;
       END""",
    # Exchange rates for the admin dashboard's USD values (app/services/fx.py,
    # Scott 2026-12-18). One row per (day, currency): USD per one unit on
    # that day, ECB reference via Frankfurter. currency '*' marks a day as
    # fetched. A cache only: dropping it costs a refetch, never data.
    """CREATE TABLE IF NOT EXISTS fx_rates (
        day TEXT NOT NULL,
        currency TEXT NOT NULL,
        usd_per_unit REAL NOT NULL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (day, currency)
    )""",
]


# --- schema convergence: fast when nothing changed, self-healing when it did
#
# MEASURED on prod 2026-09-06: this loop is 4.93s COLD against 0.19s warm,
# and 15.09s of a 17.31s startup at real boot. uvicorn does not bind its
# port until it finishes, so every second is a 502 at the edge. It is 155
# schema statements doing random metadata access across a 190MB database on
# an HDD-backed disk: 95 succeed as idempotent no-ops and 60 raise
# "duplicate column name" (checked: ALL 60, nothing else hiding in there).
# Every boot, forever, to reach a state the database was already in.
#
# The obvious fix, a table recording what has been applied, trades away the
# property that makes this loop slow in the first place: it is SELF-HEALING.
# Swallowing "duplicate column" means the schema converges on the truth
# from any starting state. A record is a CLAIM, and a claim can be wrong in
# ways the sweep cannot: a volume restored from a Litestream snapshot taken
# mid-migration, a database promoted from another environment, a migration
# edited after being recorded, a boot that dies between applying and
# recording. The failure mode stops being a slow boot and becomes a
# silently wrong schema serving traffic, which is a bad thing to buy with
# fifteen seconds.
#
# So the record is not trusted on its own. We fingerprint the schema the
# database ACTUALLY has, from sqlite_master, and compare it against the
# fingerprint recorded alongside the migration set that produced it. Match
# on both, skip everything, cost is one query and a hash. Mismatch for ANY
# reason, run the full idempotent sweep exactly as before and re-record.
# The fast path is the normal boot; the self-healing path is still there
# for the abnormal one, which is the only place it was ever earning its
# keep.

_SCHEMA_STATE_TABLE = """
CREATE TABLE IF NOT EXISTS schema_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    schema_fingerprint TEXT NOT NULL,
    migrations_fingerprint TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

# `schema_state` is excluded from the fingerprint: creating it is itself a
# schema change, and including it would guarantee a mismatch on the very
# first boot after this ships and every boot after a reset.
_FINGERPRINT_SQL = """
SELECT name, sql FROM sqlite_master
WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' AND name != 'schema_state'
ORDER BY name
"""


def _normalize(sql: str) -> str:
    return " ".join((sql or "").split())


def migrations_fingerprint(migrations=None) -> str:
    """Fingerprint of the migration SET. Changes when a migration is added,
    removed or edited, which forces one full sweep and then goes fast."""
    items = MIGRATIONS if migrations is None else migrations
    # str() is the identity on a string entry and the SQL on a PyMigration.
    joined = "\n".join(_normalize(str(m)) for m in items)
    return hashlib.sha256(joined.encode()).hexdigest()[:32]


async def schema_fingerprint(db) -> str:
    """Fingerprint of the schema the database ACTUALLY has right now."""
    rows = await (await db.execute(_FINGERPRINT_SQL)).fetchall()
    joined = "\n".join("%s=%s" % (r[0], _normalize(r[1])) for r in rows)
    return hashlib.sha256(joined.encode()).hexdigest()[:32]


async def apply_migrations(db) -> dict:
    """Converge the schema. Returns a report; see the note above.

    Fast path when the recorded fingerprints both match what is really
    there. Otherwise the full idempotent sweep, unchanged from before.
    """
    await db.execute(_SCHEMA_STATE_TABLE)
    want_migrations = migrations_fingerprint()
    have_schema = await schema_fingerprint(db)
    row = await (await db.execute(
        "SELECT schema_fingerprint, migrations_fingerprint FROM schema_state WHERE id = 1"
    )).fetchone()

    if row is not None and row[0] == have_schema and row[1] == want_migrations:
        return {"path": "skipped", "ran": 0, "total": len(MIGRATIONS),
                "already_applied": 0, "failed": 0}

    ran = already = failed = 0
    for sql in MIGRATIONS:
        try:
            if isinstance(sql, PyMigration):
                await sql.run(db)
            else:
                await db.execute(sql)
            ran += 1
        except Exception as e:  # noqa: BLE001 — convergence must not die here
            if _is_already_applied(e):
                already += 1
            else:
                failed += 1
                logging.getLogger("app.database").warning(
                    "migration_failed error=%s sql=%s", e, _normalize(sql)[:120])

    # Recorded AFTER the sweep, from the schema the sweep actually produced.
    # A boot that dies before this point simply leaves no record and sweeps
    # again next time, which is the safe direction.
    now_schema = await schema_fingerprint(db)
    await db.execute(
        "INSERT INTO schema_state (id, schema_fingerprint, migrations_fingerprint, updated_at) "
        "VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
        "schema_fingerprint=excluded.schema_fingerprint, "
        "migrations_fingerprint=excluded.migrations_fingerprint, "
        "updated_at=excluded.updated_at",
        (now_schema, want_migrations, datetime.now(timezone.utc).isoformat()),
    )
    return {"path": "swept", "ran": ran, "total": len(MIGRATIONS),
            "already_applied": already, "failed": failed}


# Errors meaning "the database is already in the target state". Measured on
# prod: all 60 of the swallowed exceptions are the first one.
_ALREADY_APPLIED = ("duplicate column name", "already exists")


def _is_already_applied(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _ALREADY_APPLIED)


async def init_db(database_url: str) -> None:
    global _db_path
    _db_path = database_url.replace("sqlite+aiosqlite:///", "")
    os.makedirs(os.path.dirname(_db_path) or ".", exist_ok=True)
    # Sub-phase timing. init_db measured 15.09s of a 17.31s startup on prod
    # 2026-09-06, and the port stays shut for every second of it. The
    # top-level phase marks said init_db was the cost; these say which part
    # of it, because the last time this was reasoned about rather than
    # measured the answer was wrong.
    import time as _time
    _t = _time.monotonic()
    _log = logging.getLogger("app.database")

    # The connect itself is timed SEPARATELY and deliberately. Every phase
    # mark below sits INSIDE the `async with`, so a slow open would have
    # been invisible to all of them, and a warm run of every phase against
    # a copy of the real 190MB production database totals 0.63s while the
    # deploy measured 15.09s for the same work. Whatever the difference is,
    # it is not the statements, so the open is the first thing to rule out.
    try:
        _size_mb = round(os.path.getsize(_db_path) / 1e6, 1)
    except OSError:
        _size_mb = -1.0
    async with aiosqlite.connect(_db_path) as db:
        _now = _time.monotonic()
        _log.info("init_db_phase phase=connect seconds=%.2f db_mb=%.1f",
                  _now - _t, _size_mb)
        _t = _now
        await db.executescript(SCHEMA_SQL)
        _now = _time.monotonic()
        _log.info("init_db_phase phase=schema seconds=%.2f", _now - _t)
        _t = _now
        # Converge the schema. Fast when nothing changed, full sweep when
        # anything did. See the note above _SCHEMA_STATE_TABLE.
        report = await apply_migrations(db)
        _now = _time.monotonic()
        _log.info(
            "init_db_phase phase=migrations seconds=%.2f path=%s ran=%d "
            "already=%d failed=%d total=%d",
            _now - _t, report["path"], report["ran"], report["already_applied"],
            report["failed"], report["total"])
        _t = _now

        # Every TTL now lives in one place, windows unchanged. Each of
        # these used to be a DELETE right here and nowhere else, which
        # made real retention "N days plus however long until the next
        # deploy". Boot still sweeps, because it is the pass that catches
        # whatever expired while the process was down, before the first
        # request is served; main.py runs the same sweep hourly so the
        # windows hold between deploys. The telemetry device absorb rides
        # inside the sweep ahead of its own purge, so a device cannot
        # lose its first-seen date on either path.
        from app.services.retention import purge_expired
        await purge_expired(db)
        _now = _time.monotonic()
        _log.info("init_db_phase phase=retention_purge seconds=%.2f", _now - _t)
        _t = _now

        await db.commit()
        _log.info("init_db_phase phase=commit seconds=%.2f", _time.monotonic() - _t)


async def get_db() -> AsyncGenerator[aiosqlite.Connection, None]:
    async with aiosqlite.connect(_db_path) as db:
        db.row_factory = aiosqlite.Row
        yield db
