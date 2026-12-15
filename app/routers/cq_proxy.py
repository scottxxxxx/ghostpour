"""Context Quilt proxy endpoints.

These endpoints proxy requests from the client app to the Context Quilt
service. They are conditionally included in main.py only when CZ_CQ_BASE_URL
is configured. Apps that don't use Context Quilt won't have these routes.
"""

import asyncio
import hashlib
import logging
import math
from typing import Any

import aiosqlite
import httpx
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import UserRecord
from app.services import context_quilt as cq
from app.services import woven_cache as _woven
from app.services.cq_subject import subject_for
from app.services.memory_capture_policy import resolve_memory_capture_verdict
from app.services.memory_capture_quota import (
    decrement_memory_quota,
    read_memory_quota_state,
)

logger = logging.getLogger(__name__)

router = APIRouter()


async def _report_cq_incident(
    request: Request,
    db: aiosqlite.Connection,
    *,
    kind: str,           # "timeout" or "unreachable"
    request_id: str | None = None,
    error: str | None = None,
) -> None:
    """Report a CQ-side critical-failure incident to the alerting
    service. Swallows all exceptions — alerting must never break the
    request path that triggered it.

    `kind` distinguishes timeout vs unreachable so the dashboard
    history shows which kind of failure has been happening. Subject
    stays "cq" so all CQ failures dedupe into one incident."""
    try:
        from app.services.alerting import report_incident
        settings = request.app.state.settings
        details: dict[str, str] = {"kind": kind}
        if request_id:
            details["request_id"] = request_id
        if error:
            details["error"] = error
        await report_incident(
            db,
            category="cq_unreachable",
            subject="cq",
            details=details,
            from_addr=settings.alert_email_from,
        )
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("cq_incident_report_failed reason=%s", str(exc)[:200])


# --- Proxy helper ---


def _null_non_finite(value: Any) -> tuple[Any, int]:
    """Replace NaN/Infinity floats with null, recursively. Returns the
    cleaned value and how many it replaced.

    `json.loads` accepts the bare `NaN`, `Infinity` and `-Infinity`
    literals, but starlette's JSONResponse renders with allow_nan=False,
    so a single one of them anywhere in a CQ payload raises during
    serialization, hits the generic handler below, and turns the whole
    response into a 502. On the person detail that means one bad
    confidence float costs the entire page, insights, evidence and
    obligations included. Degrading the number to null keeps everything
    else, and the caller logs that it happened.

    Not a substitute for CQ emitting null: it is the second half of a
    belt and suspenders pair, and the log line is what tells us the first
    half slipped."""
    if isinstance(value, float):
        return (value, 0) if math.isfinite(value) else (None, 1)
    if isinstance(value, dict):
        out: dict = {}
        found = 0
        for key, item in value.items():
            out[key], hits = _null_non_finite(item)
            found += hits
        return out, found
    if isinstance(value, list):
        cleaned = []
        found = 0
        for item in value:
            new_item, hits = _null_non_finite(item)
            cleaned.append(new_item)
            found += hits
        return cleaned, found
    return value, 0


# Client request headers this proxy carries through to CQ. Everything else
# is dropped, which is the safe default for a server-to-server hop: the
# outbound request is BUILT rather than copied, so nothing crosses by
# accident.
#
# ⚠ THE DEFAULT IS ALSO HOW A FEATURE CAN SILENTLY NOT EXIST. CQ shipped
# per-locale strings on the people routes (their #406) reading
# `Accept-Language`. Every GP-proxied call reached them HEADERLESS, so every
# user got English no matter what the client sent, and because CQ's
# headerless output is deliberately byte-identical to the old output it
# looked like the feature working from both ends. Found by CQ ASKING rather
# than by any test on either side: a response-side test cannot see a
# request-side hole (rule 3).
#
# Add a header here only with a reason. Lowercase, matched case-insensitively.
_FORWARDED_REQUEST_HEADERS = ("accept-language",)


def _forwardable_headers(request) -> dict:
    """The subset of the caller's headers CQ is allowed to see."""
    if request is None:
        return {}
    return {k: v for k, v in request.headers.items()
            if k.lower() in _FORWARDED_REQUEST_HEADERS}


async def _cq_proxy(
    method: str,
    path: str,
    body: dict | None = None,
    query: str | None = None,
    *,
    request,
) -> JSONResponse:
    """Forward a request to Context Quilt and return its response.

    `query` is the caller's raw query string, forwarded verbatim so CQ
    query features (e.g. ?since=...&delta=true on /v1/quilt) and any
    params CQ adds later pass through without GP knowing about them.

    `request` is KEYWORD-ONLY AND REQUIRED. Required, because an optional
    one would let a new route forward no headers by simply not mentioning
    it, which is the failure this parameter exists to fix. Keyword-only,
    because the first version made it the leading POSITIONAL parameter and
    that shifted every argument by one: 26 tests across nine files stub or
    inspect this function positionally and failed claiming bodies had been
    dropped when nothing had. Keyword-only keeps the safety property and
    disturbs no caller's argument order.

    Auth headers are applied LAST so a client can never override them by
    sending a header of the same name.
    """
    settings = get_settings()
    if not settings.cq_base_url:
        raise HTTPException(status_code=503, detail="Context Quilt not configured")

    try:
        auth_headers = await cq._get_auth_headers()
        async with httpx.AsyncClient(base_url=settings.cq_base_url, timeout=10.0,
                                     transport=cq.connect_retry_transport()) as client:
            resp = await client.request(
                method,
                f"{path}?{query}" if query else path,
                json=body,
                headers={**_forwardable_headers(request), **auth_headers},
            )
        try:
            content = resp.json()
        except Exception:
            content = {"detail": resp.text or "Context Quilt error"}

        # Don't pass through CQ's 401 as GP's 401 — the user's JWT was valid,
        # CQ's server-to-server auth failed. Map to 502 so the client doesn't
        # think its own token was rejected and trigger a refresh loop.
        if resp.status_code == 401:
            logger.warning("cq_proxy_auth_rejected", extra={"path": path, "detail": str(content)[:200]})
            return JSONResponse(status_code=502, content={
                "detail": {
                    "code": "upstream_auth_error",
                    "upstream": "cq",
                    "message": "Context Quilt rejected server credentials",
                }
            })

        content, non_finite = _null_non_finite(content)
        if non_finite:
            # Loud on purpose: this means CQ emitted a number JSON cannot
            # carry, and we want that known rather than papered over.
            logger.warning(
                "cq_proxy_non_finite_float",
                extra={"path": path, "count": non_finite},
            )

        return JSONResponse(status_code=resp.status_code, content=content)
    except httpx.TimeoutException:
        return JSONResponse(status_code=504, content={"detail": "Context Quilt timeout"})
    except Exception as e:
        return JSONResponse(status_code=502, content={"detail": f"Context Quilt unreachable: {e}"})


# --- Transcript capture ---


def _primary_language_tag(header: str | None) -> str | None:
    """First language tag from an Accept-Language header, verbatim.

    "es-US,es-419;q=0.9,es;q=0.8" → "es-US". Unlike config.py's
    _parse_accept_language this keeps the full BCP-47 tag and treats
    English as a real answer — CQ's metadata.language is a writing
    directive, not a locale-variant lookup.
    """
    if not header:
        return None
    first = header.split(",")[0].strip().split(";")[0].strip()
    return first or None


# ---------------------------------------------------------------------------
# Proxy request bodies: NEVER silently drop a key.
#
# This is the third instance of one bug. Each time, a field a client really
# sent was eaten by a schema on the middle hop, and each time the fix was
# "add the missing field", which left the class alive:
#
#   to_name        silent, found only by a three-way audit
#   project_name   LOUD, CQ answered 422 naming the field we ate, 7 calls
#   client_id +    SILENT, 200s and correctly rendered rows, found because
#   deadline_date  CQ noticed an item that could never become overdue
#
# The class is getting QUIETER as fields get more additive, which is the
# direction all three teams ship in, so exposure rises exactly as
# detectability falls. Rule 5 in CLAUDE.md describes this bug in advance and
# did not prevent any of the three: a rule with no mechanism is memory.
#
# `extra="allow"` keeps unmodelled keys in `model_dump()` so a forward
# carries them. Declared fields still validate, so a genuinely malformed
# request fails here rather than reaching CQ. Modelling a field explicitly is
# still worth doing (it documents the contract and types it); this is the
# floor under the ones nobody has modelled yet.
#
# ⚠ This alone is NOT sufficient, and tests/test_cq_proxy_passthrough.py is
# what actually holds the line: a handler that builds its payload by hand
# instead of from `model_dump()` would drop keys again with every model here
# set to allow. The test asserts the PROPERTY by running the route, not the
# config value.
# ---------------------------------------------------------------------------


class TranscriptCaptureRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    transcript: str
    # Origin scoping — preferred going forward:
    origin_id: str | None = None
    origin_type: str | None = None
    # Deprecated alias (CQ v1 renamed meeting_id → origin_id + origin_type).
    # Still accepted from clients that haven't migrated; we translate below.
    meeting_id: str | None = None
    project: str | None = None
    project_id: str | None = None
    # Speaker identification (forwarded to CQ /v1/memory metadata).
    # Accept at top level OR inside the metadata dict — clients vary.
    user_identified: bool | None = None
    user_label: str | None = None
    identification_source: str | None = None
    metadata: dict[str, Any] | None = None

    def get_meta(self, key: str, default: Any = None) -> Any:
        """Read a value from metadata, falling back to top-level field."""
        if self.metadata and key in self.metadata:
            return self.metadata[key]
        return getattr(self, key, default)



def _app(request) -> str | None:
    """The calling app's id, for entitlement resolution.

    Entitlements are per app (Scott, 2026-09-02): a shared SIWA identity does
    not mean shared feature access. An absent id resolves to the default
    app's matrix, which is the flat file, i.e. today's answer.
    """
    return getattr(request.state, "app_id", None)

def _subj(request: Request, user_id: str) -> str:
    """The CQ subject for this user under the calling app.

    Inlined at every outbound call site rather than assigned to a local,
    so a new route cannot forget it and still compile into something that
    writes to the wrong subject. tests/test_cq_subject.py scans this file
    and fails if any outbound path interpolates a raw user_id again.
    """
    return subject_for(getattr(request.state, "app_id", None), user_id)


# X-CZ-Recovery value SS sends with a corrected transcript, and how long GP
# waits for CQ on it. 10s is CQ's suggestion for an unmeasured path (their
# replace scans the whole stream); SS's client allows far longer.
WORD_CORRECTION = "word-correction"

# metadata.memory was not in the request at all (as opposed to sent as null).
_NOT_SENT = object()
WORD_CORRECTION_WAIT_S = 10.0


@router.post("/capture-transcript")
async def capture_transcript(
    body: TranscriptCaptureRequest,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """
    End-of-session transcript capture for Context Quilt + local storage.

    Called by the client app at session end to send the full raw transcript.
    CQ extracts traits, preferences, and durable facts from the raw dialogue.
    GP also stores the transcript locally for meeting report generation.

    Tier gating: the local transcript write always happens (meeting_reports
    is independent of context_quilt). The CQ extraction is metered:
      Pro    → unconditional capture
      Plus   → recall-only (no capture; recall stays on the chat-flow hook)
      Free   → capture once per month within `free_quota_per_month`; over
               quota, skip capture.
    The free-tier Memory upsell rides the gate/teaser lane with served
    copy (decision 2026-08-11); GP no longer stamps or injects anything.

    Report-only: an anonymous account, or any request with metadata.memory
    other than true, stores the transcript and never reaches CQ.
    See docs/wire-contracts/memory-capture.md for the full matrix.
    """
    # Normalize origin fields — prefer explicit origin_id/origin_type;
    # translate legacy meeting_id if that's what the client sent.
    effective_origin_id = body.origin_id or body.meeting_id
    effective_origin_type = body.origin_type or ("meeting" if body.meeting_id else None)

    # SS sets X-CZ-Recovery on captures that originate from a client-side
    # recovery flow (e.g., "report-404-replay" when the report endpoint
    # 404'd because the original capture never landed). Absent on first-
    # send captures. Logged so dashboards can split capture volume by
    # source and measure how often recovery fires.
    recovery_source = request.headers.get("X-CZ-Recovery")
    if recovery_source:
        logger.info(
            "capture_transcript_recovery",
            extra={
                "recovery_source": recovery_source,
                "user_id": user.id,
                "origin_id": effective_origin_id,
                "origin_type": effective_origin_type,
            },
        )

    # Store transcript locally for report generation. The local meeting_transcripts
    # table still uses meeting_id as its column name; reuse whichever origin id the
    # client provided (for "meeting" origins this is a direct map).
    if effective_origin_id:
        from datetime import datetime, timezone
        import uuid
        await db.execute(
            """INSERT OR REPLACE INTO meeting_transcripts
               (id, user_id, meeting_id, transcript, project, project_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()),
                user.id,
                effective_origin_id,
                body.transcript,
                body.project,
                body.project_id,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    # Report-only capture (SS, 2026-12-01, approved by Scott in SS's chat).
    # An anonymous account that bought a plan gets no meeting report today:
    # the client never captures for an account that never chose memory
    # (Scott, 2026-10-18), and a report reads the meeting_transcripts row
    # that only a capture writes. So the row above is written and CQ is
    # never called. Two triggers, deliberately independent:
    #
    #   the JWT is anonymous    decided HERE, whatever the client sent. This
    #                           is the half that holds if a client forgets
    #                           the key or sends memory: true.
    #   metadata.memory         the client's own statement. Only a JSON true
    #                           keeps memory on; false, null, "false" or any
    #                           other value turns it off, because the wrong
    #                           guess in that direction costs a memory and
    #                           the other one leaks a transcript.
    #
    # The body is the echo the client compares (rule 4): a 200 from a build
    # of GP that predates this would have forwarded, and would not carry
    # `forwarded_to_cq`. No quota is read or decremented on this path.
    _memory = body.get_meta("memory", _NOT_SENT)
    _client_off = _memory is not _NOT_SENT and _memory is not True
    if user.is_anonymous or _client_off:
        await db.commit()
        _reason = "anonymous_account" if user.is_anonymous else "memory_off_by_client"
        logger.info("capture_report_only reason=%s stored=%s user=%s origin=%s",
                    _reason, bool(effective_origin_id), user.id, effective_origin_id)
        return {
            "status": "report_only",
            "forwarded_to_cq": False,
            # False when the request named no meeting: nothing was written,
            # so a report will still answer no_meeting_data.
            "stored": bool(effective_origin_id),
            "reason": _reason,
        }

    # Resolve tier-based verdict for the CQ extraction call.
    feature_config = request.app.state.feature_config
    from app.services.entitlements import entitlement_state
    feature_state = entitlement_state(
        request.app.state.remote_configs, user.effective_tier, "context_quilt",
        _app(request))
    cq_def = feature_config.features.get("context_quilt")
    free_quota_per_month = cq_def.free_quota_per_month if cq_def else 1

    # Free quota gate (only consulted when feature_state == "disabled").
    quota_state = read_memory_quota_state(user, free_quota_per_month)
    # People is exempt from the free-tier cap (Scott, 2026-08-10), so the
    # People entitlement decides whether a free user's meeting is captured
    # at all. Read from the same matrix as every other gate rather than
    # assumed, so flipping the dashboard row actually closes the door.
    _people_state = entitlement_state(
        request.app.state.remote_configs, user.effective_tier, "people",
        _app(request))
    verdict = resolve_memory_capture_verdict(
        feature_state=feature_state,
        has_quota=quota_state.has_quota,
        people_enabled=_people_state != "disabled",
    )

    capture_task = None
    if verdict.verdict in ("capture", "capture_with_cta"):
        capture_task = asyncio.create_task(cq.capture(
            app_id=getattr(request.state, "app_id", None),
            user_id=user.id,
            interaction_type="meeting_transcript",
            content=body.transcript,
            origin_id=effective_origin_id,
            origin_type=effective_origin_type,
            project=body.project,
            project_id=body.project_id,
            display_name=user.display_name,
            email=user.email,
            user_identified=body.get_meta("user_identified"),
            user_label=body.get_meta("user_label"),
            identification_source=body.get_meta("identification_source"),
            subscription_tier=user.effective_tier,
            recovery_source=recovery_source,
            # Client metadata now rides the allowlist rather than being
            # enumerated field by field here AND again inside capture().
            # Adding a key is one edit to CAPTURE_METADATA_ALLOWLIST; before
            # this it was three across two files, and missing one produced a
            # key that was present in the request and read by nothing.
            passthrough=body.metadata,
            # metadata.language arrives from the app (device locale) on
            # builds that send it; older builds fall back to the request's
            # Accept-Language, which reflects the same device setting. Kept
            # explicit because of that server-side fallback: the allowlist
            # forwards what the client sent, this supplies what it did not.
            language=body.get_meta("language")
            or _primary_language_tag(request.headers.get("Accept-Language")),
        ))

    if verdict.verdict == "capture_with_cta":
        # Free-within-quota: count it.
        await decrement_memory_quota(db, user.id, app_id=_app(request))

    # verdict.cta_kind still names the free-Memory copy state, but GP no
    # longer stamps it per meeting or injects a synthetic card into the
    # quilt (retired 2026-08-11). The card had NEVER rendered on any SS
    # build: their PatchType is a closed enum and unknown types are
    # dropped at decode, before any filter. The upsell rides the
    # gate/teaser lane instead, rendered client-side from the served
    # cta_strings in feature_definitions.context_quilt.

    await db.commit()

    if capture_task is None:
        # The gate skipped CQ (People disabled and no free quota; no tier
        # lands here today). This said "queued" until 2026-10-31, which was
        # not true; the client reads only the status code.
        return {"status": "skipped"}
    if recovery_source != WORD_CORRECTION:
        return {"status": "queued"}
    # Word correction (SS + CQ #499, 2026-10-31): the one capture that
    # waits, because CQ's `replaced` is the only echo telling the client
    # its corrected transcript replaced the old one (rule 4). Waited AFTER
    # the commit so a slow CQ never holds the SQLite write. On timeout the
    # task keeps running, since CQ finishes the write when the caller
    # leaves, so the answer is "queued" with no `replaced`: unknown, never
    # zero. `replaced` is copied only when CQ sent it; absent stays absent.
    done, _ = await asyncio.wait({capture_task}, timeout=WORD_CORRECTION_WAIT_S)
    result = capture_task.result() if done else None
    if result is None:
        return {"status": "queued"}
    out: dict = {"status": "captured"}
    if "replaced" in result:
        out["replaced"] = result["replaced"]
    return out


# --- Quilt management ---


@router.get("/quilt/{user_id}")
async def get_quilt(
    user_id: str,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: fetch user's quilt patches from Context Quilt.

    Pure passthrough: CQ's body reaches the client unmodified. Until
    2026-08-11 this route appended a synthetic fact-shaped upsell card
    (category "cta", metadata.is_synthetic) for free users with a
    pending CTA stamp. SS's decode audit showed the card had NEVER
    rendered on any build: their PatchType is a closed enum, and a patch
    with an unknown patch_type fails item decode and is dropped, logged,
    before any rendering code runs. A synthetic object impersonating
    memory data in a data array is also the pattern SS keeps rooting out
    of prompts, and the same instinct applies to arrays. The free-tier
    Memory upsell rides the gate/teaser lane with served copy instead
    (cta_strings in feature_definitions.context_quilt, all locales).
    """
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot access another user's quilt")
    # Forward the device's query string verbatim — iOS sends
    # ?since=...&delta=true for delta sync; dropping it made every poll
    # return the full quilt ("+860 updated" on each fetch).
    return await _cq_proxy("GET", f"/v1/quilt/{_subj(request, user_id)}", query=request.url.query or None, request=request)


@router.get("/quilt/{user_id}/insights")
async def get_quilt_insights(
    user_id: str,
    request: Request,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: fetch the user's memory insights (design 10c Memory tab).

    Carried BEFORE CQ's side merges (CQ PR #227), per the standing rule
    uncomplete taught: routes are additive only at the gateway, so GP
    goes first, and a 404 from this path until CQ deploys is upstream's
    answer passing through, not a route-table miss here.

    Response is a small JSON body ({"user_id", "follow_up": {...} or
    null}); CQ owns the shape and it passes through unmodified. Gated
    exactly like the sibling quilt reads: the ownership guard runs
    before any upstream call, and the Memory entitlement stays a render
    boundary, not a read boundary (the quilt accumulates on every tier
    so an upgrade reveals history). Query string forwarded verbatim for
    anything CQ adds later.
    """
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot access another user's quilt")
    return await _cq_proxy(
        "GET", f"/v1/quilt/{_subj(request, user_id)}/insights", query=request.url.query or None, request=request)


class PatchCreateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    type: str  # e.g., "person", "fact", "commitment"
    text: str
    owner: str | None = None
    project_id: str | None = None
    connections: list[dict] | None = None  # [{"target_patch_id", "role", "label"}]
    # Both sent by SS since they shipped manual action items, both eaten here
    # until 2026-08-30. `client_id` is their idempotency key (it dedupes
    # concurrent posts at CQ) and `deadline_date` is the due date. Without the
    # date a completable can never be overdue, never reaches the project
    # recall guarantee's overdue slot, and anchors decay on updated_at: the
    # item is tracked and will never be chased, and no screen says so.
    #
    # The drop was silent because both are OPTIONAL and additive at CQ, so
    # nothing 4xx'd and the row rendered correctly on the phone.
    client_id: str | None = None
    deadline_date: str | None = None
    # CQ #517 (2026-12-08): the client's meeting UUID for a task made inside
    # a meeting. A plain string on purpose: CQ matches origin ids exactly and
    # SS mints them uppercase, so typing this as UUID would lowercase it here
    # and the task would land on no meeting with a 200. extra="allow" already
    # carried it; it is named so the contract is written down.
    meeting_id: str | None = None
    # CQ #519 (2026-12-09): an explicit link from a commitment or blocker to
    # ONE person, for SS's owner picker, because CQ's name path returns null
    # when two people share a name. A plain string: CQ lowercases it. A bad
    # id is CQ's 422 OWNER_ENTITY_NOT_FOUND, passed through untouched.
    owner_entity_id: str | None = None


@router.post("/quilt/{user_id}/patches")
async def create_quilt_patch(
    request: Request,
    user_id: str,
    body: PatchCreateRequest,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: create a new quilt patch manually."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    return await _cq_proxy("POST", f"/v1/quilt/{_subj(request, user_id)}/patches", payload, request=request)


class PatchUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    fact: str | None = None
    category: str | None = None
    owner: str | None = None
    project_id: str | None = None
    # SS's updatePatch sends `patch_type` (QuiltService, "Update a patch's
    # text, type, or owner"). We modelled `category` and not this, so every
    # type edit has been a silent no-op: 200 back, nothing changed. Two calls
    # at the edge in the retained window, which is why nobody noticed.
    patch_type: str | None = None
    # CQ #519: the same explicit owner link as on create. "" CLEARS it, and
    # "" is the clear signal on purpose: the route's None filter below would
    # eat a null, so null means "not sent" and "" means "remove the owner".
    owner_entity_id: str | None = None


@router.patch("/quilt/{user_id}/patches/{patch_id}")
async def update_quilt_patch(
    request: Request,
    user_id: str,
    patch_id: str,
    body: PatchUpdateRequest,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: update a quilt patch (text, category, owner, project)."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    return await _cq_proxy("PATCH", f"/v1/quilt/{_subj(request, user_id)}/patches/{patch_id}", payload, request=request)


@router.delete("/quilt/{user_id}/patches/{patch_id}")
async def delete_quilt_patch(
    request: Request,
    user_id: str,
    patch_id: str,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: delete a quilt patch."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy("DELETE", f"/v1/quilt/{_subj(request, user_id)}/patches/{patch_id}", request=request)


@router.post("/quilt/{user_id}/patches/{patch_id}/complete")
async def complete_quilt_patch(
    request: Request,
    user_id: str,
    patch_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: mark a patch completed (SS tap-to-complete).

    Body is an untyped optional dict forwarded verbatim — CQ owns the
    shape. Status codes carry meaning and pass through unchanged:
    200 completed, 400 not a completable type, 404 not found,
    409 already completed (including losing a race to CQ's auto-close).
    The only rewrite in _cq_proxy is CQ's 401 → 502 (server-to-server
    auth failure must not look like a client-token rejection).
    """
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy("POST", f"/v1/quilt/{_subj(request, user_id)}/patches/{patch_id}/complete", body, request=request)


# --- Projects (2026-08-21) ---
#
# SS has sent PATCH /v1/projects/{user}/{project} on every project rename
# since at least 2026-07-31 (QuiltService.renameProject, body {"name"}),
# and GP never carried the route, so every one of them died here as a
# 404 that SS's client discarded as a silent false. Seven in the proxy
# log between 07-26 and 08-21, including Scott's own rename on 08-20.
# The standing rule from 08-10, stated again: a route is additive only
# at the gateway. A verb a client ships needs a handler here first.
#
# Body is an untyped dict forwarded VERBATIM (CQ owns the shape: {"name"}
# today, {"status": "archived"} on the same verb) and CQ's status and body
# come back unchanged, so the client can compare the returned name to the
# one it sent (rule 4) instead of trusting a 200.


# ⚠ DECLARATION ORDER IS LOAD-BEARING. `resolve` MUST stay above any
# route on the `/projects/{user_id}/{project_id}` pattern, because that
# pattern MATCHES `.../resolve` with `project_id = "resolve"`. Today only
# PATCH and POST are declared on it, so a GET to `.../resolve` that fell
# through would answer 405 rather than a wrong 200; that is the trap being
# jammed, not absent. The day somebody adds a project-detail GET below,
# order is the only thing standing between this route and a plausible 200
# answering a different question, which is the failure SS flagged before
# writing the client: not a 404 telling you the route is missing, an
# answer to a question you did not ask.
# `test_resolve_is_not_swallowed_by_the_project_id_pattern` fails if this
# route stops being reached, so the ordering cannot be quietly undone.


@router.get("/projects/{user_id}/resolve")
async def resolve_project(
    request: Request,
    user_id: str,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: resolve a project by id or by name (CQ `efa1e12`).

    `GET /v1/projects/{user}/resolve?project_id=<id>` or `?name=<name>`.

    ⚠ NEVER FIRING IS THE EXPECTED RESULT. DO NOT DELETE THIS AS DEAD CODE.

    This route exists because Scott ruled converge-on-ID over name, and it
    backs a client audit that is a SAFETY NET FOR A DEFECT NOBODY HAS
    OBSERVED. The UUID drift it was originally built for did not exist:
    SS read `projects.json` off the device on 2026-09-01 and every project
    held its own id. The wrong id came from a reused SwiftUI view whose
    load state survived a swap, on the device, invisible to any server log
    on either side. An inference from a symptom had hardened into a shared
    premise across three teams and generated a client converge, a CQ
    endpoint, this route and a ruling, before anyone opened the file.

    So a reader a year from now will find a route that has never changed
    anything and conclude it is unused. That conclusion is the SAME MOVE
    that caused the original error, one step further out: inferring
    purpose from behaviour rather than reading the thing. Zero repairs is
    this route working. **A repair is a FINDING, not a success**, and it
    means either genuine new drift or a wrong answer out of the resolve
    path; do not assume the first. SS carries the identical note on their
    audit, sweep and `DRIFT REPAIRED` log line (`93a4a75`).

    Pure passthrough, and three things about the payload are deliberate
    rather than incidental, because each one would be silent if broken:

    - The query string is forwarded VERBATIM. CQ echoes it back on every
      response precisely so a dropped param is visible to the caller, and
      that check only works if the echo is not rebuilt here.
    - CQ answers 200 for all three outcomes, distinguished by which
      fields are populated: `resolved` carries `project_id` with
      `candidates` empty, `ambiguous` carries `candidates` with
      `project_id` NULL, `unknown` carries neither. An explicit null and
      an absent key mean different things, so nothing may normalise one
      into the other.
    - CQ returns the EXACT stored name, and real data contains
      `Immigration  Interview App` with a double space. That string is
      what the client compares its own name against, so collapsing
      whitespace in a JSON string value would destroy the one signal the
      feature runs on, and would do it without an error anywhere.
    """
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot access another user's projects")
    return await _cq_proxy(
        "GET", f"/v1/projects/{_subj(request, user_id)}/resolve",
        query=request.url.query or None, request=request)


@router.get("/projects/{user_id}/{project_id}/affected-people")
async def project_affected_people(
    request: Request,
    user_id: str,
    project_id: str,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: who appears in this project and nowhere else (CQ #420).

    Read-only, no side effects, safe to call repeatedly. It backs the
    project-delete confirmation: it SHOWS who would be affected and there is
    no write half, now or planned.

    Ownership guard only, deliberately, matching every sibling under
    `/projects/`. `_require_people` would add an entitlement gate no other
    project route has, and a user with People disabled would then be unable
    to see the confirmation for a project they are entitled to delete. The
    payload is people-shaped; the ACTION is project deletion.

    NOTHING HERE TYPES THE BODY. CQ's response carries a nested `signals`
    object per row and a `confidence` string from an OPEN vocabulary, and
    both are shapes this proxy has flattened or dropped before. A response
    model would silently drop a signal CQ adds later, which is the
    `to_name` shape and would look correct from both ends. Query is
    forwarded verbatim for the same reason it is elsewhere.

    ⚠ `total_affected` is computed by CQ BEFORE their cap, so it may exceed
    `len(people)`. Do not derive one from the other.
    """
    if user.id != user_id:
        raise HTTPException(
            status_code=403, detail="Cannot access another user's projects")
    return await _cq_proxy(
        "GET",
        f"/v1/projects/{_subj(request, user_id)}/{project_id}/affected-people",
        query=request.url.query or None, request=request)


@router.patch("/projects/{user_id}/{project_id}")
async def update_project(
    request: Request,
    user_id: str,
    project_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: rename or archive a project (SS QuiltService.renameProject)."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's projects")
    return await _cq_proxy("PATCH", f"/v1/projects/{_subj(request, user_id)}/{project_id}", body, request=request)


@router.post("/projects/{user_id}/{project_id}/unscope")
async def unscope_project(
    request: Request,
    user_id: str,
    project_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: unscope a project (SS QuiltService; in their inventory
    2026-08-21, never carried here, zero calls in the proxy log since
    07-23 so nothing was lost yet; it would have 404ed silently)."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's projects")
    return await _cq_proxy("POST", f"/v1/projects/{_subj(request, user_id)}/{project_id}/unscope", body, request=request)


@router.post("/origins/{user_id}/{origin_type}/{origin_id}/unassign-project")
async def unassign_origin_project(
    request: Request,
    user_id: str,
    origin_type: str,
    origin_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: the other half of assign-project. SS sends it on the
    /v1/origins form (their inventory 2026-08-21); only assign was carried.
    Zero calls in the proxy log since 07-23."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's origins")
    return await _cq_proxy(
        "POST",
        f"/v1/origins/{_subj(request, user_id)}/{origin_type}/{origin_id}/unassign-project",
        body, request=request)


@router.post("/origins/{user_id}/{origin_type}/{origin_id}/replace-term")
async def replace_origin_term(
    request: Request,
    user_id: str,
    origin_type: str,
    origin_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: rewrite one misheard word across one origin's stored facts
    (CQ #499, SS "fix a misheard word once", Scott 2026-10-29).

    Body is {"from", "to", "match_case"} and is NOT typed here. `from` is a
    Python keyword, so a schema would need an alias, and a missing one drops
    the key on this hop with both ends looking correct (the to_name shape).
    CQ reads an absent `match_case` as false, so a dropped one would quietly
    turn a case sensitive fix insensitive. CQ's 422 {code, message} and its
    whole echo (matches, patches_changed, entities_skipped with reasons, and
    the rest) pass through unchanged because SS compares that echo against
    its own count."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's origins")
    return await _cq_proxy(
        "POST",
        f"/v1/origins/{_subj(request, user_id)}/{origin_type}/{origin_id}/replace-term",
        body, request=request)


@router.post("/quilt/{user_id}/replace-term")
async def replace_quilt_term(
    request: Request,
    user_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: rewrite one misheard word across the user's WHOLE quilt
    (CQ #527, SS 2026-12-15, Scott's "core.ai" that should be "Kore.ai").
    The per-origin route above cannot reach items with no meeting and skips
    a name shared by several meetings; this one can.

    Body is {"from", "to", "match_case", "preview"}, untyped for the same
    reasons as replace_origin_term. `preview` matters most: CQ writes only
    when it is exactly false, so a dropped key turns the fix into a silent
    preview with both ends looking correct. CQ's echo and its 422 detail
    pass through whole."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy(
        "POST", f"/v1/quilt/{_subj(request, user_id)}/replace-term",
        body, request=request)


# --- Ledger triage (2026-08-07, SS Turn 4) ---
#
# SS's ledger flow ends in Done, Still live, or Let it go. `complete` is
# Done and already existed; `vouch` and `shelve` are the other two.
#
# These are real routes with their own ownership guard rather than entries
# on a generic passthrough, which is why CQ flagged them for us while they
# were still a design. Same shape as `complete` throughout: untyped
# optional body forwarded verbatim, CQ owns the contract, status codes pass
# through unchanged so the client sees CQ's answer and not our summary of
# it.


@router.post("/quilt/{user_id}/patches/{patch_id}/uncomplete")
async def uncomplete_quilt_patch(
    request: Request,
    user_id: str,
    patch_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: undo a completion.

    Missing until 2026-08-10 and found from a device rather than from
    either side's tests. CQ verified it against their own socket, which
    cannot see a route-table miss by construction: their socket answered
    200 while every client got a 404 from us, because we never carried the
    route.

    Worth naming why the additive-vocabulary rule did not cover this. That
    rule works for FIELDS because readers tolerate unknown keys, so a new
    one costs nothing until someone reads it. A ROUTE is the opposite: our
    edge has a table, and a path we do not carry 404s for everyone no
    matter what the origin does. Fields are additive at the reader, routes
    are additive only at the gateway.
    """
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy(
        "POST", f"/v1/quilt/{_subj(request, user_id)}/patches/{patch_id}/uncomplete", body, request=request)


@router.post("/quilt/{user_id}/patches/{patch_id}/vouch")
async def vouch_quilt_patch(
    request: Request,
    user_id: str,
    patch_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: the user says this item is still live.

    "Still live" is not "done" and not "ignore": it is the user asserting an
    item is real and current, which is what stops decay from quietly
    retiring something that still matters."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy("POST", f"/v1/quilt/{_subj(request, user_id)}/patches/{patch_id}/vouch", body, request=request)


@router.post("/quilt/{user_id}/patches/{patch_id}/shelve")
async def shelve_quilt_patch(
    request: Request,
    user_id: str,
    patch_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: the user says let this one go.

    Deliberately not a delete. Shelving is reversible (see the DELETE below),
    which is the whole reason it is a separate verb from completion: a user
    dismissing something they were never going to do should not be
    indistinguishable from a user finishing it."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy("POST", f"/v1/quilt/{_subj(request, user_id)}/patches/{patch_id}/shelve", body, request=request)


@router.delete("/quilt/{user_id}/patches/{patch_id}/shelve")
async def unshelve_quilt_patch(
    request: Request,
    user_id: str,
    patch_id: str,
    user: UserRecord = Depends(get_current_user),
    body: dict | None = Body(default=None),
):
    """Proxy: undo a shelve."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy("DELETE", f"/v1/quilt/{_subj(request, user_id)}/patches/{patch_id}/shelve", body, request=request)


# --- Connection management ---


class ConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    source_patch_id: str
    target_patch_id: str
    # `label`, not `relationship`. CQ's ConnectionCreate has always taken
    # `label` and silently discarded unknown fields, so sending the wrong
    # spelling wrote an unlabelled edge with a 200 back. CQ is changing that
    # to a 422 (2026-08-07), which turns a silent trap into a loud one.
    #
    # It has never fired: zero of 3,382 connections carry a NULL label,
    # because this route has no callers yet. Renamed while that is still
    # true, rather than after a client depends on the wrong name.
    label: str | None = None


@router.post("/quilt/{user_id}/connections")
async def create_connection(
    request: Request,
    user_id: str,
    body: ConnectionRequest,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: create a connection between two patches."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy("POST", f"/v1/quilt/{_subj(request, user_id)}/connections", body.model_dump(), request=request)


@router.delete("/quilt/{user_id}/connections")
async def delete_connection(
    request: Request,
    user_id: str,
    body: ConnectionRequest,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: delete a connection between two patches."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy("DELETE", f"/v1/quilt/{_subj(request, user_id)}/connections", body.model_dump(), request=request)


# --- Origin (meeting / session / note) management ---


class AssignProjectRequest(BaseModel):
    """Body SS sends on assign-project: {"project_id", "project_name"}
    (QuiltService, verbatim 2026-08-21).

    Until 2026-08-21 this model knew `project` and not `project_name`,
    so pydantic dropped SS's key on the floor, the forward carried
    project_id alone, and CQ answered 422 naming the field we had eaten:
    seven calls between 07-23 and 08-05, every one. SS logged the status
    and discarded the body, so the 422 was visible and the reason was
    not. The to_name shape again (rule 3): a field sent by the client
    and silently dropped by an unmodelled schema in the middle.

    `project` stays as an alias for any client that sent it; `project_name`
    is what CQ's model requires and what is forwarded.
    """
    model_config = ConfigDict(extra="allow")
    project_id: str
    project_name: str | None = None
    project: str | None = None  # legacy spelling, mapped onto project_name

    def display_name(self) -> str | None:
        return self.project_name if self.project_name is not None else self.project


@router.post("/origins/{user_id}/{origin_type}/{origin_id}/assign-project")
async def assign_origin_project(
    request: Request,
    user_id: str,
    origin_type: str,
    origin_id: str,
    body: AssignProjectRequest,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: reassign an origin's patches to a different project in Context Quilt.

    An "origin" generalizes CQ v1's input-unit scoping: a meeting, a practice
    session, a typed note, etc. This replaces the old /meetings/... endpoint,
    which is retained below as a deprecated alias.
    """
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's origins")
    # Built from model_dump so an unmodelled key survives the hop, THEN the
    # legacy alias is folded in. Hand-building this dict is what kept these
    # two routes dropping keys even after every model here allowed extras:
    # extra="allow" only helps a forward that actually carries model_dump().
    # CQ predicted exactly this when they asked for a behavioural test rather
    # than a config assertion, and the test caught it on its first run.
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    payload.pop("project", None)   # legacy spelling, mapped below, never sent
    payload.pop("project_name", None)
    if body.display_name() is not None:
        payload["project_name"] = body.display_name()
    return await _cq_proxy(
        "POST",
        f"/v1/origins/{_subj(request, user_id)}/{origin_type}/{origin_id}/assign-project",
        payload,
    request=request,
    )


@router.post("/meetings/{user_id}/{meeting_id}/assign-project")
async def assign_meeting_project(
    request: Request,
    user_id: str,
    meeting_id: str,
    body: AssignProjectRequest,
    user: UserRecord = Depends(get_current_user),
):
    """DEPRECATED — use /origins/{user_id}/meeting/{meeting_id}/assign-project.

    Retained for clients that haven't migrated. Translates to the origin-based
    path before forwarding to CQ (the old /v1/meetings endpoint was removed
    server-side in CQ v1).
    """
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's meetings")
    # Built from model_dump so an unmodelled key survives the hop, THEN the
    # legacy alias is folded in. Hand-building this dict is what kept these
    # two routes dropping keys even after every model here allowed extras:
    # extra="allow" only helps a forward that actually carries model_dump().
    # CQ predicted exactly this when they asked for a behavioural test rather
    # than a config assertion, and the test caught it on its first run.
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    payload.pop("project", None)   # legacy spelling, mapped below, never sent
    payload.pop("project_name", None)
    if body.display_name() is not None:
        payload["project_name"] = body.display_name()
    return await _cq_proxy(
        "POST",
        f"/v1/origins/{_subj(request, user_id)}/meeting/{meeting_id}/assign-project",
        payload,
    request=request,
    )


# --- Schema discovery ---


@router.get("/schema")
async def get_schema(request: Request,
                     user: UserRecord = Depends(get_current_user)):
    """Proxy: fetch GP's CQ manifest (types, connection labels, entity types).

    Clients use this to build UI data-driven (e.g., connection picker matrix).
    GP hits CQ's /v1/schema with its own server JWT and returns the result.
    """
    return await _cq_proxy("GET", "/v1/schema", request=request)


# --- Speaker rename (post-rename, SS flow: "Speaker 4" → "SriDev") ---


class RenameSpeakerRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    old_name: str
    new_name: str


@router.post("/quilt/{user_id}/rename-speaker")
async def rename_speaker(
    request: Request,
    user_id: str,
    body: RenameSpeakerRequest,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: rename a speaker in a user's quilt (creates the entity + rebuilds Redis index)."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy(
        "POST",
        f"/v1/quilt/{_subj(request, user_id)}/rename-speaker",
        body.model_dump(),
    request=request,
    )


# --- Speaker reassignment (merge speaker labels in specific meetings onto self or another person) ---


class FromLabel(BaseModel):
    model_config = ConfigDict(extra="allow")
    label: str
    meeting_id: str


class ReassignSpeakerRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    from_labels: list[FromLabel]
    to_self: bool | None = None
    to_person_id: str | None = None
    # A typed NAME, and whether to make a new person of it.
    #
    # Both were missing here while CQ and the client already spoke them,
    # so a name-only reassign was refused by US with a 422 and never
    # reached CQ. Their CONTESTED_NAME 409, which answers an ambiguous
    # name with ranked candidates, could not be produced on this route
    # at all. Found 2026-08-18 by POSTing a real request; the response
    # side looked perfect, because a response-side test cannot see a
    # request-side hole.
    to_name: str | None = None
    # NOT a target. A MODIFIER on to_name, sent WITH it on the retry
    # when the user picked "someone new" from the picker.
    create_new: bool | None = None
    # CQ #520 (2026-12-09): an idempotency key for SS's offline outbox, so a
    # resend of the same reassign is recognised rather than applied twice.
    # extra="allow" already carried it; named so the contract is written
    # down. The per-label client_id rides speaker-map, whose body is
    # untyped and forwarded verbatim.
    client_id: str | None = None


@router.post("/quilt/{user_id}/reassign-speaker")
async def reassign_speaker(
    request: Request,
    user_id: str,
    body: ReassignSpeakerRequest,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: reassign one or more speaker labels (scoped per-meeting) to the user (self)
    or another person.

    Each from_labels entry is {label, meeting_id} — meeting scoping prevents cross-meeting
    over-reassignment when diarization assigns the same generic label (e.g. "Speaker 3")
    to different real people across sessions.

    Body shape forwarded verbatim to CQ. CQ's response
    `{patches_updated, connections_updated, entities_merged, labels_skipped}` is returned
    unchanged. Validation here ensures exactly one target is set so malformed requests fail
    fast without a CQ round-trip.
    """
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    if not body.from_labels:
        raise HTTPException(status_code=422, detail="from_labels must not be empty")
    # Exactly one TARGET. `create_new` is deliberately not counted:
    # it modifies to_name and the someone-new retry sends BOTH, so
    # counting it would refuse that retry as ambiguous. That hole would
    # appear only on the second call and only for users who picked
    # "someone new", which is the kind of gap nobody finds by hand.
    _targets = sum(1 for t in (body.to_self, body.to_person_id, body.to_name)
                   if t)
    if _targets != 1:
        raise HTTPException(
            status_code=422,
            detail=("Provide exactly one of to_self=true, to_person_id "
                    "or to_name"),
        )
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    return await _cq_proxy(
        "POST",
        f"/v1/quilt/{_subj(request, user_id)}/reassign-speaker",
        payload,
    request=request,
    )


# --- Speaker map (declarative: a meeting's WHOLE label-to-person mapping) ---


@router.post("/quilt/{user_id}/speaker-map")
async def speaker_map(
    request: Request,
    user_id: str,
    body: dict | None = None,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: submit a meeting's complete speaker-label to person mapping.

    Declarative where reassign-speaker is imperative. The client sends the
    whole mapping as it now stands and CQ diffs it against what it holds.
    CQ chose that shape for two reasons worth knowing before anyone
    "simplifies" it into an operation: an undo has no correct inverse when
    expressed as an operation, and a declarative whole-state submit is
    idempotent, so a relabel path nobody has found yet fails by omission
    rather than by writing something false.

    Carried ahead of the client wiring because routes, unlike fields, are
    additive only at the gateway: a field CQ adds reaches the client through
    _cq_proxy untouched, but a path we do not carry 404s here while CQ's own
    socket answers, which reads as a client bug on their side.

    Body untyped and forwarded verbatim. CQ owns and validates the shape
    (`labels_are_complete`, and per label exactly one of to_person_id,
    to_name, to_self or to_nobody); modelling it here would silently drop
    anything they add later, which is the exact failure the people routes
    were built to avoid.
    """
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot modify another user's quilt")
    return await _cq_proxy(
        "POST",
        f"/v1/quilt/{_subj(request, user_id)}/speaker-map",
        body,
        query=request.url.query or None,
    request=request,
    )


# --- Prewarm ---


@router.post("/quilt/{user_id}/prewarm")
async def prewarm_quilt(
    request: Request,
    user_id: str,
    user: UserRecord = Depends(get_current_user),
):
    """Proxy: pre-warm CQ's Redis cache for this user at session start."""
    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot access another user's quilt")
    return await _cq_proxy("POST", f"/v1/prewarm?user_id={_subj(request, user_id)}", request=request)


# --- Graph visualization ---


@router.get("/quilt/{user_id}/graph")
async def get_quilt_graph(
    user_id: str,
    request: Request,
    format: str = "svg",
    user: UserRecord = Depends(get_current_user),
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: fetch user's quilt graph visualization from Context Quilt.

    Sets a 1-hour Cache-Control and a weak ETag based on the content hash so
    clients can issue conditional requests and get a cheap 304 Not Modified.
    """
    request_id = getattr(request.state, "request_id", "unknown")

    if user.id != user_id:
        raise HTTPException(status_code=403, detail="Cannot access another user's quilt")
    if format not in ("svg", "png", "html"):
        raise HTTPException(status_code=400, detail="Format must be 'svg', 'png', or 'html'")

    settings = get_settings()
    if not settings.cq_base_url:
        raise HTTPException(status_code=503, detail={
            "code": "service_unavailable",
            "message": "Context Quilt not configured",
            "request_id": request_id,
        })

    try:
        auth_headers = await cq._get_auth_headers()
        async with httpx.AsyncClient(base_url=settings.cq_base_url, timeout=15.0,
                                     transport=cq.connect_retry_transport()) as client:
            resp = await client.get(
                f"/v1/quilt/{_subj(request, user_id)}/graph",
                params={"format": format},
                headers=auth_headers,
            )
        if resp.status_code != 200:
            try:
                upstream_detail = resp.json().get("detail", resp.text)
            except Exception:
                upstream_detail = resp.text or "Context Quilt error"
            logger.error(
                "quilt_graph_upstream_error",
                extra={
                    "request_id": request_id,
                    "user_id": user_id,
                    "upstream_status": resp.status_code,
                    "upstream_detail": str(upstream_detail)[:500],
                },
            )
            raise HTTPException(status_code=resp.status_code, detail={
                "code": "upstream_error",
                "upstream": "cq",
                "message": str(upstream_detail)[:500],
                "request_id": request_id,
            })

        content_types = {"svg": "image/svg+xml", "png": "image/png", "html": "text/html"}
        content_type = content_types.get(format, "application/octet-stream")
        size = len(resp.content)
        logger.info("quilt_graph_proxy", extra={"user_id": user_id, "format": format, "bytes": size})

        # Weak ETag based on content hash — lets clients revalidate cheaply
        etag = f'W/"{hashlib.sha256(resp.content).hexdigest()[:16]}"'

        # Conditional request: client already has this version
        if if_none_match and if_none_match == etag:
            return Response(
                status_code=304,
                headers={
                    "ETag": etag,
                    "Cache-Control": "private, max-age=3600",
                },
            )

        return Response(
            content=resp.content,
            media_type=content_type,
            headers={
                "Content-Length": str(size),
                "X-Graph-Bytes": str(size),
                "ETag": etag,
                "Cache-Control": "private, max-age=3600",
            },
        )
    except HTTPException:
        raise
    except httpx.TimeoutException:
        logger.error("quilt_graph_timeout", extra={"request_id": request_id, "user_id": user_id})
        await _report_cq_incident(
            request, db, kind="timeout", request_id=request_id,
        )
        raise HTTPException(status_code=504, detail={
            "code": "upstream_timeout",
            "upstream": "cq",
            "message": "Context Quilt timeout",
            "request_id": request_id,
        })
    except Exception as e:
        logger.error("quilt_graph_unreachable", extra={"request_id": request_id, "user_id": user_id, "error": str(e)})
        await _report_cq_incident(
            request, db, kind="unreachable", request_id=request_id,
            error=str(e)[:300],
        )
        raise HTTPException(status_code=502, detail={
            "code": "upstream_unreachable",
            "upstream": "cq",
            "message": f"Context Quilt unreachable: {e}",
            "request_id": request_id,
        })


# --- People (Review's fourth segment) --------------------------------
#
# A Shoulder Surf Person is a projection of a CQ person entity keyed on
# CQ's entity_id, with CQ as the source of truth for identity. GP is the
# gateway: without these routes SS's first People call 404s here, which
# reads on their side as a client bug. CQ flagged that on 2026-08-03.
#
# Query strings are forwarded verbatim (since / confirmed / min_meetings /
# limit ride the list route). `since` is the one worth testing explicitly:
# dropping it does not error, it silently degrades a delta sync into a
# full one, which is the same class of bug that made every quilt poll
# return "+860 updated".
#
# Availability is the `people` entitlement, enabled for every tier today
# (Scott, 2026-08-02). Checked anyway so the dashboard toggle is real
# rather than decorative: flipping the row to disabled has to actually
# close the door, not just hide the tab.

_PEOPLE_FEATURE = "people"


async def _require_people(request: Request, user: UserRecord, user_id: str) -> None:
    """Shared guard: the caller owns this data and the feature is on."""
    if user.id != user_id:
        raise HTTPException(
            status_code=403, detail="Cannot access another user's people")
    from app.services.entitlements import entitlement_state
    configs = getattr(request.app.state, "remote_configs", None)
    if configs is None:
        # Config store unavailable. That is our problem, not the caller's,
        # and People is not a paid gate, so an absent matrix must not read
        # as "disabled" and lock everyone out. Same fail-open reasoning as
        # unrecognized X-App-ID in the config resolver.
        logger.warning("people_entitlement_skipped: remote_configs unavailable")
        return
    # effective_tier, not tier: simulated_tier or tier. Every other
    # entitlement check in this file reads it, and using the raw tier here
    # made People the one feature that ignores admin tier simulation, which
    # is exactly the tool you would reach for to test this gate.
    state = entitlement_state(configs, user.effective_tier, _PEOPLE_FEATURE,
                              _app(request))
    if state == "disabled":
        raise HTTPException(status_code=403, detail={
            "code": "feature_disabled",
            "feature": _PEOPLE_FEATURE,
            "message": "People is not available on this plan",
        })


@router.get("/people/{user_id}")
async def list_people(
    user_id: str,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: list the user's people. Carries since/confirmed/min_meetings/limit."""
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "GET", f"/v1/people/{_subj(request, user_id)}", query=request.url.query or None, request=request)


@router.post("/people/{user_id}/merge")
async def merge_people(
    user_id: str,
    request: Request,
    body: dict,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: merge two people into one entity."""
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "POST", f"/v1/people/{_subj(request, user_id)}/merge", body=body,
        query=request.url.query or None, request=request)


@router.post("/people/{user_id}/keep-separate")
async def keep_people_separate(
    user_id: str,
    request: Request,
    body: dict,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: record that two candidates are NOT the same person."""
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "POST", f"/v1/people/{_subj(request, user_id)}/keep-separate", body=body,
        query=request.url.query or None, request=request)


@router.post("/people/{user_id}/{entity_id}/confirm")
async def confirm_person(
    user_id: str,
    entity_id: str,
    request: Request,
    body: dict | None = None,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: confirm a person's identity."""
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "POST", f"/v1/people/{_subj(request, user_id)}/{entity_id}/confirm", body=body,
        query=request.url.query or None, request=request)


@router.post("/people/{user_id}/{entity_id}/rename")
async def rename_person(
    user_id: str,
    entity_id: str,
    request: Request,
    body: dict | None = None,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: change a person's display name.

    CQ has served this and we did not carry it, which is the uncomplete
    failure shape exactly: every device call 404s here while CQ's own
    socket answers 200. Found while pinning the people surface for
    not-a-person.

    A display-name update, not an identity operation: CQ keeps the
    entity_id, turns the old name into an alias so recall still matches
    it and future transcripts resolve to the same person, rewrites the
    person's active patches to the new name (rides the next delta), and
    vouches for the person, same reasoning as merge. The body is
    {"name": ..., "source": ...} and CQ owns the shape, so it forwards
    verbatim. Status codes pass through unchanged; the one worth knowing
    is 409 NAME_TAKEN, which means the new name already belongs to
    another person. That is a merge question, not something to retry."""
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "POST", f"/v1/people/{_subj(request, user_id)}/{entity_id}/rename", body=body,
        query=request.url.query or None, request=request)


@router.post("/people/{user_id}/{entity_id}/not-a-person")
async def mark_not_a_person(
    user_id: str,
    entity_id: str,
    request: Request,
    body: dict | None = None,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: mark an entity as not a person (ASR-garbage suppression).

    CQ archives the person patch if one exists, drops the entity from
    /v1/people and the recall entity index, and records a suppression
    against the surface form so the next transcript's diarization cannot
    mint the same garbage name back into the roster. Body is optional and
    forwarded verbatim; CQ owns the shape."""
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "POST", f"/v1/people/{_subj(request, user_id)}/{entity_id}/not-a-person", body=body,
        query=request.url.query or None, request=request)


@router.delete("/people/{user_id}/{entity_id}/not-a-person")
async def unmark_not_a_person(
    user_id: str,
    entity_id: str,
    request: Request,
    body: dict | None = None,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: lift a not-a-person suppression.

    Reversible on purpose: ASR garbage and a real person with an
    unfortunate transcription can collide, and an unfixable wrong answer
    is worse than a reversible one. The undo is a DELETE on the same
    path, same shape as shelve/unshelve, so a lift can never be mistaken
    for a repeat suppression."""
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "DELETE", f"/v1/people/{_subj(request, user_id)}/{entity_id}/not-a-person", body=body,
        query=request.url.query or None, request=request)


@router.post("/people/{user_id}/{entity_id}/descriptions/dismiss")
async def dismiss_person_description(
    user_id: str,
    entity_id: str,
    request: Request,
    body: dict | None = None,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: the user says the inferred description of this person is wrong.

    The gap this closes, from Scott's own card: a contact's STATED role had
    already won the precedence rule and the card correctly said "Stated, not
    inferred", so that half worked. But `entity_descriptions` had no status
    column and no write path, and a chat correction operates on
    `context_patches` and never reaches it. So the inferred series kept
    rendering under the right title with the wrong premise, and there was no
    way to say so.

    Body is optional and forwarded verbatim; CQ owns the shape. An absent
    note means "this is inaccurate"; a note means "correct this" and carries
    the user's own words, at which point CQ enqueues the correction on its
    own stream rather than calling back through here.
    """
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "POST",
        f"/v1/people/{_subj(request, user_id)}/{entity_id}/descriptions/dismiss",
        body=body, query=request.url.query or None, request=request)


@router.delete("/people/{user_id}/{entity_id}/descriptions/dismiss")
async def undismiss_person_description(
    user_id: str,
    entity_id: str,
    request: Request,
    body: dict | None = None,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: lift a description dismissal.

    Body is bound OPTIONAL rather than omitted even though CQ's DELETE takes
    none. A parameter that accepts nothing and something cannot be the reason
    a call fails, whereas binding no body at all would make a client that
    sends one for any reason (a retry helper, a middlebox, a future field)
    fail on the shape rather than on the intent. Same reasoning and same
    pair-shape as not-a-person and shelve/unshelve, so a lift can never be
    mistaken for a repeat dismissal.
    """
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "DELETE",
        f"/v1/people/{_subj(request, user_id)}/{entity_id}/descriptions/dismiss",
        body=body, query=request.url.query or None, request=request)


@router.post("/people/{user_id}")
async def create_person(
    user_id: str,
    request: Request,
    body: dict,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: create a person entity."""
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "POST", f"/v1/people/{_subj(request, user_id)}", body=body,
        query=request.url.query or None, request=request)


class _WovenDegraded(Exception):
    """Serve this body, but do not put it in a day-stable cache."""

    def __init__(self, body: dict):
        super().__init__("woven degraded")
        self.body = body


def _json_of(resp) -> dict:
    """Body of a JSONResponse as a dict.

    _cq_proxy returns a Response (which is what makes any response_model
    inert and is load-bearing elsewhere), so the caching layer has to unwrap
    it. A non-2xx is raised rather than cached: caching an error would pin a
    CQ blip to a user for a whole UTC day, which is the worst possible
    interaction with a day-stable key.
    """
    import json as _json_mod
    status = getattr(resp, "status_code", 200)
    raw = getattr(resp, "body", b"") or b"{}"
    try:
        parsed = _json_mod.loads(raw)
    except Exception:
        parsed = {}
    if status >= 400:
        raise HTTPException(status_code=status, detail=parsed or {
            "code": "woven_upstream", "message": "memory digest unavailable"})
    return parsed if isinstance(parsed, dict) else {"items": parsed}


# --- Woven memory digest (Memory Quilt.dc.html, §5) -----------------------
#
# Two reads. The client makes NO ranking decisions: CQ returns patches
# already pruned and ordered, index 0 strongest.
#
# GP's job here is caching and nothing else. In particular GP does NOT join
# meeting titles, durations or minute marks into the body, even though the
# spec's §5 asks for them. CQ deliberately serves no meeting titles (their
# doc 15 item 5) and keeps no transcript spans (their doc 21), and GP holds
# no meeting titles either: meeting_transcripts, meeting_reports and
# usage_log all carry meeting_id and none carry a title. Checked, not
# recalled.
#
# ⚠ meeting_shares DOES have title, meeting_date and duration_seconds and is
# the obvious shortcut. It is a trap. That row exists only when a user
# SHARED a meeting, so it covers a small self-selected subset and is a
# snapshot that goes stale on the first rename. Joining on it would return a
# real title for a handful of meetings and null for the rest, so "no title"
# and "never shared" become one observable. The device joins on
# source_meeting_id against its own MeetingRecord, which is where the title
# and durationSeconds actually live.


def _woven_meta(entry, stale: bool, cached: bool = True) -> dict:
    """The freshness envelope. ONE shape, on every response.

    `as_of` is present whether or not the digest is stale so the client
    renders one code path. The spec defines an "as of <date>" overline for
    the slow path; with stale-while-revalidate that path is the normal one,
    so a field that only appears when things go wrong would be the rarer
    case and therefore the less tested one.

    ⚠ The first version broke that rule in the branch below it. The degraded
    path built the envelope INLINE with an extra `cached` key the normal
    path did not have, and with `as_of: null`. Two shapes for one field, and
    the rarer one is the one a client gets wrong.

    The null was worse. SS parses `as_of` as a DAY, with a formatter pinned
    to en_US_POSIX/UTC because it is a machine day rather than a displayed
    one. A null throws their decoder, the fetch returns nil, and the screen
    falls back to the local builder, which ON A DEVICE IS INDISTINGUISHABLE
    FROM THE ROUTE BEING DARK. That is the lean-patch defect they had just
    fixed in their own decoder, reproduced in my field, and it would have
    made a genuinely good first deploy read to them as still dark.

    So: the same three keys always, and `as_of` never null. A degraded
    answer was fetched just now and simply not stored, which makes today the
    honest day for it.

    ⚠ `cached` means "an entry EXISTED before this request", not "a body was
    returned". It defaulted to True and only the degraded branch passed False,
    so a cold miss that had just been computed still claimed to be cached.
    SS caught it on 2026-09-08 by reading the field against a real deploy:
    the first read after the cache was emptied said cached=true. The field is
    exactly what someone reaches for to answer "did the eviction work", and it
    would have told them no. Callers now pass the pre-call state explicitly.
    """
    return {
        "as_of": _woven.as_of(entry) if entry is not None else _woven.today_iso(),
        "stale": stale,
        "cached": cached,
    }


def _woven_limit(raw: str | None) -> int:
    """Coerce, never 4xx.

    CQ made `window` fall back rather than reject, on the grounds that a
    typo in a query param must not cost a user their memory tab on a browse
    surface. The same argument applies to `limit`, and a plain `int`
    annotation here would have FastAPI 422 the request before CQ's
    tolerance ever ran. Their leniency would have been defeated by my
    signature.

    ⚠ The CEILING MUST TRACK CQ'S, and did not. CQ moved to 1..60 while
    this still said 6, so a client asking for 30 was not REJECTED here, it
    was SILENTLY CLAMPED to 6: a 200 carrying the wrong page size, which is
    the quieter failure. Neither end could see it. SS gets a valid-looking
    response and CQ never sees the 30, so the cap on the middle hop is
    invisible from both ends and has to be checked against the partner's
    published range rather than chosen independently here.
    """
    try:
        n = int(str(raw))
    except (TypeError, ValueError):
        return 6
    return max(1, min(60, n))


def _woven_offset(raw: str | None) -> int:
    """Same leniency as `_woven_limit`, for the same reason.

    An unreadable offset pages to the start rather than 422ing, because a
    typo must not cost the user the tab. Negative clamps to CQ's floor of 0.
    """
    try:
        return max(0, int(str(raw)))
    except (TypeError, ValueError):
        return 0


@router.get("/memory/woven")
async def woven_home(
    request: Request,
    window: str = "7d",
    limit: str = "6",
    offset: str = "0",
    project_id: str | None = None,
    project: str | None = None,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """The home digest: lifetime totals plus a windowed patch selection.

    Two time bases in one response, which is easy to get wrong in the
    direction that guts the screen. Read off the design: the header says
    "SINCE MARCH · 41 MEETINGS" and "2,770 things you'd have forgotten",
    which are ALL-TIME, while the grid under "THIS WEEK'S PATCHES" is the
    `window`. So total_memories, meetings_count and since are lifetime and
    only `patches` is windowed. CQ owns producing both; GP only passes the
    window through and must not let it leak onto the totals.
    """
    await _require_people(request, user, user.id)
    n = _woven_limit(limit)
    off = _woven_offset(offset)

    # ⚠ A RENAME ACROSS THE HOP, made explicit rather than done silently.
    #
    # The §5 spec spells this `project`; CQ's endpoint takes `project_id`.
    # That is the misnaming half of the typed-hop class, which is the half
    # with no instrument, so it is not something to paper over in a query
    # string. Both spellings are accepted here and BOTH are forwarded under
    # CQ's name, but the VALUE must be an id either way: forwarding a
    # project NAME as `project_id` would return an empty digest with a 200,
    # which is the silent shape this whole class keeps taking.
    scope = project_id or project

    q = f"window={window}&limit={n}&offset={off}"
    if scope:
        q += f"&project_id={scope}"

    # ⚠ `offset` MUST be in the cache key. Forwarding it while keying
    # without it RELOCATES the bug it fixes rather than closing it: page two
    # asks CQ correctly, then gets served page one out of this cache. Still
    # a 200, still six correct-looking tiles, still a scroll that never
    # advances, and now the evidence is on neither hop.
    k = _woven.key(user.id, "home", window, str(n), str(off), scope)

    async def _fetch() -> dict:
        resp = await _cq_proxy(
            "GET", f"/v1/quilt/{_subj(request, user.id)}/woven", query=q, request=request)
        body = _json_of(resp)
        # A DEGRADED answer must not be pinned for a UTC day.
        #
        # CQ returns project_known null when their existence check FAILED,
        # deliberately, so an error can never accuse a real project of not
        # existing. That makes null-with-a-filter the same kind of answer as
        # a 5xx: honest, and not something to cache day-stable. Caching it
        # would turn one transient blip into a whole day of "we could not
        # tell", which is the same anti-pattern as caching an error, and it
        # interacts especially badly with a key that only rolls at midnight.
        #
        # null with NO filter is normal and cacheable: there was nothing to
        # check.
        if scope and body.get("project_known", "absent") is None:
            raise _WovenDegraded(body)
        return body

    # Whether an entry EXISTED before this call. `cached` is a claim about
    # provenance, and only this can answer it: get_or_refresh returns
    # (body, stale) and a cold miss is indistinguishable from a fresh hit in
    # that pair. Found 2026-09-08 by SS reading the field against a real
    # deploy: every successful response said cached=true, including the first
    # read after the cache was emptied, which had just been computed.
    was_cached = _woven.peek(k) is not None
    try:
        body, stale = await _woven.get_or_refresh(k, _fetch)
    except _WovenDegraded as d:
        # Serve it, do not store it. The user still gets their tiles.
        return JSONResponse(content={
            **d.body,
            "_freshness": _woven_meta(None, stale=False, cached=False),
        })
    entry = _woven.peek(k)
    return JSONResponse(content={
        **body, "_freshness": _woven_meta(entry, stale, cached=was_cached)})


@router.get("/memory/meetings/{meeting_id}/woven")
async def woven_meeting(
    meeting_id: str,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """One meeting's patches.

    Cached on the same day-stable key as the home digest rather than the
    spec's 24h TTL, for the same reason: the property wanted is stability
    within a session, and a clock-based TTL delivers movement instead. A
    meeting's patch set is also far more static than the home ranking, so
    this is the cheap side of the decision.

    ⚠ CQ returns these in CAPTURE ORDER, not ranked, and GP must not
    reorder them. The screen exists to walk a meeting as it happened; a
    ranked timeline is a different screen that nobody asked for. This
    handler passes the array through untouched and there is a test on it,
    because "sort the patches" is an obvious-looking improvement.
    """
    await _require_people(request, user, user.id)
    k = _woven.key(user.id, "meeting", meeting_id)

    async def _fetch() -> dict:
        resp = await _cq_proxy(
            "GET",
            f"/v1/quilt/{_subj(request, user.id)}/meetings/{meeting_id}/woven", request=request)
        return _json_of(resp)

    was_cached = _woven.peek(k) is not None
    body, stale = await _woven.get_or_refresh(k, _fetch)
    entry = _woven.peek(k)
    return JSONResponse(content={
        **body, "_freshness": _woven_meta(entry, stale, cached=was_cached)})


@router.get("/people/{user_id}/network")
async def get_people_network(
    user_id: str,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: fetch the user's relationship network graph (design 13b).

    Carried BEFORE CQ's side deploys (their PR is open, not yet merged),
    per the standing rule uncomplete taught: routes are additive only at
    the gateway, so GP goes first, and a 404 from this path until CQ
    ships is upstream's answer passing through, not a route-table miss
    here.

    Response is a JSON envelope ({"version", "computed_at", "caps",
    "nodes", "edges", "clusters", "positions"}); CQ owns the shape and
    it passes through unmodified. computed_at can be an explicit null
    (not yet computed), which is a real answer, never a key to strip.
    Gated exactly like the sibling people reads: _require_people runs
    before any upstream call, same free People lane, no new entitlement
    mapping. The route takes no query parameters and forwards none.

    Declared before GET /people/{user_id}/{entity_id} so `network` is a
    literal segment, not an entity_id. Today both would build the same
    upstream path by accident; the ordering keeps that an intent, not a
    coincidence, when either route changes.
    """
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "GET", f"/v1/people/{_subj(request, user_id)}/network", request=request)


@router.get("/people/{user_id}/{entity_id}")
async def get_person(
    user_id: str,
    entity_id: str,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: fetch one person, with the meetings/commitments attached.

    Declared after the literal-segment POST routes above so `merge` and
    `keep-separate` are never swallowed by `{entity_id}`. They are POSTs
    and this is a GET, so there is no live conflict today; the ordering is
    insurance against someone adding a GET /merge later.
    """
    await _require_people(request, user, user_id)
    return await _cq_proxy(
        "GET", f"/v1/people/{_subj(request, user_id)}/{entity_id}",
        query=request.url.query or None, request=request)


# --- Alignment Layer (CQ #20, 2026-08-23) ----------------------------------
#
# Scott's direction via CQ: the Alignment Layer (Claude Design project
# e6ee7ae8). CQ's phase 1 is merged and deployed (their main 54b5037,
# contract docs/architecture/20-alignment-layer.md). Four routes, all
# app-authenticated like People, additive, and the chat context flow is
# untouched.
#
# Two things the contract makes load bearing and this proxy already does,
# stated so nobody "tidies" them away: the 409 and 422 BODIES are the
# contract (NOT_CONFIRMABLE, SHARED_TEXT_REJECTED carrying the term,
# CORRECTION_CONFLICT carrying existing and proposed), and _cq_proxy
# forwards CQ's status and JSON body unchanged, so a client can act on
# them. And every array (supersedes, impact, evidence, history) keeps
# its order, because _null_non_finite rebuilds lists in place and nothing
# else touches the body. Nothing in any response is private; CQ never
# selects the one private column, so there is nothing here to strip.
#
# Gated on the `alignment` entitlement, enabled for every tier, checked
# anyway for the same reason People is: so the dashboard toggle closes the
# door rather than hiding the tab.

_ALIGNMENT_FEATURE = "alignment"


async def _require_alignment(request: Request, user: UserRecord, user_id: str) -> None:
    if user.id != user_id:
        raise HTTPException(
            status_code=403, detail="Cannot access another user's alignment")
    from app.services.entitlements import entitlement_state
    configs = getattr(request.app.state, "remote_configs", None)
    if configs is None:
        logger.warning("alignment_entitlement_skipped: remote_configs unavailable")
        return
    state = entitlement_state(configs, user.effective_tier, _ALIGNMENT_FEATURE,
                              _app(request))
    if state == "disabled":
        raise HTTPException(status_code=403, detail={
            "code": "feature_disabled",
            "feature": _ALIGNMENT_FEATURE,
            "message": "Alignment is not available on this plan",
        })


@router.get("/alignment/{user_id}/meetings/{origin_id}")
async def alignment_meeting_card(
    user_id: str,
    origin_id: str,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: the meeting card. `events: []` means no card, and that is a
    200 with an empty list, never a 404, so a client can tell "nothing
    happened in this meeting" from "the route is missing"."""
    await _require_alignment(request, user, user_id)
    return await _cq_proxy(
        "GET", f"/v1/alignment/{_subj(request, user_id)}/meetings/{origin_id}",
        query=request.url.query or None, request=request)


@router.get("/alignment/{user_id}/projects/{project_id}")
async def alignment_project_record(
    user_id: str,
    project_id: str,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: the project record (current_directions, awaiting_confirmation,
    history, direction_change_count, cumulative_impact, definitions)."""
    await _require_alignment(request, user, user_id)
    return await _cq_proxy(
        "GET", f"/v1/alignment/{_subj(request, user_id)}/projects/{project_id}",
        query=request.url.query or None, request=request)


@router.post("/alignment/{user_id}/events/{event_id}/confirm")
async def alignment_confirm_event(
    user_id: str,
    event_id: str,
    request: Request,
    body: dict | None = None,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: confirm an event. Body {confirmed_by, on_behalf} forwarded
    verbatim; CQ owns the shape. 409 NOT_CONFIRMABLE passes through with
    its body."""
    await _require_alignment(request, user, user_id)
    return await _cq_proxy(
        "POST", f"/v1/alignment/{_subj(request, user_id)}/events/{event_id}/confirm",
        body=body, query=request.url.query or None, request=request)


@router.post("/alignment/{user_id}/events/{event_id}/correct")
async def alignment_correct_event(
    user_id: str,
    event_id: str,
    request: Request,
    body: dict | None = None,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Proxy: correct an event. Body {statement, reason, corrected_by,
    rationale?} forwarded verbatim. 422 SHARED_TEXT_REJECTED (carries
    `term`) and 409 CORRECTION_CONFLICT (carries `existing` and
    `proposed`) pass through with their bodies, which IS the contract."""
    await _require_alignment(request, user, user_id)
    return await _cq_proxy(
        "POST", f"/v1/alignment/{_subj(request, user_id)}/events/{event_id}/correct",
        body=body, query=request.url.query or None, request=request)
