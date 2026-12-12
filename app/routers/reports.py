"""Meeting report generation and retrieval.

POST /v1/meetings/{meeting_id}/report — generate a new report (LLM call, charges allocation)
GET  /v1/meetings/{meeting_id}/report — retrieve cached report (no LLM, free)

Reports are cached for 30 days for recovery (e.g., timeout during generation).
SS should persist the report locally once received — GP is not long-term storage.
"""

import json
import logging
import uuid
from datetime import datetime, timezone

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.database import get_db
from app.dependencies import get_current_user
from app.models.chat import ChatRequest
from app.models.user import UserRecord
from app.services.ai_tier import tier_to_ai_tier
from app.services.post_session import report_floor_seconds
from app.services.meeting_report import (
    build_report_prompt,
    format_duration,
    gather_meeting_data,
    derive_sentiment_fields,
    format_meeting_date,
    format_meeting_time,
    normalize_category_also,
    render_report_html,
)
from app.services.transcript_cleanup import (
    clean_transcript as run_transcript_cleanup,
    should_clean as should_clean_transcript,
)

logger = logging.getLogger("ghostpour.reports")

router = APIRouter()


class ReportRequest(BaseModel):
    duration_seconds: int
    project: str | None = None
    attendees: list[str] | None = None
    tag_taxonomy: list[str] | None = None  # Custom tags; defaults to built-in 8
    meeting_start_iso: str | None = None  # ISO 8601 with timezone, e.g. "2026-04-14T13:01:00-05:00"
    timezone_abbr: str | None = None  # e.g. "CST", "EST", "IST" — from device locale
    # The language the meeting was SPOKEN in (BCP-47), from the client's
    # language picker. When present it wins over Accept-Language for the
    # report's locale directive: the device locale says what the UI is
    # in, not what the people in the room spoke (2026-08-21). Named
    # transcript_language, not language, because `language` on capture
    # already means the device language.
    transcript_language: str | None = None
    # The model the user had selected when this report was asked for
    # ("ssai" | "apple_cloud" | "on_device" | "byok", ProjectChat's
    # vocabulary). It never changes which model writes the report; it picks
    # the free-tier count (report_limits). Missing means ssai, so builds
    # that predate it keep today's behaviour.
    selected_model: str | None = None
    # The language the client wants the report WRITTEN in (BCP-47). SS sends
    # it from build 2026-09-10 on every per-rendition regeneration, alongside
    # transcript_language. Wins over transcript_language and Accept-Language;
    # absent means the older resolution. ⚠ Without this field pydantic
    # silently drops the key, and the echoed report_language is GP's RESOLVED
    # value, so a client comparing echo to request sees a mismatch on every
    # cross-language regeneration.
    report_language: str | None = None
    # Source of the raw transcript: "ocr_captions" (OCR'd on-screen captions),
    # "speech_to_text" (microphone STT), or "mixed" (both contributed ≥20%).
    # Drives whether a server-side cleanup pass runs before report generation;
    # see app.services.transcript_cleanup. Absent for legacy clients.
    transcript_source: str | None = None
    # Async generation (SS + GP, 2026-10-01). `"async": true` answers 202 and
    # GP finishes the report server side whatever the client does; the client
    # polls GET. A 93 minute meeting lost its report because the iPad was
    # suspended with the POST in flight (client timeout 90 s, iOS lease about
    # 18 s after backgrounding). Absent or false keeps the synchronous 200,
    # so frozen builds are untouched. `async` is a Python keyword, hence the
    # alias.
    async_: bool = Field(False, alias="async")

    model_config = ConfigDict(populate_by_name=True)


# Output ceiling for the report call. 4096 cut reports off: Scott's 04:59Z
# report on 2026-10-01 stopped at exactly 4096 with finish_reason
# max_tokens, and truncated JSON is a report_parse_error with nothing
# cached. A ceiling is not a target, the model stops when the JSON is done.
# 8192 keeps a worst case (about 70 tokens/s on Sonnet 4.6, no thinking)
# inside the 180 s provider HTTP timeout.
_REPORT_MAX_TOKENS = 8192

# Server-controlled per-tier report model. Clients do not pick.
# Pro gets Advanced AI (Sonnet) per the tier promise; everyone else
# gets Standard AI (Haiku) which matches the "Standard AI" feature
# bullet for Plus and the breakeven margin math in tiers.yml.
_REPORT_MODEL_BY_TIER = {
    "free": "claude-haiku-4-5-20251001",
    "plus": "claude-haiku-4-5-20251001",
    # Sonnet 5 since 2026-12-11 (Scott, after an 8-call A/B on four real
    # reports: about twice as fast, about 25% cheaper, accuracy even, and it
    # kept the health rule that 4.6 broke). Thinking is off on this lane.
    "pro": "claude-sonnet-5",
    "admin": "claude-sonnet-5",
}


@router.post("/meetings/{meeting_id}/report")
async def generate_report(
    meeting_id: str,
    body: ReportRequest,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Generate a shareable HTML meeting report.

    Gathers all data GP has for this meeting (transcript, queries, summaries,
    analysis), runs one LLM call to produce structured JSON, and renders it
    into HTML.
    """
    provider_router = request.app.state.provider_router
    pricing = request.app.state.pricing
    usage_tracker = request.app.state.usage_tracker
    rate_limiter = request.app.state.rate_limiter
    tier_config = request.app.state.tier_config

    tier = tier_config.tiers.get(user.effective_tier)
    if not tier:
        raise HTTPException(status_code=500, detail="Unknown tier")

    # Report WRITE build floor (Scott via CQ, 2026-08-26). Build 335 regenerated
    # a Spanish meeting's report in English (it predates transcript_language)
    # and sync overwrote the Spanish one. A build below the served floor cannot
    # generate or overwrite a report; it can still read one and chat. 412 with
    # a named code, never a silent 200. Fail open when no floor is configured
    # for this app or the build cannot be read at all.
    from app.routers.config import load_apps
    from app.services import version_gate
    _min_build = version_gate.report_write_floor(
        getattr(request.app.state, "app_versions", {}) or {}, load_apps(),
        getattr(request.state, "app_id", None))
    if _min_build is not None:
        _have = version_gate.build_number(
            request.headers.get("X-App-Build"), request.headers.get("User-Agent"),
            version_gate.user_agent_app_name(
                getattr(request.app.state, "app_versions", {}) or {}, load_apps(),
                getattr(request.state, "app_id", None)))
        if _have is not None and _have < _min_build:
            logger.info("report_build_floor refused app_build=%s min_build=%s user=%s meeting=%s",
                        _have, _min_build, user.id, meeting_id)
            raise HTTPException(status_code=412,
                                detail=version_gate.report_write_refusal(_min_build, _have))

    # Below the floor a session is a mis-tap, not a meeting, and a report
    # built from nine seconds of audio is nonsense rather than a thin report.
    # The client is served this same number and hides the affordance; this is
    # the server half, so a client bug cannot spend a user's allocation on it.
    # Read live from config on every request: moving the number in the
    # dashboard moves enforcement with it, no deploy. Checked before the rate
    # limiter and the quota because it is a fact about the request, not a
    # decision about resources.
    _floor = report_floor_seconds(
        request.app.state.remote_configs,
        getattr(request.state, "app_id", None),
    )
    if _floor and body.duration_seconds < _floor:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "meeting_too_short",
                "message": f"A report needs at least {_floor} seconds of "
                           f"meeting. This one was {body.duration_seconds}.",
                "details": {"duration_seconds": body.duration_seconds,
                            "minimum_seconds": _floor},
            },
        )

    # Enforce rate limit and monthly allocation BEFORE expensive work.
    # Without these, an exhausted user could keep generating reports and
    # GP would eat the cost (cost is recorded post-call).
    allowed, retry_after = rate_limiter.check(user.id, tier.requests_per_minute)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "rate_limited",
                "message": f"Rate limit exceeded. Try again in {retry_after} seconds.",
                "details": {"retry_after": retry_after},
            },
        )
    await usage_tracker.check_quota(db, user, tier)

    # 1. Gather meeting data
    meeting_data = await gather_meeting_data(db, user.id, meeting_id)

    # Keep this 404 fast (SS, 2026-08-15). The client answers it by
    # uploading the whole transcript, so any time we spend here comes
    # straight out of their upload budget on a call that already runs
    # long. It raises before any model call or quota path, off a single
    # indexed read; keep it that way.
    if not meeting_data["transcript"] and not meeting_data["summary"]:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "no_meeting_data",
                "message": f"No transcript or summary found for meeting {meeting_id}. "
                           "Ensure capture-transcript was called with this meeting_id.",
                # ADDITIVE, and dark until the client opts in. Nothing
                # server-side depends on these; a client that ignores
                # them behaves exactly as it did before, which is why
                # this is not a synchronized deploy.
                #
                # The point is to stop the client shipping a transcript
                # on EVERY regenerate to insure a rare case. Measured
                # 2026-08-15: all 72 reports we have ever built were
                # built within 7 hours of capture, and 61% of stored
                # transcripts never produced a report at all. So the
                # normal path should send nothing and the exception
                # should be asked for.
                #
                # "Recoverable" is a statement about OUR side only: we
                # can finish this if the transcript arrives. Whether it
                # still exists on the device is the client's to know.
                "recoverable": True,
                "recovery_action": "capture_transcript",
                # report-404-replay, NOT a new name. SS shipped this
                # exact case in May 2026 under that value, and a second
                # label for the same event would split it across two
                # names in the logs, which is the opposite of what the
                # header is for. Shared enum with entity-repair-replay;
                # an unrecognised value is opaque and logged, never
                # rejected, so a new source does not wait on a deploy.
                "recovery_source": "report-404-replay",
            },
        )

    # Free-tier report counts (report_limits). Before either path, so an
    # async report is refused the same way, and after the 404 so a meeting
    # with nothing to report on is never answered with a quota card.
    from app.services import report_limits
    _quota = await report_limits.refusal(
        db, user, meeting_id, body.selected_model, request.app.state.remote_configs)
    if _quota:
        logger.info("report_quota_reached user=%s meeting=%s bucket=%s used=%d limit=%d",
                    user.id, meeting_id, _quota["bucket"], _quota["used"], _quota["limit"])
        from app.services.allowance import effective_monthly_limit
        _row = await (await db.execute(
            "SELECT monthly_used_usd FROM users WHERE id = ?", (user.id,))).fetchone()
        return await _build_canned_report_response(
            request, db, user, meeting_id, body,
            effective_limit_usd=effective_monthly_limit(user, tier),
            monthly_used_usd=float(_row["monthly_used_usd"] or 0) if _row else 0.0,
            locale=_quota_locale(request, body),
            quota=_quota,
        )

    if body.async_:
        return await _start_async(meeting_id, body, request, user, tier, meeting_data)

    payload = await _generate(meeting_id, body, request, user, tier, db, meeting_data)
    # A synchronous success supersedes any failed async attempt before it.
    await _clear_job(db, user.id, meeting_id)
    return payload


async def _generate(meeting_id, body, request, user, tier, db, meeting_data):
    """Everything after the cheap checks: cleanup, prompt, gates, the model
    call, render and cache. Shared by the synchronous route and the async
    job, so the two cannot drift. Raises HTTPException exactly as before."""
    provider_router = request.app.state.provider_router
    pricing = request.app.state.pricing
    usage_tracker = request.app.state.usage_tracker

    # 1.5. Transcript cleanup. When iOS signals the transcript came from a
    # known cleanable source (today: "ocr_captions") and the feature flag is
    # on, run an LLM cleanup pass over the raw transcript before report
    # generation. The cleaned text replaces meeting_data["transcript"] for
    # downstream prompt building AND gets persisted to
    # meeting_reports.cleaned_transcript so cached GETs return it. Failures
    # are silent: we fall back to raw and omit the response field.
    from app.routers.config import _parse_accept_language
    from app.services.language_directive import resolve_report_locale
    locale = resolve_report_locale(
        body.transcript_language, request.headers.get("Accept-Language"),
        requested_language=body.report_language)
    cleaned_transcript = None
    settings = request.app.state.settings
    # Cleanup is gated purely on the source the client REPORTS — we do not infer
    # one. SS (build 625+) sends transcript_source on the analysis path
    # (speech_to_text / ocr_captions / mixed), and only ocr_captions is cleanable.
    # A null source (older build or a re-analysis path) is left alone rather than
    # assumed to be OCR: guessing ocr_captions would wrongly run OCR cleanup over
    # an audio transcript. App reports the source, GP decides cleanup from it.
    _src = body.transcript_source
    if meeting_data.get("transcript") and should_clean_transcript(
        _src, settings.captions_cleanup_enabled
    ):
        cleaned_transcript = await run_transcript_cleanup(
            provider_router,
            meeting_data["transcript"],
            request.app.state.remote_configs,
            _src,
            locale=locale,
            meeting_id=meeting_id,
            # Meter the cleanup as its own usage_log row + cost (see chat.py).
            on_subcall=lambda creq, cresp, cms: usage_tracker.record_and_log(
                db, user=user, tier=tier,
                app_id=getattr(request.state, "app_id", "unknown"),
                request=creq, response=cresp, elapsed_ms=cms, pricing=pricing,
            ),
        )
        if cleaned_transcript:
            meeting_data = dict(meeting_data, transcript=cleaned_transcript)
            # Persist the cleaned transcript canonically beside the raw one, so
            # the served transcript can be the cleaned version and the
            # original-vs-cleaned view has it. Raw stays in `transcript`.
            try:
                from datetime import datetime, timezone
                await db.execute(
                    "UPDATE meeting_transcripts SET cleaned_transcript = ?, cleaned_at = ? WHERE meeting_id = ?",
                    (cleaned_transcript, datetime.now(timezone.utc).isoformat(), meeting_id),
                )
                await db.commit()
            except Exception:
                logger.exception("failed to persist cleaned transcript meeting=%s", meeting_id)

    # 2. Build LLM prompt — localize narrative content from Accept-Language.
    # Wire enums (stoplight color, emoji_label, severity, etc.) stay English
    # so iOS keying continues to work; only display text gets translated.
    # The meeting's own date, for resolving "Friday" and "end of the month".
    # Same source as the masthead below; today when the client sent none.
    # Aliased: the cleanup block above imports datetime inside this function,
    # which makes the bare name local and unbound here when cleanup is skipped.
    from datetime import datetime as _dt, timezone as _tz
    try:
        _prompt_dt = _dt.fromisoformat(body.meeting_start_iso or "")
    except (ValueError, TypeError):
        _prompt_dt = _dt.now(_tz.utc)
    system_prompt, user_message = build_report_prompt(
        meeting_data,
        attendees=body.attendees,
        tag_taxonomy=body.tag_taxonomy,
        locale=locale,
        meeting_date=f"{_prompt_dt:%A} {_prompt_dt:%Y-%m-%d}",
    )

    # 3. Select model — server-controlled per tier. Clients do not pick.
    report_model = _REPORT_MODEL_BY_TIER.get(
        user.effective_tier, "claude-haiku-4-5-20251001"
    )
    report_provider = "anthropic"

    # 3.4. Tech Rehearsal per-app budget pre-gate (mirrors chat 5.6b; TR
    # field ask 2026-07-13). Spend already RECORDS correctly on this route;
    # this closes the pre-block gap. Shape per TR's client contract: 429
    # with code allocation_exhausted routes to their upgrade flow.
    app_id_for_gate = getattr(request.state, "app_id", "unknown")
    _tr_gate_on = False  # True: TR's own gate ran, so the SS allowance gate below steps aside
    # Any app whose apps.yml budget is entitlement-shaped, not TR by name
    # (2026-12-08), the same rule as chat's gate.
    from app.routers.config import load_apps as _load_apps_gate
    from app.services import tr_budget as _tr_budget_gate
    if _tr_budget_gate.is_entitlement_app(_load_apps_gate(), app_id_for_gate):
        from app.routers.config import load_apps
        from app.services import tr_budget
        _tr_cfg = tr_budget.tr_budget_config(load_apps(), app_id_for_gate)
        if _tr_cfg and _tr_cfg.get("enabled"):
            _tr_gate_on = True
            # The plan is the server-side row; X-TR-Entitlement is ignored.
            from app.services import app_entitlements
            _tr_plan = await app_entitlements.plan_for(db, user, app_id_for_gate)
            if _tr_plan == app_entitlements.NONE:
                _plan_cta = app_entitlements.plan_required_cta(
                    request.app.state.remote_configs, app_id_for_gate)
                raise HTTPException(status_code=429, detail={
                    "code": app_entitlements.plan_required_code(app_id_for_gate),
                    "message": (_plan_cta.get("text") or {}).get("en", ""),
                    "cta": _plan_cta,
                })
            _tr_block, _tr_info = await tr_budget.would_exceed_tr_budget(
                db, user.id, _tr_plan,
                None, _tr_cfg,  # no marginal estimate: already-over check only
                app_id_for_gate,
            )
            if _tr_block:
                logger.info("tr_budget_block report user=%s spent=%.4f cap=%.2f",
                            user.id, _tr_info["spent"], _tr_info["cap"])
                # Same served copy as /v1/chat, so a user who hits the wall
                # generating a report and a user who hits it mid-question read
                # the same sentence. "Monthly allowance reached." was ours and
                # it was thin: it says what happened and not when it ends.
                _tr_cta = tr_budget.exhausted_copy(
                    request.app.state.remote_configs, _tr_info["entitlement"],
                    app_id_for_gate)
                raise HTTPException(status_code=429, detail={
                    "code": "allocation_exhausted",
                    "message": _tr_cta["text"],
                    "resets_at": tr_budget.month_reset_iso(),
                    "cta": _tr_cta,
                })

    # 3.5. Pre-call budget gate. If running this report would push the
    # user past their effective_limit + overage tolerance, return the
    # canned/sample report verbatim and persist it with
    # report_status='placeholder_budget_blocked'. No LLM call.
    from app.services.allowance import effective_monthly_limit
    effective_limit = effective_monthly_limit(user, tier)

    if effective_limit != -1 and not _tr_gate_on:
        from app.services.budget_gate import (
            dollars_to_credits,
            estimate_call_cost_usd,
            estimate_input_tokens,
            would_exceed_budget,
        )
        cursor = await db.execute(
            "SELECT monthly_used_usd FROM users WHERE id = ?",
            (user.id,),
        )
        row = await cursor.fetchone()
        monthly_used = float(row["monthly_used_usd"] or 0) if row else 0.0

        already_exhausted = monthly_used >= effective_limit
        would_exceed = False
        if not already_exhausted and pricing.is_loaded:
            prompt_tokens = estimate_input_tokens(system_prompt + user_message)
            estimated_cost = estimate_call_cost_usd(
                pricing,
                provider=report_provider,
                model=report_model,
                input_tokens=prompt_tokens,
                max_output_tokens=_REPORT_MAX_TOKENS,
            )
            if estimated_cost is not None:
                would_exceed = would_exceed_budget(
                    monthly_used_usd=monthly_used,
                    estimated_cost_usd=estimated_cost,
                    effective_limit_usd=effective_limit,
                )
        if already_exhausted or would_exceed:
            return await _build_canned_report_response(
                request, db, user, meeting_id, body,
                effective_limit_usd=effective_limit,
                monthly_used_usd=monthly_used,
                locale=locale,
            )

    # Locale evidence (2026-08-25). A Spanish meeting's report came back
    # English because a regeneration from an old build stated no
    # transcript_language and carried an English Accept-Language. Finding
    # that took the edge log: nothing GP stored said which locale the
    # directive was built from, or whether the client stated one. Now every
    # report row carries both, raw as sent (usage_tracker names the keys).
    chat_request = ChatRequest(
        provider=report_provider,
        model=report_model,
        system_prompt=system_prompt,
        user_content=user_message,
        max_tokens=_REPORT_MAX_TOKENS,
        # request-id correlation (#380 extended): partners quote the
        # X-Request-ID header; the chat route stamps it, this route didn't —
        # TR's determinism-fixture ids couldn't match their own rows.
        metadata={"request_id": getattr(request.state, "request_id", None),
                  "report_locale": locale,
                  "transcript_language": body.transcript_language},
        # Pinned low (TR field report 2026-07-12): back-to-back
        # regenerations of the same conversation flipped the stoplight
        # red -> yellow with no input change. Same rule as parse, match,
        # and the judges: rerunning the same conversation must not change
        # the verdict.
        temperature=0.2,
        # Sonnet 5 thinks by default and shares max_tokens with the reply;
        # the report is one structured pass, so thinking is off. (The
        # adapter drops temperature where the model rejects it.)
        thinking="disabled",
        call_type="report",
        prompt_mode="MeetingReport",
        meeting_id=meeting_id,
    )

    import time
    start = time.monotonic()
    try:
        from app.services.anthropic_or_fallback import route_with_fallback as _route_fb
        response = await _route_fb(provider_router, chat_request, db)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Report LLM call failed for meeting %s: %s", meeting_id, e)
        raise HTTPException(status_code=502, detail={
            "code": "provider_error",
            "message": f"Report generation failed: {e}",
        })

    elapsed_ms = int((time.monotonic() - start) * 1000)

    # 4. Calculate cost and log usage
    request_cost = 0.0
    if pricing.is_loaded:
        cost = pricing.calculate_cost(
            provider=report_provider,
            model=report_model,
            usage=response.usage,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
        )
        response.cost = cost
        request_cost = cost.get("total_cost", 0.0)

    await usage_tracker.record_cost(
        db, user.id, request_cost, tier, user=user,
        app_id=getattr(request.state, "app_id", "unknown"),
    )
    await usage_tracker.log_usage(
        db, user.id, chat_request, response, elapsed_ms,
        app_id=getattr(request.state, "app_id", "unknown"),
    )

    # 5. Parse the LLM response as JSON and render
    # Wrapped in try/except to log the actual error — unhandled exceptions here
    # result in bare "Internal Server Error" with no request_id.
    try:
        return await _build_report_response(
            response, body, db, user, report_model, request_cost, elapsed_ms, meeting_id,
            request=request, locale=locale, cleaned_transcript=cleaned_transcript,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Report post-processing failed for meeting %s: %s", meeting_id, e, exc_info=True)
        raise HTTPException(status_code=502, detail={
            "code": "report_render_error",
            "message": f"Report generated but post-processing failed: {e}",
        })


async def _build_report_response(response, body, db, user, report_model, request_cost, elapsed_ms, meeting_id, *, request=None, locale=None, cleaned_transcript: str | None = None):
    report_text = response.text.strip()
    # Strip markdown fencing if the model added it despite instructions
    if report_text.startswith("```"):
        report_text = report_text.split("\n", 1)[1] if "\n" in report_text else report_text[3:]
        if report_text.endswith("```"):
            report_text = report_text[:-3]
        report_text = report_text.strip()

    try:
        report_json = json.loads(report_text)
    except json.JSONDecodeError as e:
        logger.error("Report JSON parse failed for meeting %s: %s\nRaw: %s", meeting_id, e, report_text[:500])
        raise HTTPException(status_code=502, detail={
            "code": "report_parse_error",
            "message": "The LLM returned invalid JSON for the report. Please try again.",
        })

    # Derive emoji_label and emoji from the model's chosen sentiment
    # category. Once, here, before the report is stored and returned: the
    # only consumer is the client, the email renders neither field, and
    # the re-render route takes client supplied JSON so it needs nothing.
    report_json = derive_sentiment_fields(report_json)
    report_json = normalize_category_also(report_json)

    # 6. Render HTML — use meeting start time if provided, else fall back to now
    if body.meeting_start_iso:
        try:
            meeting_dt = datetime.fromisoformat(body.meeting_start_iso)
        except (ValueError, TypeError):
            meeting_dt = datetime.now(timezone.utc)
    else:
        meeting_dt = datetime.now(timezone.utc)

    # Format timezone — prefer explicit abbreviation from client (CST, EST, IST),
    # fall back to UTC offset if not provided
    tz_label = ""
    if body.timezone_abbr:
        tz_label = f" {body.timezone_abbr}"
    elif meeting_dt.tzinfo and meeting_dt.utcoffset() is not None:
        offset = meeting_dt.utcoffset()
        total_seconds = int(offset.total_seconds())
        hours, remainder = divmod(abs(total_seconds), 3600)
        sign = "+" if total_seconds >= 0 else "-"
        tz_label = f" UTC{sign}{hours}"
        if remainder:
            tz_label += f":{remainder // 60:02d}"

    metadata = {
        "meeting_date": format_meeting_date(meeting_dt, locale),
        "meeting_time": format_meeting_time(meeting_dt, locale) + tz_label,
        "meeting_duration": format_duration(body.duration_seconds),
        "project_name": body.project or "",
    }

    report_html = render_report_html(
        report_json,
        metadata,
        remote_configs=request.app.state.remote_configs,
        locale=locale,
    )

    # 7. Cache the report for recovery (30-day retention, purged on startup)
    report_json_str = json.dumps(report_json, ensure_ascii=False)
    ai_tier = tier_to_ai_tier(user.effective_tier)
    # Real (LLM-generated) report — report_status NULL signals "not a placeholder",
    # is_editable=1 lets iOS open the editor. Canned/budget-blocked reports take
    # a different persistence path (see budget-gate handler) and set both flags.
    await db.execute(
        """INSERT OR REPLACE INTO meeting_reports
           (id, user_id, meeting_id, report_json, report_html,
            model, ai_tier, input_tokens, output_tokens, cost_usd,
            generation_ms, created_at, report_status, is_editable,
            cleaned_transcript, report_language, transcript_language)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(uuid.uuid4()),
            user.id,
            meeting_id,
            report_json_str,
            report_html,
            report_model,
            ai_tier,
            response.input_tokens,
            response.output_tokens,
            request_cost,
            elapsed_ms,
            meeting_dt.isoformat(),
            None,  # report_status: real reports have no status marker
            1,     # is_editable: real reports are editable
            cleaned_transcript,
            _report_language(locale),
            body.transcript_language,
        ),
    )
    await db.commit()
    if request is not None:
        from app.services import report_limits
        await report_limits.record(db, user, meeting_id, body.selected_model,
                                   request.app.state.remote_configs)

    response_payload = {
        "report_html": report_html,
        "report_json": report_json,
        "meeting_id": meeting_id,
        "ai_tier": ai_tier,
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
        "cost_usd": request_cost,
        "generation_ms": elapsed_ms,
        "report_status": None,
        "is_editable": True,
        # The language this report was generated in (SS stores it as the
        # report's tag; the sync merge refuses a cross-language overwrite)
        # and the client's stated transcript_language, echoed raw.
        "report_language": _report_language(locale),
        "transcript_language": body.transcript_language,
    }
    if cleaned_transcript:
        response_payload["cleaned_transcript"] = cleaned_transcript
    return response_payload


def _report_language(locale: str | None) -> str:
    """The generated language as a primary subtag. No directive means the
    model wrote English, so "en" is the truth there, never null."""
    return (locale or "en").split("-")[0].lower()


def _quota_locale(request, body) -> str | None:
    from app.services.language_directive import resolve_report_locale
    return resolve_report_locale(
        body.transcript_language, request.headers.get("Accept-Language"),
        requested_language=body.report_language)


_QUOTA_CTA_FALLBACK = {
    "apple": {"kind": "report_quota_apple", "action": "switch_to_ss_ai",
              "text": "You've used your 3 meeting reports on Apple's model. Switch to SS AI for 5 free reports a month."},
    "ssai": {"kind": "report_quota_monthly", "action": "open_paywall",
             "text": "You've used your 5 free meeting reports this month. Upgrade to Plus for a report after every meeting."},
}


_QUOTA_CARD_FALLBACK = {
    "apple": {"headline": "Get 5 free reports a month with SS AI",
              "body": "You've used the 3 meeting reports that come with Apple's model. Switch to SS AI and you get 5 free reports every month.",
              "button_text": "Switch to SS AI"},
    "ssai": {"headline": "This is what Plus delivers",
             "body": "You've used your 5 free reports this month. Plus gives you a report after every meeting.",
             "button_text": "Upgrade"},
}


async def _build_canned_report_response(
    request,
    db,
    user,
    meeting_id,
    body,
    *,
    effective_limit_usd: float,
    monthly_used_usd: float,
    locale: str | None = None,
    quota: dict | None = None,
):
    """Return + persist the canned/sample meeting report when a Free user
    is over budget. Pulls the HTML template + CTA strings from the
    canned-report remote config, substitutes meeting metadata + CTA copy,
    and stamps the row with report_status='placeholder_budget_blocked'
    so iOS can disable the editor and surface the 'Hide samples' filter.

    Locale resolution: canned-report.{locale} → canned-report (English
    base) → empty fallback. Body narrative stays English across locales
    (sample meeting content is fixed); only CTA strings localize per
    canned-report.{locale} variants.
    """
    from app.services.budget_gate import dollars_to_credits

    configs = request.app.state.remote_configs
    canned = None
    if locale and locale != "en":
        canned = configs.get(f"canned-report.{locale}")
    if not canned:
        canned = configs.get("canned-report", {})
    template = canned.get("report_html_template", "")
    cta = canned.get("cta", {})

    # Substitute meeting metadata + CTA copy. Server-rendered: iOS just
    # displays whatever HTML we send.
    meeting_dt = datetime.now(timezone.utc)
    if body.meeting_start_iso:
        try:
            meeting_dt = datetime.fromisoformat(body.meeting_start_iso)
        except (ValueError, TypeError):
            pass

    card = cta
    if quota:
        card = {**cta, **_QUOTA_CARD_FALLBACK[quota["bucket"]],
                **((cta.get("quota") or {}).get(quota["bucket"]) or {})}
    rendered_html = template
    for key, value in [
        ("{{cta_eyebrow}}", card.get("eyebrow", "")),
        ("{{cta_headline}}", card.get("headline", "")),
        ("{{cta_body}}", card.get("body", "")),
        ("{{cta_button_text}}", card.get("button_text", "Upgrade")),
    ]:
        rendered_html = rendered_html.replace(key, value)
    if quota:
        # The template's one button is marked data-action="open_paywall" in
        # every locale. On a quota card it must carry the card's own action
        # (switch_to_ss_ai for the Apple bucket), which SS routes by this
        # attribute; a hard-coded paywall would send an Apple-model user to
        # the wrong place.
        action = (((cta.get("quota") or {}).get(quota["bucket"]) or {}).get("action")
                  or _QUOTA_CTA_FALLBACK[quota["bucket"]]["action"])
        rendered_html = rendered_html.replace(
            'data-action="open_paywall"', f'data-action="{action}"')

    # Persist with placeholder flags so subsequent GETs return the same
    # canned content + iOS can route around it correctly.
    await db.execute(
        """INSERT OR REPLACE INTO meeting_reports
           (id, user_id, meeting_id, report_json, report_html,
            model, ai_tier, input_tokens, output_tokens, cost_usd,
            generation_ms, created_at, report_status, is_editable,
            cleaned_transcript, report_language, transcript_language)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(uuid.uuid4()),
            user.id,
            meeting_id,
            json.dumps({"placeholder": True}),
            rendered_html,
            None, None, 0, 0, 0.0, 0,
            meeting_dt.isoformat(),
            "placeholder_budget_blocked",
            0,  # is_editable=false
            None,  # cleaned_transcript: canned reports never carry one
            _report_language(locale),
            body.transcript_language,
        ),
    )
    await db.commit()

    credits_total = dollars_to_credits(effective_limit_usd)
    credits_used = dollars_to_credits(monthly_used_usd)
    credits_remaining = max(0, credits_total - credits_used)

    payload = {
        "report_html": rendered_html,
        "report_json": None,
        "meeting_id": meeting_id,
        "ai_tier": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "generation_ms": 0,
        "report_status": "placeholder_budget_blocked",
        "is_editable": False,
        "report_language": _report_language(locale),
        "transcript_language": body.transcript_language,
        "feature_state": {
            "feature": "meeting_report",
            "credits_remaining": credits_remaining,
            "credits_total": credits_total,
            "credits_resets_at": user.allocation_resets_at,
            "cta": {
                "kind": "report_blocked_budget_exhausted",
                "text": cta.get("pill_text", "You've used your free AI for this month. Upgrade to Plus to keep going."),
                "action": cta.get("action", "open_paywall"),
            },
        },
    }
    if quota:
        # A count limit, not the $ budget: same canned card, its own code
        # and copy (canned-report quota_cta.<bucket>, English fallback).
        served = (cta.get("quota") or {}).get(quota["bucket"]) or {}
        fallback = _QUOTA_CTA_FALLBACK[quota["bucket"]]
        payload["feature_state"].update({
            "code": "report_quota_reached",
            "bucket": quota["bucket"],
            "used": quota["used"],
            "limit": quota["limit"],
            "resets_at": quota["resets_at"],
            "cta": {k: served.get(k) or fallback[k] for k in ("kind", "text", "action")},
        })
    return payload


# --- async generation ---------------------------------------------------------
#
# In memory on purpose, like generation_turns: a GP restart kills the job with
# the process, and a report_jobs row still saying `running` with no entry here
# is exactly that case, answered as lost_to_restart so the client can POST
# again. Keyed (user_id, meeting_id) -> started_at.
_RUNNING: dict[tuple[str, str], str] = {}
POLL_AFTER_SECONDS = 5
EXPECTED_SECONDS = 90
LOST_TO_RESTART = {"code": "lost_to_restart",
                   "message": "GhostPour restarted while this report was being generated."}


def _generating(started_at: str) -> JSONResponse:
    return JSONResponse(status_code=202, content={
        "status": "generating", "started_at": started_at,
        "poll_after_seconds": POLL_AFTER_SECONDS, "expected_seconds": EXPECTED_SECONDS,
    })


async def _clear_job(db, user_id: str, meeting_id: str) -> None:
    await db.execute("DELETE FROM report_jobs WHERE user_id = ? AND meeting_id = ?",
                     (user_id, meeting_id))
    await db.commit()


async def _start_async(meeting_id, body, request, user, tier, meeting_data):
    key = (user.id, meeting_id)
    if key in _RUNNING:
        # Idempotent: the same job, never a second model call.
        return _generating(_RUNNING[key])
    started_at = datetime.now(timezone.utc).isoformat()
    _RUNNING[key] = started_at
    from app.database import _db_path
    async with aiosqlite.connect(_db_path) as jdb:
        await jdb.execute(
            """INSERT OR REPLACE INTO report_jobs
               (meeting_id, user_id, status, error_json, started_at, completed_at)
               VALUES (?, ?, 'running', NULL, ?, NULL)""",
            (meeting_id, user.id, started_at))
        await jdb.commit()
    import asyncio
    # A task, not a BackgroundTask: it must not depend on the request's
    # lifetime, and the request's own db connection closes with it.
    task = asyncio.create_task(_run_job(meeting_id, body, request, user, tier, meeting_data))
    _JOB_TASKS.add(task)
    task.add_done_callback(_JOB_TASKS.discard)
    return _generating(started_at)


_JOB_TASKS: set = set()  # strong refs, so a running job is never collected


async def _run_job(meeting_id, body, request, user, tier, meeting_data):
    from app.database import _db_path
    error = None
    try:
        async with aiosqlite.connect(_db_path) as jdb:
            jdb.row_factory = aiosqlite.Row
            try:
                await _generate(meeting_id, body, request, user, tier, jdb, meeting_data)
            except HTTPException as e:
                d = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
                error = {"code": d.get("code", "report_failed"),
                         "message": d.get("message", "Report generation failed.")}
            except Exception as e:  # noqa: BLE001, a job must always end in a state
                logger.exception("async report failed meeting=%s", meeting_id)
                error = {"code": "report_failed", "message": f"Report generation failed: {e}"}
            if error is None:
                await _clear_job(jdb, user.id, meeting_id)
            else:
                await jdb.execute(
                    """UPDATE report_jobs SET status = 'failed', error_json = ?, completed_at = ?
                       WHERE user_id = ? AND meeting_id = ?""",
                    (json.dumps(error), datetime.now(timezone.utc).isoformat(),
                     user.id, meeting_id))
                await jdb.commit()
            logger.info("async report %s meeting=%s user=%s code=%s",
                        "failed" if error else "done", meeting_id, user.id,
                        (error or {}).get("code"))
    finally:
        _RUNNING.pop((user.id, meeting_id), None)


async def _job_state(db, user_id: str, meeting_id: str):
    """(status, started_at, error) for the latest job, or None. A `running`
    row this process is not running is lost_to_restart."""
    if (user_id, meeting_id) in _RUNNING:
        return ("running", _RUNNING[(user_id, meeting_id)], None)
    cur = await db.execute(
        "SELECT status, started_at, error_json FROM report_jobs WHERE user_id = ? AND meeting_id = ?",
        (user_id, meeting_id))
    row = await cur.fetchone()
    if not row:
        return None
    if row["status"] == "running":
        return ("failed", row["started_at"], LOST_TO_RESTART)
    return (row["status"], row["started_at"], json.loads(row["error_json"] or "{}"))


@router.get("/meetings/{meeting_id}/report")
async def get_cached_report(
    meeting_id: str,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Retrieve a previously generated report. No LLM call, no charge.

    Returns the cached report if it exists (retained for 30 days).
    SS should use this for recovery after timeouts — the report was
    generated, paid for, and cached even if the HTTP response didn't
    make it back to the client.
    """
    # Async jobs first: a job in flight beats a cached report (a regenerate
    # must not serve the old report as if it were new), and a failed job is
    # terminal and says so instead of a bare 404.
    job = await _job_state(db, user.id, meeting_id)
    cursor = await db.execute(
        "SELECT * FROM meeting_reports WHERE meeting_id = ? AND user_id = ?",
        (meeting_id, user.id),
    )
    row = await cursor.fetchone()
    if job and job[0] == "running":
        return _generating(job[1])
    if job and job[0] == "failed":
        return JSONResponse(status_code=422, content={
            "status": "failed", "started_at": job[1], **job[2],
            # An older report for this meeting is still cached; the client
            # may keep showing it.
            "previous_report_available": bool(row),
        })
    if not row:
        raise HTTPException(status_code=404, detail={
            "code": "report_not_found",
            "message": f"No cached report for meeting {meeting_id}. Generate one with POST first.",
        })

    # ai_tier was added in a later schema rev. Old rows return None;
    # iOS falls back to whatever attribution it had (or skips).
    # Same pattern for report_status / is_editable (added v14).
    def _safe(col, default=None):
        try:
            return row[col]
        except (IndexError, KeyError):
            return default

    cached_ai_tier = _safe("ai_tier")
    cached_status = _safe("report_status")
    cached_editable_int = _safe("is_editable")
    # Legacy rows (NULL is_editable) are treated as editable=true; only
    # explicitly-stamped 0 disables the editor.
    cached_editable = True if cached_editable_int is None else bool(cached_editable_int)
    # cleaned_transcript (v22 column) may be NULL on legacy rows or when
    # cleanup was skipped — omit from response when absent so iOS
    # continues to fall back to its raw transcript.
    cached_cleaned = _safe("cleaned_transcript")

    payload = {
        "report_html": row["report_html"],
        "report_json": json.loads(row["report_json"]),
        "meeting_id": meeting_id,
        "ai_tier": cached_ai_tier,
        "input_tokens": row["input_tokens"],
        "output_tokens": row["output_tokens"],
        "cost_usd": row["cost_usd"],
        "generation_ms": row["generation_ms"],
        "cached": True,
        "generated_at": row["created_at"],
        "report_status": cached_status,
        "is_editable": cached_editable,
        # null on rows cached before 2026-08-26: untagged, not English
        "report_language": _safe("report_language"),
        "transcript_language": _safe("transcript_language"),
    }
    if cached_cleaned:
        payload["cleaned_transcript"] = cached_cleaned
    return payload


class RenderRequest(BaseModel):
    report_json: dict
    duration_seconds: int
    # The meeting's real start, same field and same format the generate
    # path takes. Added 2026-08-22 because without it this route had NO
    # way to know when the meeting was and stamped the header with the
    # render clock, so editing Monday's report on Wednesday produced a
    # document headed Wednesday. Optional, so a client that does not send
    # it behaves exactly as before; see the fallback note in
    # render_report for the half of this that is still Scott's call.
    meeting_start_iso: str | None = None  # ISO 8601 with tz, e.g. "2026-04-14T13:01:00-05:00"
    timezone_abbr: str | None = None  # e.g. "CST", "EST", "IST"
    # The report's generated language, as the client stored it from
    # generate/fetch. Rendering does not generate, so it is echoed here,
    # never discovered.
    report_language: str | None = None


@router.post("/reports/render")
async def render_report(
    body: RenderRequest,
    request: Request,
    user: UserRecord = Depends(get_current_user),
):
    """Re-render a report from edited JSON. No LLM call, no allocation charge.

    Used for live preview after the user edits report sections in the review screen.
    """
    from app.routers.config import _parse_accept_language
    locale = _parse_accept_language(request.headers.get("Accept-Language"))

    # Prefer the meeting's real start. The fallback is still the render
    # clock, which is WRONG and known to be wrong: the header then claims
    # the meeting happened on the day the user pressed edit.
    #
    # CQ's recommendation, and mine, is that the fallback should render no
    # date at all rather than invent one, on the argument that a missing
    # date is a gap the reader can see and ask about while a wrong date is
    # a claim they cannot distinguish from a right one, on a document they
    # KEEP. That is a product ruling and it is Scott's, so it is NOT taken
    # here. What this change does is make the ruling cheap to apply and
    # stop the guess firing for any client that sends the field: today
    # nothing can, because the field did not exist.
    meeting_dt = None
    if body.meeting_start_iso:
        try:
            meeting_dt = datetime.fromisoformat(body.meeting_start_iso)
        except (ValueError, TypeError):
            meeting_dt = None
    fabricated = meeting_dt is None
    if fabricated:
        meeting_dt = datetime.now(timezone.utc)
        logger.info("report_render_date_fabricated", extra={
            "reason": "no_meeting_start_iso" if not body.meeting_start_iso
                      else "unparseable_meeting_start_iso"})

    tz_label = f" {body.timezone_abbr}" if body.timezone_abbr else ""
    metadata = {
        "meeting_date": format_meeting_date(meeting_dt, locale),
        "meeting_time": format_meeting_time(meeting_dt, locale) + tz_label,
        "meeting_duration": format_duration(body.duration_seconds),
    }

    report_html = render_report_html(
        body.report_json,
        metadata,
        remote_configs=request.app.state.remote_configs,
        locale=locale,
    )
    return {"report_html": report_html, "report_language": body.report_language}
