import asyncio
import json
import logging
import re
import sqlite3
import uuid
from datetime import datetime, timezone

import aiosqlite
from fastapi import HTTPException

from app.models.chat import ChatRequest, ChatResponse
from app.models.tier import TierDefinition
from app.models.user import UserRecord
from app.services.allocation_reset import lazy_reset_if_due

logger = logging.getLogger("ghostpour.usage_tracker")


# Bookkeeping writes after a model call (2026-10-07). The model has already
# answered and been billed when these run, so a locked database must never
# turn a good answer into a 500. That happened at 03:13:48Z: the hourly
# retention sweep held the write lock past SQLite's 5s busy timeout and
# Scott's N-400 turn was lost after Anthropic returned 200. Retry briefly;
# if the lock outlasts that, log the unrecorded cost loudly and let the turn
# through. An unrecorded row is spend a cap cannot see, so the log line
# carries the dollars to make the gap countable.
_LOCK_RETRY_DELAYS = (0.5, 1.0, 2.0)


async def _write_with_lock_retry(db: aiosqlite.Connection, sql: str, params: tuple,
                                 *, what: str, user_id: str, cost: float | None) -> bool:
    """Execute and commit one bookkeeping write. True when it landed."""
    for attempt, delay in enumerate((0.0, *_LOCK_RETRY_DELAYS)):
        if delay:
            await asyncio.sleep(delay)
        try:
            await db.execute(sql, params)
            await db.commit()
            return True
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) and "busy" not in str(e):
                raise
            logger.warning("usage_bookkeeping_locked what=%s user=%s attempt=%d",
                           what, user_id, attempt + 1)
    logger.error("usage_bookkeeping_failed what=%s user=%s cost_usd=%s: the database "
                 "stayed locked; the turn was served and this spend is NOT recorded",
                 what, user_id, cost)
    return False


# The immigration form apps: a turn carries a jurisdiction and a case id,
# and the request IP is stamped to a place (Scott, 2026-10-05). i765 joined
# 2026-10-09 with the same columns, so one dashboard panel reads both.
# Which apps those are is apps.yml `place_geo` since 2026-12-08, read per
# call through app_registry.place_geo_apps().
# Apps whose calls record the request IP's COUNTRY and nothing finer: no
# region, no city, no network key (Scott, 2026-11-26: "yes record ip country
# for shoulder surf"). It puts them on the Usage by place world map.
# From apps.yml (`country_only_geo: true`), with this same list as the
# fallback when apps.yml cannot be read.
def _country_only_apps() -> frozenset[str]:
    from app.services.app_registry import country_only_geo_apps
    return country_only_geo_apps()


COUNTRY_ONLY_APPS = _country_only_apps()
_JURISDICTION_RE = re.compile(r"^US-(?:[A-Z]{2}|unknown)$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# N-400's own case ids are 8 hex characters ("cbc80157", minted by the
# client's InterviewEngine.newCase and woven through its files and purchase
# ledger), so they are accepted beside a UUID (2026-10-06). Eight hex chars
# collide ACROSS users at scale, so anything keyed on a case must also key
# on user_id: the per-application cap and the dashboard's case count do.
_CASE_ID_RE = re.compile(_UUID_RE.pattern + r"|^[0-9a-fA-F]{8}$")


def normalize_case_id(value: object) -> str | None:
    """metadata.case_id as stored: a UUID or 8 hex characters, lowercased,
    else None."""
    return value.lower() if isinstance(value, str) and _CASE_ID_RE.match(value) else None


def _short_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    v = " ".join(value.split())
    return v[:limit] if v else None


def n400_place_columns(request: ChatRequest, app_id: str | None) -> tuple:
    """(jurisdiction, case_id, geo_country, geo_region, geo_city, form_city,
    ip_hash) for an N-400 or I-765 call, the IP country alone for a
    COUNTRY_ONLY_APPS call, all None for every other app.

    The client contract (auditor, 2026-10-05): metadata.jurisdiction
    ("US-XX" or "US-unknown"), metadata.case_id (a random UUID per
    application) and metadata.city (the applicant's city from onboarding or
    Part 4, omitted when unknown), stored as form_city. There is no form
    state: the state is jurisdiction.

    Client values are validated rather than trusted: a jurisdiction that is
    not "US-XX" or "US-unknown" and a case id that is not a UUID store NULL,
    because a dashboard grouped by a free text column fills with typos. The
    geo_* values are not the client's: the chat router stamps them from the
    request IP after discarding anything the client sent under those keys.
    """
    from app.services.app_registry import country_only_geo_apps
    if app_id in country_only_geo_apps():
        return (None, None, _short_text(request.get_meta("geo_country"), 8),
                None, None, None, None)
    from app.services.app_registry import place_geo_apps
    if app_id not in place_geo_apps():
        return (None,) * 7
    jur = request.get_meta("jurisdiction")
    jur = jur if isinstance(jur, str) and _JURISDICTION_RE.match(jur) else None
    case = request.get_meta("case_id")
    case = normalize_case_id(case)
    return (
        jur, case,
        _short_text(request.get_meta("geo_country"), 8),
        _short_text(request.get_meta("geo_region"), 80),
        _short_text(request.get_meta("geo_city"), 80),
        _short_text(request.get_meta("city"), 80),
        # The network key the per-IP allowance counts by, stamped by the chat
        # router from the connection (anonymous_budget.network_key), never
        # the client's.
        _short_text(request.get_meta("ip_key"), 64),
    )


def _normalize_scenario(value: object) -> str | None:
    """Normalize a client-sent metadata.scenario into a stored tag.

    Tech Rehearsal is scenario-driven (interview / negotiation / personal …)
    under one app_id; the client tags each call so analytics can slice
    scenarios without splitting app_id. Vocabulary is intentionally open
    (extensible), so we don't whitelist — just trim, lowercase, and cap
    length to keep the column clean. Returns None when not a usable string.
    """
    if not isinstance(value, str):
        return None
    s = value.strip().lower()[:32]
    return s or None


# metadata key -> stored length cap. Open vocabulary like `scenario`: the
# client owns the words, GP trims, lowercases and caps. A label is a short
# fixed token (letters, digits, underscore, comma for the round list);
# anything else is not a label and stores NULL, so free text sent under
# one of these keys by mistake never reaches the row.
REQUEST_LABELS = {"round_format": 160, "phase": 16, "grounding": 16, "practice_focus": 24}
_LABEL_RE = re.compile(r"^[a-z0-9_]+(?:,[a-z0-9_]+)*$")


def _normalize_label(value: object, cap: int) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip().lower().replace(" ", "")
    if not s or len(s) > cap or not _LABEL_RE.match(s):
        return None
    return s


def request_label_columns(request: ChatRequest) -> tuple:
    """(round_format, phase, grounding, practice_focus) as stored."""
    return tuple(_normalize_label(request.get_meta(key), cap)
                 for key, cap in REQUEST_LABELS.items())


def _normalize_scenario_kind(value: object) -> str | None:
    """Like _normalize_scenario but CASE-PRESERVING: scenario_kind is TR's
    camelCase ScenarioKind enum (jobInterview, payNegotiation, ...) and the
    stored value should match what prompt assembly branched on verbatim."""
    if not isinstance(value, str):
        return None
    s = value.strip()[:40]
    return s or None


class UsageTracker:
    def check_model_access(
        self,
        request: ChatRequest,
        tier: TierDefinition,
        routed: bool = False,
    ) -> None:
        """Raise 403 if provider/model/images not allowed for this tier.

        The provider and model allowlists are a BYOK guard: they gate what a
        user may explicitly pin. When ``routed`` is True the client sent
        model/provider=auto and GP's own router chose a tier-appropriate target
        (e.g. tr_research_company -> openrouter/perplexity/sonar), so those two
        allowlists do not apply — GP, not the user, picked the provider. The
        per-tier image cap below still applies in both cases.
        """
        if not routed:
            if (
                "*" not in tier.allowed_providers
                and request.provider not in tier.allowed_providers
            ):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "forbidden",
                        "message": (
                            f"Provider '{request.provider}' not available "
                            f"on {tier.display_name} tier"
                        ),
                    },
                )

            if (
                "*" not in tier.allowed_models
                and request.model not in tier.allowed_models
            ):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "model_not_allowed",
                        "message": (
                            f"Model '{request.model}' not available "
                            f"on {tier.display_name} tier"
                        ),
                    },
                )

        if request.images:
            if len(request.images) > tier.max_images_per_request:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "forbidden",
                        "message": (
                            f"Max {tier.max_images_per_request} images allowed "
                            f"on {tier.display_name} tier"
                        ),
                    },
                )

    async def check_quota(
        self,
        db: aiosqlite.Connection,
        user: UserRecord,
        tier: TierDefinition,
        promo: str | None = None,
    ) -> tuple[float, float]:
        """Read current usage state. Returns (monthly_used, overage_balance).

        `promo` set means the call is served off the allowance, so the admin
        "force exhausted" toggle does not stop it either: a real exhausted
        allowance does not, and the toggle exists to rehearse that.

        Previously raised 429 when monthly_used >= effective_limit. That path
        is gone — the budget gate (app/services/budget_gate.py) is now the
        sole authority for "you're over cap" responses, emitting the
        unified 200 + feature_state.cta envelope (or canned report on the
        meeting-report path). One wire shape, no legacy/new split.

        Still raises 429 for the simulated_exhausted testing path so the
        admin "force exhausted" toggle keeps working — that's a developer
        feature, not a real-user one, and the wire shape there doesn't
        need to match the production envelope.
        """
        # Determine effective limit (trial cap overrides monthly limit)
        effective_limit = tier.monthly_cost_limit_usd
        if user.is_trial and tier.trial_cost_limit_usd is not None:
            effective_limit = tier.trial_cost_limit_usd

        if effective_limit == -1:
            return 0.0, 0.0  # Unlimited (admin)

        # Lazy reset on first read past allocation_resets_at. Catches Free
        # users (no Apple webhook path), missed/delayed DID_RENEW
        # notifications, and the historical case where same-tier renewals
        # never reset. Atomic via WHERE-guarded UPDATE — racing requests
        # don't double-reset. No-op when not yet due.
        await lazy_reset_if_due(db, user.id)

        # Simulation: force allocation exhausted (admin testing toggle).
        # Kept on the 429 path because it's a synthetic dev affordance — the
        # production block path is the budget gate.
        if user.simulated_exhausted and not promo:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "allocation_exhausted",
                    "message": (
                        f"Monthly allocation exhausted "
                        f"(${effective_limit:.2f}/${effective_limit:.2f}). "
                        f"Simulated by admin toggle."
                    ),
                    "details": {
                        "monthly_used": effective_limit,
                        "monthly_limit": effective_limit,
                        "overage_balance": 0.0,
                        "fallback": "on_device",
                        "simulated": True,
                    },
                },
            )

        # Read user's allocation state. Do NOT raise on over-cap — the
        # budget gate handles that case with the new envelope.
        cursor = await db.execute(
            "SELECT monthly_used_usd FROM users WHERE id = ?",
            (user.id,),
        )
        row = await cursor.fetchone()
        monthly_used = float(row["monthly_used_usd"] or 0) if row else 0.0

        return monthly_used, 0.0

    async def record_cost(
        self,
        db: aiosqlite.Connection,
        user_id: str,
        cost: float,
        tier: TierDefinition,
        user: UserRecord | None = None,
        app_id: str | None = None,
        promo: str | None = None,
    ) -> None:
        """Deduct cost from the ACCOUNT allowance, unless this app meters itself
        or the call was served under a promo.

        `users.monthly_used_usd` is one row per account and every app under
        this developer team shares it, because SIWA issues subject ids per
        team. Until 2026-09-01 this method took no app argument at all, one
        line above a `log_usage` call that did, so a Tech Rehearsal or N-400
        call drew down the user's SHOULDERSURF tier allowance. An app that
        carries its own enforced cap is now skipped here and metered against
        its own `usage_log` rows instead. See app/services/app_budget.py for
        why leaving the shared meter requires having a cap first.

        Callers MUST pass app_id. It defaults to None so an unaudited caller
        keeps today's behaviour (charge the shared row) rather than silently
        becoming free, but None is a fallthrough, not an intention.
        """
        effective_limit = tier.monthly_cost_limit_usd
        if user and user.is_trial and tier.trial_cost_limit_usd is not None:
            effective_limit = tier.trial_cost_limit_usd

        if effective_limit == -1 or cost <= 0:
            return

        # A promo call (SS compare_summary) is free to the user. Its cost is
        # still logged in usage_log, on a row whose promo column is set; it
        # just never reaches the meter. See app/services/allowance.py.
        from app.services.allowance import counts_toward_allowance
        if not counts_toward_allowance(promo):
            logger.info("record_cost_skipped_promo promo=%s user=%s cost=%.6f",
                        promo, user_id, cost)
            return

        from app.routers.config import load_apps
        from app.services.app_budget import meters_on_its_own

        if meters_on_its_own(load_apps(), app_id):
            logger.debug(
                "record_cost_skipped_account_row app=%s cost=%.6f "
                "(app carries its own cap)", app_id, cost,
            )
            return

        await _write_with_lock_retry(
            db, "UPDATE users SET monthly_used_usd = monthly_used_usd + ? WHERE id = ?",
            (cost, user_id), what="record_cost", user_id=user_id, cost=cost)

    async def log_usage(
        self,
        db: aiosqlite.Connection,
        user_id: str,
        request: ChatRequest,
        response: ChatResponse | None,
        response_time_ms: int,
        status: str = "success",
        error_msg: str | None = None,
        app_id: str | None = None,
        ttft_ms: int | None = None,
        promo: str | None = None,
    ) -> None:
        # `ttft_ms` is time to first token, integer milliseconds, passed
        # ONLY by the token-streaming path in the chat router, which is the
        # one place a first token can be observed. Every other caller
        # leaves it None and the row stores NULL. NULL means "not
        # measurable on this call", never "fast": a non-streaming call
        # returns its whole body at once and has no first token to time,
        # and approximating it from response_time_ms would put a made-up
        # number next to the real ones with nothing to tell them apart.
        # Build metadata from usage + cost dicts + raw request/response
        metadata: dict = {}
        if response and response.usage:
            metadata["usage"] = response.usage
            # A provider answered and reported usage, so this turn cost
            # money. That fact decides whether a FAILURE later in the same
            # request is worth storing for replay; see chat_turns.
            # Set here rather than in the adapter because this is the one
            # place every lane funnels through with a real response in hand.
            from app.services.chat_turns import mark_upstream_billed
            mark_upstream_billed()
        if response and response.cost:
            metadata["cost"] = response.cost
        if response and response.raw_request_json:
            metadata["raw_request"] = response.raw_request_json
        if response and response.raw_response_json:
            metadata["raw_response"] = response.raw_response_json
        # Documents passthrough (#359): count + raw byte total, set by
        # app/services/documents.py regardless of which path each file took.
        if request.get_meta("document_count"):
            metadata["documents"] = {
                "count": request.get_meta("document_count"),
                "raw_bytes": request.get_meta("document_bytes"),
                # How many went as extracted text, and how many of those
                # because a live call was over its budget: a downgrade the
                # user cannot see has to be countable here.
                "extracted": request.get_meta("document_extracted"),
                "over_live_budget": request.get_meta("document_over_live_budget"),
            }
        # Meeting translations (2026-08-24): the allowlist lesson below
        # applies — name the keys or lose the dimension.
        if request.get_meta("translation_segments"):
            metadata["translation"] = {
                "artifact": request.get_meta("translation_artifact"),
                "segments": request.get_meta("translation_segments"),
                "source": request.get_meta("translation_source"),
                "target": request.get_meta("translation_target"),
            }
        # Document generation (phase 2a): staged artifact count + bytes.
        if request.get_meta("generated_count"):
            metadata["generated"] = {
                "count": request.get_meta("generated_count"),
                "bytes": request.get_meta("generated_bytes"),
            }
        # Which contract built the artifact. This metadata bag is an
        # allowlist, so a key the chat router sets is NOT persisted
        # unless it is named here — the router stamped `artifact_type`
        # from the day the lane shipped and it reached the database
        # never. Confirmed on the first real build (2026-08-16): the row
        # carries call_type=artifact_generation and no artifact type at
        # all. That dimension is the entire answer to which artifacts
        # people actually generate, and per Scott's own ruling the usage
        # is the ONLY valid source for it, so losing it silently costs
        # the question rather than a field.
        if request.get_meta("artifact_type"):
            metadata["artifact_type"] = request.get_meta("artifact_type")
        # Request correlation: the X-Request-ID response-header value (minted
        # by the logging middleware, stamped into the meta bag by the chat
        # handler) — makes partner-quoted ids a one-line usage_log query.
        if request.get_meta("request_id"):
            metadata["request_id"] = request.get_meta("request_id")
        # Report locale evidence (2026-08-25): which locale the language
        # directive was built from and what the client stated, so a
        # wrong-language report is one query, not an edge-log dig. Named
        # here for the same allowlist reason as artifact_type.
        if request.call_type == "report":
            metadata["report"] = {
                "locale": request.get_meta("report_locale"),
                "transcript_language": request.get_meta("transcript_language"),
            }

        metadata_json = json.dumps(metadata, ensure_ascii=False) if metadata else None
        # The two counts the admin users list sums, as plain columns so the
        # list never has to json_extract them out of the raw_request blob
        # (2026-11-01; idx_usage_user_rollup in database.py). Same values
        # metadata carries; 0 when the key is absent, NULL only when there
        # is no metadata at all, matching the one-time backfill.
        generated_count = documents_count = None
        if metadata_json is not None:
            generated_count = (metadata.get("generated") or {}).get("count") or 0
            documents_count = (metadata.get("documents") or {}).get("count") or 0

        # Extract estimated cost
        estimated_cost = None
        if response and response.cost:
            estimated_cost = response.cost.get("total_cost")

        # Extract cached tokens from usage metadata
        cached_tokens = None
        if response and response.usage:
            u = response.usage
            cached_tokens = (
                u.get("prompt_tokens_details.cached_tokens")  # OpenAI
                or u.get("cache_read_input_tokens")  # Anthropic
                or u.get("cachedContentTokenCount")  # Gemini
            )
            if cached_tokens is not None:
                cached_tokens = int(cached_tokens)

        if not await _write_with_lock_retry(
            db,
            """INSERT INTO usage_log
               (id, user_id, provider, model, input_tokens, output_tokens,
                estimated_cost_usd, request_timestamp, response_time_ms,
                status, error_message, call_type, prompt_mode,
                image_count, session_duration_sec, cached_tokens, meeting_id, metadata, app_id, scenario, scenario_kind,
                ttft_ms, jurisdiction, case_id, geo_country, geo_region, geo_city,
                form_city, ip_hash, generated_count, documents_count, promo,
                round_format, phase, grounding, practice_focus)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                       ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()),
                user_id,
                request.provider,
                request.model,
                response.input_tokens if response else None,
                response.output_tokens if response else None,
                estimated_cost,
                datetime.now(timezone.utc).isoformat(),
                response_time_ms,
                status,
                error_msg,
                request.get_meta("call_type"),
                request.get_meta("prompt_mode"),
                request.get_meta("image_count") or (len(request.images) if request.images else 0),
                request.get_meta("session_duration_sec"),
                cached_tokens,
                request.get_meta("meeting_id"),
                metadata_json,
                app_id,
                _normalize_scenario(request.get_meta("scenario")),
                _normalize_scenario_kind(request.get_meta("scenario_kind")),
                int(ttft_ms) if ttft_ms is not None else None,
                *n400_place_columns(request, app_id),
                generated_count,
                documents_count,
                # Server-stamped by the chat route only when a promo was
                # HONORED (promo_metering.APPLIED_META_KEY). NULL otherwise,
                # which is what keeps the row inside the allowance sums.
                promo or request.get_meta("promo_applied"),
                *request_label_columns(request),
            ),
            what="log_usage", user_id=user_id, cost=estimated_cost,
        ):
            return

        # Whale alert: every cost path funnels through this insert, so
        # this is the one chokepoint. Best-effort by contract, and AFTER
        # the request: awaited here it sat between the model's last token
        # and the streamed envelope, six seconds cold on the N-400 QA
        # account (2026-09-22, see cost_alerts).
        if estimated_cost:
            from app.services.cost_alerts import check_whale_later
            check_whale_later(user_id, estimated_cost)

    async def record_and_log(
        self,
        db: aiosqlite.Connection,
        *,
        user: UserRecord,
        tier: TierDefinition,
        app_id: str | None,
        request: ChatRequest,
        response: ChatResponse | None,
        elapsed_ms: int,
        pricing,
        status: str = "success",
        promo: str | None = None,
    ) -> None:
        """Cost + meter a single LLM call in one shot: compute cost from the
        pricing table, deduct it from the user's allocation, and write the
        usage_log row.

        Mirrors the inline cost/record/log sequence the chat and report handlers
        run for their primary call. Used for sub-calls that would otherwise go
        unmetered — e.g. the captions_cleanup pass that runs before analysis and
        report generation (see app.services.transcript_cleanup), which spends
        real tokens on a second model but never surfaced in the Query Log, cost
        totals, or budget before this.
        """
        request_cost = 0.0
        if response and getattr(pricing, "is_loaded", False):
            cost = pricing.calculate_cost(
                provider=request.provider,
                model=request.model,
                usage=response.usage,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
            )
            response.cost = cost
            request_cost = cost.get("total_cost", 0.0)
        # `promo`: a sub-call made for a promo call (the title or captions
        # cleanup on SS's compare_summary) is free to the user like its parent.
        await self.record_cost(db, user.id, request_cost, tier, user=user,
                               app_id=app_id, promo=promo)
        await self.log_usage(
            db, user.id, request, response, elapsed_ms, status=status, app_id=app_id,
            promo=promo,
        )
