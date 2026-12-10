import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# Hard wall-clock ceiling for /v1/chat SSE streams. After this, we cancel
# the upstream task, emit a stream_timeout SSE error event, log a row in
# usage_log with status="timeout", and close the connection. Without this
# cap, a slow-trickle upstream could keep the connection open indefinitely
# (httpx's per-operation read timeout doesn't bound total wall-clock).
_CHAT_STREAM_WALL_CLOCK_SECONDS = 180

# What the research half of a search-backed build costs, in seconds.
# Measured 2026-08-16 on the same artifact and model: 169.7s and 183.0s
# without research, 255.0s with four web searches. Every per-artifact
# estimate we hold was measured on a build alone, so this is the piece
# none of them can see.
#
# It is one number rather than a per-artifact one on purpose: the work
# is the model reading search results, which scales with the question
# rather than with the document being produced. Revisit it against
# measurements, not intuition.
SEARCH_PHASE_SECONDS = 85

# How often the generation transport emits a progress tick. Named rather
# than inlined so a test can drive a real tick without sleeping five
# seconds: with it inlined, a stubbed turn returns before the first tick
# and every assertion about `phase` passes against an EMPTY list, which
# is a test that cannot fail and therefore is not evidence.
_PROGRESS_TICK_SECONDS = 5

# The research leg's brief. It researches and reports; it does not build.
#
# Point 2 is the one that earns its place. The failure that reaches a
# user is not a wrong fact, it is a confident sentence with nothing
# behind it: an outside reviewer of one of our generated comparison
# documents found the worst defect was a whole topic missing that the
# source material plainly called for, asserted around rather than
# flagged. A model that cannot go back and look may not say it wanted
# to. So we ask for the gaps by name, while it still has the tool.
_RESEARCH_SYSTEM_PROMPT = (
    "Research the request below. Do NOT write the document. This is the "
    "research step; a separate step builds the file from what you find.\n\n"
    "Search the web, then write a findings brief with three parts:\n\n"
    "1. WHAT YOU FOUND. Specific facts a document could be built on, "
    "each with the source it came from. Prefer primary and current "
    "sources. If a fact you found contradicts the material you were "
    "given, say both and say which is current.\n\n"
    "2. WHAT YOU COULD NOT CONFIRM. What you looked for and did not "
    "find, or found only weak support for. Name it plainly. A gap you "
    "name is useful. A gap you paper over becomes a confident wrong "
    "sentence in the finished document.\n\n"
    "3. WHAT IS MISSING FROM THE ASK. Anything the material clearly "
    "calls for that nobody asked about. If the material mentions "
    "something the document would be incomplete without, say so here.\n\n"
    "Do not pad and do not summarise the request back. Facts with "
    "sources, then the gaps."
)


def _research_findings_block(text: str) -> str:
    """Hand the findings to the build, and tell it the tool is gone.

    The last sentence is load bearing. The build leg has no search tool
    any more, so a model that treats a gap as something it can go and
    fix will instead fill it from nothing.
    """
    return (
        "\n\n--- RESEARCH FINDINGS ---\n"
        + text
        + "\n--- END RESEARCH FINDINGS ---\n"
        "Use these findings where they apply. You cannot search again, "
        "so where the findings say something could not be confirmed, do "
        "not assert it: leave the row out, or include it and set its "
        "source to 'Not stated'. Never present an unconfirmed thing as "
        "established."
    )

from app.services import unlocks as unlocks_service
from app.services.app_registry import is_default_app as _app_registry_is_default  # noqa: E402
from app.services import meeting_title as _meeting_title  # noqa: E402
_title_modes = _meeting_title.TITLE_PROMPT_MODES

# How long the stream may stay silent before we emit a progress heartbeat.
# Lets a client keep an honest "still working" indicator alive through the
# pre-first-token gap (model thinking / queued / running web_search) without
# us fabricating a completion fraction we can't actually know.
_STREAM_HEARTBEAT_SECONDS = 10

# Post-stream bookkeeping tasks still running. A client that disconnects
# cancels the SSE generator; the rows a billed call owes are written on these
# tasks instead, which the generator only awaits through a shield.
_STREAM_BOOKKEEPING: set = set()


def _with_recall_echo(content: dict, hook_results: dict) -> dict:
    """Carry the recall echo on an envelope that returns BEFORE the model call.

    A generation offer is composed after the CQ hook has already run and
    sent a recall leg, but it returns early, so `after_llm` never runs and
    the `recall` field never reaches the client. CQ read exactly that
    absence on 2026-09-06 and could have concluded no recall happened on a
    turn where one did; a field that is present on ordinary turns and
    silently absent on one class of turn is worse than no field. Only the
    envelopes that LOOK like an ordinary chat turn to the client need it
    (a paywall block is visibly not an answer).
    """
    echo = (hook_results.get("context_quilt") or {}).get("recall_echo")
    if echo is not None and isinstance(content, dict) and "recall" not in content:
        return {**content, "recall": echo}
    return content


async def _log_guard_retry(usage_tracker, db, user_id, retry_body, retry, start,
                           kind: str, resolved: bool, app_id, pricing=None) -> None:
    """One row for a guard's retry call, with the RETRY's own tokens.

    The N-400 guards below run after step 9 has already logged the first
    call as `success`, so the row they used to write before retrying was
    that same first call a second time, and a retry that resolved was
    never logged at all (Scott's run f0a763cc t_004 and t_006, 2026-10-14:
    two identical rows each, and ~8 s of model time on no row). The wall
    is measured from the request's start, so it is the time she waited.
    """
    if retry is None:
        return
    # Cost the retry's own tokens (Scott's 1.0.2 run, 2026-11-19, t_011: the
    # retry row logged estimated_cost_usd NULL, so every guard retry was
    # missing from spend totals and the anonymous allowance, which sums
    # usage_log). Only the first call is costed at step 7.
    if pricing is not None and getattr(pricing, "is_loaded", False) and retry.cost is None:
        retry.cost = pricing.calculate_cost(
            provider=retry_body.provider, model=retry_body.model, usage=retry.usage,
            input_tokens=retry.input_tokens, output_tokens=retry.output_tokens)
    await usage_tracker.log_usage(
        db, user_id, retry_body, retry,
        int((time.monotonic() - start) * 1000),
        status=f"{kind}_retry" if resolved else f"{kind}_retry_failed",
        app_id=app_id,
    )


def _strip_json_code_fence(text: str) -> str:
    """Unwrap a response that is wholly a ```code fence``` wrapping valid JSON.

    Several managed JSON call types tell the model "no code fences," but it
    often wraps the object anyway (```json … ```), forcing the client to
    strip it. We do it server-side instead. Content-driven and conservative:
    we only unwrap when the ENTIRE response is a single fenced block whose
    inner content parses as JSON, so prose/markdown answers (which may contain
    a legitimate code block, or be a non-JSON brief) are never altered.
    """
    if not text:
        return text
    s = text.strip()
    if not (s.startswith("```") and s.endswith("```")):
        return text
    inner = s[3:-3].strip()
    # The opening fence may carry a language tag on its own first line
    # (```json). Drop it only when it looks like a tag, not the start of JSON.
    if "\n" in inner:
        first, rest = inner.split("\n", 1)
        ft = first.strip()
        if ft and " " not in ft and "{" not in ft and "[" not in ft:
            inner = rest
    inner = inner.strip()
    try:
        json.loads(inner)
    except Exception:
        return text
    return inner


import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.models.chat import ChatRequest, ChatResponse
from app.models.user import UserRecord
from app.services import context_quilt as cq
from app.services import key_scope
from app.services import receipt_verification
from app.services.interviewer_lanes import INTERVIEWER_CALL_TYPES
from app.services.allocation_reset import compute_next_reset, lazy_reset_if_due
from app.services.locale_injection import output_language_subtag
from app.services.entitlements import entitlement_state, resolved_features

router = APIRouter()


_PROJECT_CHAT_FALLBACK_TEASER = (
    "Project Chat is a Plus feature. "
    "Upgrade to ask AI questions across all your meetings in this project."
)


def _project_chat_teaser_response(request: Request) -> JSONResponse:
    """Build a canned upsell response when Project Chat is in teaser state.

    No LLM call, no allocation charge. Localized teaser_response is read
    from feature_definitions.project_chat in the active locale's tiers
    config; falls back to features.yml; finally to a hardcoded English
    string. Response shape mirrors a normal chat response so iOS renders
    the text as a regular AI bubble.
    """
    from app.routers.config import _parse_accept_language

    locale = _parse_accept_language(request.headers.get("Accept-Language"))
    configs = request.app.state.remote_configs
    localized_name = f"tiers.{locale}" if locale else None

    teaser_text: str | None = None
    for slug in (localized_name, "tiers"):
        if slug and slug in configs:
            pc = configs[slug].get("feature_definitions", {}).get("project_chat", {})
            if pc.get("teaser_response"):
                teaser_text = pc["teaser_response"]
                break

    if not teaser_text:
        feature_config = request.app.state.feature_config
        pc = feature_config.features.get("project_chat")
        if pc and pc.teaser_response:
            teaser_text = pc.teaser_response

    if not teaser_text:
        teaser_text = _PROJECT_CHAT_FALLBACK_TEASER

    headers = {"X-Locale-Resolved": locale or "en"} if locale else {}
    return JSONResponse(
        content={
            "text": teaser_text,
            "input_tokens": 0,
            "output_tokens": 0,
            "model": "ghostpour-canned",
            "provider": "ghostpour",
            # Sentinel — distinct from "standard" / "advanced" so iOS can
            # render server-generated upsell bubbles differently from real
            # AI responses. May later be split from "standard" at the badge
            # level if free-tier UX diverges further.
            "ai_tier": "free",
            "usage": {},
            "cost": {"total_cost": 0.0, "input_cost": 0.0, "output_cost": 0.0},
        },
        headers=headers,
    )


def _enforce_meeting_context_gate(
    remote_configs: dict, prompt_mode: str | None, meeting_id: str | None
) -> None:
    """Server-side enforcement of the protected-prompts context gate.

    When a `protected-prompts*` config has `requireMeetingContext: true`
    AND the requested prompt_mode is listed with `requiresContext: true`,
    require a non-empty meeting_id. Otherwise, raise 403.

    Iterates over all `protected-prompts*` configs (locale variants) so the
    gate works regardless of which locale the client's prompt name belongs
    to. The kill switch is per-config — flipping en/es/ja independently
    lets us roll out the gate per-locale if needed.
    """
    if not prompt_mode:
        return  # no prompt mode → nothing to gate
    if meeting_id:
        return  # context present → allowed regardless of gate state

    for slug, cfg in remote_configs.items():
        if "protected-prompts" not in slug:
            continue
        if not cfg.get("requireMeetingContext"):
            continue
        for mode in cfg.get("defaultPromptModes", []):
            if mode.get("name") == prompt_mode and mode.get("requiresContext"):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "context_required",
                        "message": (
                            f"Prompt mode '{prompt_mode}' requires meeting "
                            "context. Send a meeting_id with this request."
                        ),
                    },
                )


def _apply_routed_model(body: ChatRequest, resolved: str | None) -> ChatRequest:
    """Put a resolved routing value onto the request, splitting the prefix.

    `_resolve_model_routing` returns the config's own string, which is
    `"<provider>/<model>"` in every routing row we ship. The provider
    gets that split off and set separately, because the model field goes
    onto the wire verbatim.

    This exists because two of the three call sites did the split inline
    and the third did not. That one assigned the whole string, so the
    contract lane sent `model: "anthropic/claude-sonnet-4-6"` and
    Anthropic answered `400 The requested model is not available` —
    measured live 2026-08-16 on the first turn that ever reached the
    lane. Same resolution, three copies, one of them wrong: worth a
    function rather than a fourth copy.
    """
    if not resolved:
        return body
    provider, _, model = resolved.partition("/")
    if model:
        return body.model_copy(update={"provider": provider, "model": model})
    if resolved != body.model:
        return body.model_copy(update={"model": resolved})
    return body



def _apply_routed_thinking(request: Request, body: ChatRequest) -> ChatRequest:
    """The resolved routing row's lane settings onto the request.

    Three keys, all owned by GP and all set from the row:

    - `thinking`: Scott, 2026-10-21, live Copilot taps (`query`,
      `query_follow_up`) run with the least thinking their model allows.
      On his EMIDS interview the default put the first word at 7 to 15 s
      (b0f5628255c3: 14.7 s, 1,572 output tokens for a five-second card).
      "disabled" is the existing lane value and already means the floor per
      model (anthropic_thinking_block): off on Sonnet 5, `between_tools` on
      Sonnet 5.5, no block at effort low on Opus 5.5.
    - `max_tokens`: an output floor for the lane (see the note at the
      bottom of this function).
    - `reasoning`: the effort level, which wins over the client's pick.
      Scott, 2026-10-21: TR's Copilot surface runs on Sonnet 5.5 at effort
      low (TR's replay: first word about 1 s against 6 to 10 s).

    Set from the row that WON, never from call_type, so a ProjectChat or
    PostMeetingChat send that arrives as call_type=query keeps its surface
    row's setting. A later re-route (artifact generation) to a row with no
    setting removes the one this function put there, so the Copilot lane's
    setting never rides into a document build.
    """
    row = getattr(request.state, "routed_row", None) or {}
    update = {}
    for key in ("thinking", "reasoning"):
        lane = row.get(key)
        state_key = f"routed_{key}"
        placed = getattr(request.state, state_key, None)
        if lane:
            setattr(request.state, state_key, lane)
            update[key] = lane
        elif placed is not None and getattr(body, key) == placed:
            setattr(request.state, state_key, None)
            update[key] = None
    # `max_tokens`: a FLOOR for the lane, never a lowering. A new Plus user's
    # 53-minute meeting on 2026-12-01 had two live summaries stop on the
    # 4,096 default (f7c58f036526, 0e9e2d5ad81e): the summary is rewritten in
    # full every ten minutes so it grows with the meeting, and Sonnet 5's
    # thinking (about 1,500 tokens each time) spends the same budget. The
    # client sends no cap, so the row is the only place to raise it.
    floor = row.get("max_tokens")
    placed = getattr(request.state, "routed_max_tokens", None)
    if isinstance(floor, int) and not isinstance(floor, bool) and floor > 0:
        if (body.max_tokens or 0) < floor:
            request.state.routed_max_tokens = floor
            update["max_tokens"] = floor
    elif placed is not None and body.max_tokens == placed:
        request.state.routed_max_tokens = None
        update["max_tokens"] = None
    return body.model_copy(update=update) if update else body


def _app(request) -> str | None:
    """The calling app's id, for entitlement resolution.

    Entitlements are per app (Scott, 2026-09-02): a shared SIWA identity does
    not mean shared feature access. An absent id resolves to the default
    app's matrix, which is the flat file, i.e. today's answer.
    """
    return getattr(request.state, "app_id", None)

def _resolve_model_routing(
    request: Request, body: ChatRequest, tier, tier_name: str
) -> str | None:
    """Resolve which model to use for an 'auto' request.

    Looks up the model-routing config (editable via admin dashboard):
      apps.<app_id>.call_types.<call_type>.models.<tier_name> → model

    Two-stage lookup:

    1. **Surface-aware preference** — when `prompt_mode` identifies a
       chat surface (ProjectChat / PostMeetingChat), prefer the
       surface's dedicated dial. Within a surface, follow-ups use the
       `<surface>_follow_up` row when iOS sends the matching
       `call_type`; otherwise the first-send dial. This lets the
       dashboard dial each (surface × first/follow-up) cell
       independently without requiring iOS to send an exotic
       call_type for every send.

    2. **Direct call_type lookup** — for surfaces without a dedicated
       prompt_mode (Copilot / freeform / TR app), use the call_type
       row as-is. This is also the fallback when the surface dial
       above doesn't have an entry for the tier.

    Falls back to `tier.default_model` if neither lookup finds a row.

    See `docs/wire-contracts/model-routing-call-types.md` for the
    iOS-side spec.
    """
    configs = request.app.state.remote_configs
    routing = configs.get("model-routing", {}).get("apps", {})
    # Cleared on every resolution, so a tier-default fallback carries no
    # lane setting from an earlier row on the same request.
    request.state.routed_row = None

    if not routing:
        return tier.default_model

    app_id = getattr(request.state, "app_id", "unknown")
    call_type = body.get_meta("call_type")
    prompt_mode = body.get_meta("prompt_mode")
    app_config = routing.get(app_id, {})
    if not app_config:
        return tier.default_model

    call_types_cfg = app_config.get("call_types", {})

    def _model_from_row(row_name: str) -> str | None:
        row = call_types_cfg.get(row_name)
        if not row:
            return None
        models = row.get("models", {})
        model = models.get(tier_name) or models.get("default")
        if model:
            # The row that won, for its lane settings (_apply_routed_thinking).
            request.state.routed_row = row
        return model

    # 0. Artifact generation is its own dial (Scott 2026-08-15) and is
    #    deliberately checked BEFORE the surface preference, because a
    #    surface row would otherwise swallow it: the artifact call
    #    carries the originating prompt_mode, so PostMeetingChat would
    #    resolve meeting_chat and the dial would be unreachable. The
    #    model that WRITES the artifact is a different choice from the
    #    model that answers the chat, and dialing one should never move
    #    the other.
    if call_type == "artifact_generation":
        model = _model_from_row("artifact_generation")
        if model:
            return model
        # No row for this tier: fall through rather than dying, so a
        # half-configured dial degrades to the surface model.

    # 0.5. An explicit client surface (`metadata.surface`, TR e916be4:
    #    "copilot", "job_chat", "session_chat") picks a `<call_type>@<surface>`
    #    row when one exists. The `@` keeps it from ever colliding with a
    #    real call_type such as query_follow_up. No row, or no surface (every
    #    TR build before e916be4), falls through to the routing below
    #    unchanged.
    surface_name = body.get_meta("surface")
    if call_type and isinstance(surface_name, str) and surface_name:
        model = _model_from_row(f"{call_type}@{surface_name}")
        if model:
            return model

    # 1. Surface-aware preference. Each surface has a (first, follow_up)
    #    pair of dials; iOS picks which by setting `call_type` to the
    #    follow-up name. If iOS hasn't migrated yet, the follow-up name
    #    won't match and we fall through to the first-send dial — which
    #    preserves PR #161 behavior for legacy clients sending
    #    call_type=query inside ProjectChat.
    surface_dials = {
        "ProjectChat": ("project_chat", "project_chat_follow_up"),
        "PostMeetingChat": ("meeting_chat", "meeting_chat_follow_up"),
    }
    surface = surface_dials.get(prompt_mode)
    if surface is not None:
        first_row, follow_up_row = surface
        # Documents upgrade the turn (decided 2026-07-10): a send carrying
        # the documents field resolves through the surface's FIRST-SEND dial
        # even when iOS marks it a follow-up. Reading a document is
        # first-class work — and the cheap follow-up lane's provider-side
        # PDF page ceiling is lower than the served passthrough caps assume,
        # so document turns must ride the full-model lane for the caps to
        # stay coherent.
        # Confirmed generation turns upgrade the turn too (same coherence
        # rule): the artifact's quality rides the first-send lane, not
        # whatever lane the follow-up happened to be on.
        if (call_type == follow_up_row and not body.documents
                and not body.get_meta("generation_confirmed")):
            model = _model_from_row(follow_up_row)
            if model:
                return model
            # Follow-up row missing this tier — defensive fallback to the
            # surface's first-send dial rather than silently routing to
            # the unrelated `query` row.
        model = _model_from_row(first_row)
        if model:
            return model
        # Surface row exists but has no entry for this tier; fall through
        # to direct call_type lookup so the request still resolves.

    # 2. Direct call_type lookup (Copilot / freeform / TR / fallback).
    if call_type:
        model = _model_from_row(call_type)
        if model:
            return model

    return tier.default_model


# MARK: - StoreKit Receipt Verification


class VerifyReceiptRequest(BaseModel):
    """What Shoulder Surf actually sends, which is not what we used to model.

    Four fields below (`current_transaction_id`, `payment_mode`,
    `purchase_date`, `expiration_date`) were on the wire from the client
    for months and declared nowhere here, so pydantic dropped every one
    of them without a sound. That is the `to_name` shape from rule 3: SS
    saw a correct send, we saw a complete request, and the loss lived
    only in the gap between them. `current_transaction_id` is the one
    that cost us, because its absence is why the per-renewal id and the
    original id were the same value written into two columns.
    """

    product_id: str              # e.g., "com.example.myapp.sub.ultra.monthly"
    transaction_id: str          # StoreKit `Transaction.originalID`
    current_transaction_id: str | None = None  # StoreKit `Transaction.id`, this renewal
    signed_transaction: str | None = None  # JWS; the only field Apple actually signs
    offer_type: str | None = None  # "introductory" for free trial, None for paid
    offer_price: float | None = None  # 0.00 for free trial; SS sends payment_mode instead
    payment_mode: str | None = None  # StoreKit offer payment mode, e.g. "freeTrial"
    purchase_date: str | None = None  # ISO-8601, from the signed transaction
    expiration_date: str | None = None  # ISO-8601, from the signed transaction
    is_trial: bool | None = None  # Explicit trial flag from client (preferred over inference)
    offer_id: str | None = None  # ASC offer reference (StoreKit transaction.offer.id),
    # per-pool redemption attribution (Apple never exposes the redeemed code string)


async def _resolve_storekit_environment(
    db: aiosqlite.Connection, user_id: str, verified_environment: str | None
) -> str | None:
    """"Production" | "Sandbox" | None for a verify-receipt purchase.

    Until 2026-08-02 this path recorded no environment at all, so every
    TestFlight purchase it wrote was indistinguishable from a real one and
    landed in MRR.

    The fix for that read the environment off the signed transaction, and
    its comment said "the client already sends it". The client has never
    sent it: `signed_transaction` appears nowhere in the Shoulder Surf
    codebase, so that branch had not run once, and every `environment`
    recorded on a verify_receipt row to date is this fallback inferring
    it from an EARLIER event rather than measuring this one. Scott's
    08-28 row reads "Production" purely because his trial's EXPIRED
    notification, hours earlier, was.

    So the argument is now the caller's verified value, and the fallback
    is explicitly a guess of last resort. When the enforcement dial is on
    there is no guessing left to do.
    """
    from app.services.subscriptions import UNVERIFIED, XCODE
    if verified_environment in ("Production", "Sandbox", UNVERIFIED, XCODE):
        return verified_environment
    row = await (await db.execute(
        "SELECT environment FROM subscription_events "
        "WHERE user_id = ? AND environment IS NOT NULL "
        "ORDER BY recorded_at DESC LIMIT 1", (user_id,))).fetchone()
    return row["environment"] if row else None


# Map StoreKit product IDs to tier names
PRODUCT_TO_TIER: dict[str, str] = {}  # Populated from tier config at startup


async def _placeholder_report_count(db: aiosqlite.Connection, user_id: str) -> int:
    """Count canned (budget-blocked) meeting reports for this user.
    Surfaced on /v1/verify-receipt so iOS can prompt regen for the most
    recent placeholder right after upgrade without scanning the meeting
    list. Cheap query (single integer)."""
    cursor = await db.execute(
        """SELECT COUNT(*) AS n FROM meeting_reports
           WHERE user_id = ? AND report_status = 'placeholder_budget_blocked'""",
        (user_id,),
    )
    row = await cursor.fetchone()
    return int(row["n"] or 0) if row else 0


@router.post("/verify-receipt")
async def verify_receipt(
    body: VerifyReceiptRequest,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Verify a StoreKit 2 transaction and upgrade the user's tier.

    Called by the iOS app after a successful purchase or on app launch
    when checking currentEntitlements.

    This used to say it trusted `product_id` from the authenticated
    client, and that "full server-side JWS verification can be added in
    v0.3". On 2026-08-28 the bill arrived: an Xcode run against the local
    StoreKit configuration file granted Pro and booked $14.99 of MRR for
    a purchase Apple has no record of. See `receipt_verification` for the
    evidence and the reasoning.

    Now: the identity of the transaction comes from something Apple
    signed whenever the client sends one, an implausible id can never
    overwrite a good one, and refusing unverifiable receipts outright is
    a served dial waiting on the Shoulder Surf build that sends the JWS.
    """
    tier_config = request.app.state.tier_config

    # Build product-to-tier map from config (lazy init)
    global PRODUCT_TO_TIER
    if not PRODUCT_TO_TIER:
        for name, tier in tier_config.tiers.items():
            for product_id in tier.all_product_ids.values():
                if product_id:
                    PRODUCT_TO_TIER[product_id] = name

    # Who says this transaction happened. Apple, if the client sent a JWS
    # we can chain to Apple's root AND that names one of our bundle ids;
    # otherwise the client's own word, marked as such. Resolved BEFORE
    # the product lookup, because which product was bought is part of
    # what Apple signed.
    identity = receipt_verification.resolve_identity(
        body, get_settings(), request.app.state.remote_configs)

    # WHICH product was bought, not merely THAT something was. When Apple
    # signed the transaction its productId is the answer and it overrides
    # the client's claim. Skipping this would leave the hole the
    # signature was meant to close: a caller could present a genuine,
    # fully verifiable Plus receipt while sending product_id for Pro, and
    # verification would confirm a real purchase happened right up to the
    # moment we granted the tier they named instead of the one they
    # bought. Verify the property, do not just carry it around.
    _effective_product_id = body.product_id
    if identity.verified and identity.product_id:
        _effective_product_id = identity.product_id
        if identity.product_id != body.product_id:
            logger.warning(
                "verify-receipt: client claimed product %s but Apple signed %s "
                "for user %s; using Apple's",
                body.product_id, identity.product_id, user.id)

    # One-time unlocks (Scott 2026-10-13) are per-user features, not tiers.
    # They never reach the subscription code below, which writes the ONE
    # subscription slot (users.original_transaction_id) and the allocation.
    # A paid unlock is granted only on a transaction Apple signed for us: the
    # client's word is never enough, whatever the subscription dial says.
    _unlocks = unlocks_service
    if _unlocks.is_unlock_product(_effective_product_id) or (
            not identity.verified and _unlocks.is_unlock_product(body.product_id)):
        if not (identity.verified and identity.product_id
                and (identity.transaction_id or identity.original_transaction_id)):
            raise HTTPException(status_code=400, detail={
                "code": "signed_transaction_required",
                "message": "An unlock needs the signed transaction (JWS)."})
        res = await _unlocks.record(
            db, user_id=user.id,
            transaction_id=identity.transaction_id or identity.original_transaction_id,
            original_transaction_id=identity.original_transaction_id,
            product_id=identity.product_id, environment=identity.environment,
            purchased_at=body.purchase_date, source="verify_receipt",
            price_paid=identity.money.get("price_paid"), currency=identity.money.get("currency"))
        return res

    # An app's own plan (Tech Rehearsal, 2026-11-30) is not a tier either.
    # It is written to app_entitlements and never reaches the subscription
    # code below, which writes users.tier and the ONE SS subscription slot;
    # TR shares the user row, so that would hand a TR buyer an SS plan. Like
    # an unlock it is granted only on a transaction Apple signed, whatever
    # the subscription dial says: the client's word is never enough.
    from app.routers.config import load_apps as _load_apps_plan
    from app.services import app_entitlements
    _plan_app = (app_entitlements.app_for_product(_load_apps_plan(), _effective_product_id)
                 or (None if identity.verified else
                     app_entitlements.app_for_product(_load_apps_plan(), body.product_id)))
    if _plan_app:
        if getattr(request.state, "app_id", None) != _plan_app:
            raise HTTPException(status_code=400, detail={
                "code": "wrong_app",
                "message": "This product belongs to a different app."})
        if not (identity.verified and identity.product_id and identity.original_transaction_id):
            raise HTTPException(status_code=400, detail={
                "code": "signed_transaction_required",
                "message": "A plan needs the signed transaction (JWS)."})
        _ent_row = await app_entitlements.record(
            db, app_id=_plan_app, user_id=user.id,
            original_transaction_id=identity.original_transaction_id,
            product_id=identity.product_id, expires_at=identity.expires_at,
            trial=app_entitlements.is_trial(identity.money),
            environment=identity.environment, transaction_id=identity.transaction_id,
            source="verify_receipt")
        # The charge, into the per-app ledger the revenue reads use (qa-ux,
        # 2026-12-08). Same row Apple's notification writes, so whichever
        # arrives first records it and the other is a duplicate.
        try:
            from app.services import app_purchases as _plan_ledger
            _pp = identity.money.get("price_paid")
            await _plan_ledger.record_plan_charge(
                db, app_id=_plan_app, bundle_id=None,
                transaction_id=identity.transaction_id,
                original_transaction_id=identity.original_transaction_id,
                product_id=identity.product_id,
                price_milli=(int(round(_pp * 1000)) if _pp is not None else None),
                currency=identity.money.get("currency"),
                purchased_at=identity.purchased_at,
                purchased_at_signed=identity.verified and bool(identity.purchased_at),
                environment=identity.environment, app_account_token=None)
        except Exception as e:
            logger.warning("verify-receipt: plan charge record failed (app=%s): %s", _plan_app, e)
        _ent_plan = await app_entitlements.plan_for(db, user, _plan_app)
        logger.info("verify-receipt: %s plan user=%s product=%s plan=%s expires=%s env=%s",
                    _plan_app, user.id[:8], identity.product_id, _ent_plan,
                    identity.expires_at, identity.environment)
        return app_entitlements.read_back(_plan_app, _ent_plan, _ent_row)

    # Look up tier for this product
    new_tier_name = PRODUCT_TO_TIER.get(_effective_product_id)
    if not new_tier_name:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown product ID: {_effective_product_id}",
        )

    new_tier = tier_config.tiers[new_tier_name]
    old_tier_name = user.tier

    if identity.reject_reason:
        # Never silent. A machine decision nobody sees is unexamined, and
        # this exact field going bad sat unnoticed for six days.
        logger.warning(
            "verify-receipt: unusable transaction identity user=%s reason=%s",
            user.id, identity.reject_reason)
        try:
            from app.services.alerting import report_incident
            await report_incident(
                db,
                category="receipt_unverified",
                subject=str(user.id),
                details={
                    "user_id": user.id,
                    "reason": identity.reject_reason,
                    "verified": identity.verified,
                    "product_id": body.product_id,
                    "claimed_transaction_id": body.transaction_id,
                    # The one certificate a refused single-certificate
                    # chain carried: the value to list as trusted if it
                    # is one of the team's Xcode StoreKit Test certs.
                    **({"cert_sha256": identity.cert_sha256}
                       if identity.cert_sha256 else {}),
                },
                from_addr=get_settings().alert_email_from,
            )
        except Exception as e:
            logger.warning("receipt_unverified alert failed (non-fatal): %s", e)

    from app.services import plan_moves
    if receipt_verification.require_signed_transaction(
            request.app.state.remote_configs, get_settings()):
        # Builds before 1.17 send no JWS at all. Ask Apple about the id
        # they named before refusing. ONLY when nothing was signed: a JWS
        # that was present and refused is never rescued this way (the
        # lookup checks the request for one itself). And only
        # when no OTHER account holds the transaction, because a lookup
        # proves the subscription exists, not that this caller bought it.
        if (not identity.verified and identity.original_transaction_id
                and not await plan_moves.holders(
                    db, identity.original_transaction_id, user.id)):
            _confirmed = await receipt_verification.confirm_unsigned_with_apple(
                identity, body, get_settings())
            if _confirmed is not None:
                logger.info(
                    "verify-receipt: unsigned claim confirmed by Apple lookup "
                    "user=%s environment=%s", user.id[:8], _confirmed.environment)
                identity = _confirmed
        # An Xcode identity needs no Apple id: its first local transaction
        # is numbered 0, and the signature already proved who made it.
        if not identity.verified or not (
                identity.original_transaction_id or identity.is_xcode):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "receipt_unverified",
                    "message": "This purchase could not be verified with Apple.",
                    "reason": identity.reject_reason or "no_signed_transaction",
                },
            )

    # An EXPIRED transaction is not a purchase (2026-12-09). A client
    # re-sent the Apple-signed transaction of a free offer code that
    # Apple had expired ten days earlier; the signature verified, nothing
    # read expiresDate, and the account went back to Pro with $14.99
    # booked, while Apple held no new transaction. Seven grants like it
    # since September. A signature proves Apple issued the transaction,
    # not that it is still in force, so a past expiry asks Apple about
    # the subscription as it stands NOW: entitled (a renewal the client
    # did not send, or billing grace) goes on, anything else is refused.
    # A refusal never moves the account's plan, in either direction; it is
    # answered 200 with the plan the account already has (see below).
    if identity.verified and not identity.is_xcode and receipt_verification.is_expired(
            identity.expires_at):
        _now_state = None
        if identity.original_transaction_id:
            try:
                from app.services import app_store_server_api as _assa
                _now_state = await _assa.get_subscription_state(
                    identity.original_transaction_id)
            except Exception as e:  # fails closed: an expired receipt is not granted
                logger.warning("verify-receipt: Apple lookup for an expired "
                               "transaction failed: %s", e)
        if not (_now_state and _now_state.get("entitled")):
            logger.warning(
                "verify-receipt: refused an expired transaction user=%s product=%s "
                "expired=%s apple_entitled=%s", user.id[:8], identity.product_id,
                identity.expires_at,
                None if _now_state is None else bool(_now_state.get("entitled")))
            # Answered as the plan the account already has, the same 200 a
            # replay after a plan_conflict merge gets, and NOT a 400: shipped
            # SS builds queue every non-200 for replay and show a verify
            # failure, and the launch sweep re-sends this transaction at
            # every start (SS Dev, read in SubscriptionManager.swift,
            # 2026-12-09), so a 400 would be a failure notice per launch.
            _cur_tier = tier_config.tiers.get(user.tier)
            return {
                "status": "ok",
                "old_tier": user.tier,
                "new_tier": user.tier,
                "is_trial": bool(user.is_trial),
                "monthly_limit_usd": _cur_tier.monthly_cost_limit_usd if _cur_tier else -1,
                "allocation_resets_at": user.allocation_resets_at,
                "kept_existing_plan": True,
                "moved_from_other_account": False,
                "reason": "transaction_expired",
                "expires_at": identity.expires_at,
                "placeholder_report_count": await _placeholder_report_count(db, user.id),
            }
        logger.info("verify-receipt: expired transaction, but Apple says the "
                    "subscription is entitled now user=%s", user.id[:8])

    # StoreKit environment, so this purchase can be told apart from a
    # TestFlight one downstream (revenue reporting, purchase alerts).
    _environment = await _resolve_storekit_environment(
        db, user.id, identity.environment)

    # The id Apple's server notifications are matched on, and the id of
    # this particular renewal. They are NOT the same value: storing the
    # original in both columns is what made `transaction_id='0'` and
    # `original_transaction_id='0'` look like two facts when they were
    # one fact written twice.
    _otid = identity.original_transaction_id
    _txn_id = identity.transaction_id or _otid
    # What goes on the event row, which is the signed payload's own ids.
    _event_otid = _otid
    if identity.is_xcode:
        # A local StoreKit configuration numbers its transactions per
        # device (0, 1, 2). That is never the id Apple's notifications are
        # matched on, and two test devices both holding "1" are not one
        # purchase, so it is recorded on the event and never bound to the
        # account, detached from another, or used to move a plan.
        _otid = None

    # A transaction a plan_conflict merge left behind never replaces this
    # account's plan. Scott ruled the existing Apple account WINS: when a
    # signed-out buyer signs in to an Apple account that already has its own
    # plan, the anonymous purchase stays on the closed anonymous account.
    # But StoreKit replays that purchase from the Apple account half a second
    # after sign-in, and without this the replay moved it here and applied
    # it: prod 2026-09-26 20:15:26Z, Scott's own Pro became a sandbox Plus
    # trial. The merge recorded the transaction, so the replay is recognised
    # and answered with the plan the account already has.
    _conflict = None
    if _otid:
        _conflict = await (await db.execute(
            "SELECT 1 FROM anonymous_merges WHERE into_user_id = ? AND plan_conflict = 1 "
            "AND original_transaction_id = ? LIMIT 1", (user.id, _otid))).fetchone()
    if not _conflict and not identity.verified:
        # A receipt nobody signed never moves a paid plan DOWN. Prod
        # 2026-12-04 16:40:23Z: two seconds after a plan_conflict merge the
        # device replayed its Plus with a signature GP refuses, so it carried
        # no id for the guard above, and Scott's Pro became Plus. The app
        # posts every current entitlement at each launch (SS Dev, read in
        # SubscriptionManager.checkCurrentEntitlements, 2026-12-08), so no
        # time window after the merge covers it. A real downgrade arrives
        # signed, or as Apple's own notice at renewal.
        _rank = {"free": 0, "plus": 1, "pro": 2, "admin": 3}
        if _rank.get(new_tier_name, 0) < _rank.get(user.tier, 0):
            _conflict = ("unverified_lower",)
    if _conflict:
        logger.info("verify-receipt: kept the existing plan for user=%s; %s", user.id[:8],
                    "an unverified receipt asked for a lower plan"
                    if _conflict[0] == "unverified_lower"
                    else "the transaction belongs to a plan_conflict merge")
        _cur_tier = tier_config.tiers.get(user.tier)
        return {
            "status": "ok",
            "old_tier": user.tier,
            "new_tier": user.tier,
            "is_trial": bool(user.is_trial),
            "monthly_limit_usd": _cur_tier.monthly_cost_limit_usd if _cur_tier else -1,
            "allocation_resets_at": user.allocation_resets_at,
            "kept_existing_plan": True,
            "moved_from_other_account": False,
            "placeholder_report_count": await _placeholder_report_count(db, user.id),
        }

    # Detect free trial. When Apple signed the transaction, its offer fields
    # decide and the client's flag is not read (QA D5, 2026-12-08): a client
    # sending is_trial=false on a signed FREE_TRIAL got the paid tier's
    # unlimited allocation, and re-posting the same receipt flipped a trial
    # to paid. Unsigned claims keep the old order: the client's flag, then
    # inference from the offer it describes.
    _signed_offer = identity.verified and bool(identity.money)
    if _signed_offer:
        from app.services.subscriptions import is_signed_trial
        is_trial = is_signed_trial(identity.money.get("offer_type"),
                                   identity.money.get("offer_discount_type"),
                                   identity.money.get("price_paid"))
        if body.is_trial is not None and bool(body.is_trial) != is_trial:
            logger.warning(
                "verify-receipt: client is_trial=%s disagrees with Apple's signed offer "
                "(offer_type=%s discount=%s) user=%s; Apple's word kept",
                body.is_trial, identity.money.get("offer_type"),
                identity.money.get("offer_discount_type"), user.id[:8])
    elif body.is_trial is not None:
        is_trial = body.is_trial
    else:
        is_trial = (
            body.offer_type == "introductory"
            and (body.offer_price is None or body.offer_price == 0)
        )
    # Offer-code redemptions are NOT trials (2026-07-28: gifted Pro
    # accounts showed "Trial Usage" with the $5.10 trial cap). StoreKit
    # reports a free offer code's payment mode as freeTrial, so the
    # client's is_trial flag arrives true; the offer reference name is
    # the tell. Only Apple's INTRODUCTORY offer is a genuine trial: an
    # offer-code period is a paid-tier entitlement at $0, entitled to
    # the tier's normal budget and label. Cost guardrail for gifted
    # accounts is the whale alert, not the trial cap.
    if is_trial and body.offer_id and body.offer_type != "introductory":
        logger.info(
            "verify-receipt: offer-code redemption (%s) unmarked as trial",
            body.offer_id)
        is_trial = False

    now = datetime.now(timezone.utc)

    # Determine if this is an idempotent re-verification or a real state change.
    # Reset allocation ONLY on:
    #   - New subscription (tier changed)
    #   - Trial → paid conversion
    # Do NOT reset on:
    #   - Re-verification of existing tier (SS calls this on every app launch)
    #   - Trial → trial (same state, just a periodic re-check)
    tier_changed = old_tier_name != new_tier_name
    trial_to_paid = user.is_trial and not is_trial
    is_state_change = tier_changed or trial_to_paid

    # Cross-account dedup: clear original_transaction_id from any OTHER user
    # row currently holding this transaction_id before binding it here.
    # Reachable via SS receipt-replay when a queued receipt lands under a
    # different signed-in JWT than the one it was originally verified under
    # (account switch on same device, or anon-purchase → later sign-in to a
    # different account). Without this, two rows hold the same id and the
    # apple-notifications webhook lookup only updates one of them.
    # Guarded on a plausible id: with `'0'` in hand this statement would
    # have cleared the id off every OTHER user who had also been given a
    # `'0'`, turning one bad row into a widening blast radius.
    # Read who else holds it BEFORE it detaches: a verified transaction moves
    # the plan off them (app/services/plan_moves.py), applied below once this
    # user's plan is written.
    _plan_holders = await plan_moves.holders(db, _otid, user.id)
    # Only a transaction the caller HELD moves a plan off another account.
    _may_move_plan = identity.verified and not identity.via_lookup
    if _otid:
        await db.execute(
            "UPDATE users SET original_transaction_id = NULL "
            "WHERE original_transaction_id = ? AND id != ?",
            (_otid, user.id),
        )

    # This verify claims the transaction — close any open orphan alert
    # for it. SS's deferred receipt-replay can land hours or days after
    # the assn_unmatched alert legitimately fired (their queue drains on
    # next sign-in); that late arrival is the alert healing, not a fresh
    # incident. Best-effort: alert bookkeeping never breaks a verify.
    if _otid:
        try:
            from app.services.alerting import resolve_incident
            await resolve_incident(db, "assn_unmatched", str(_otid))
        except Exception:
            logger.warning(
                "assn_unmatched auto-resolve failed for txn %s (non-fatal)",
                _otid)

    if is_trial:
        # Trial: use trial_cost_limit_usd, 7-day period
        trial_limit = new_tier.trial_cost_limit_usd or new_tier.monthly_cost_limit_usd

        if is_state_change:
            # New trial — reset allocation and set trial window
            resets_at = (now + timedelta(days=7)).isoformat()
            trial_end = resets_at
            await db.execute(
                """UPDATE users SET
                    tier = ?,
                    monthly_cost_limit_usd = ?,
                    monthly_used_usd = 0,
                    overage_balance_usd = 0,
                    allocation_resets_at = ?,
                    updated_at = ?,
                    simulated_tier = NULL,
                    simulated_exhausted = 0,
                    is_trial = 1,
                    trial_start = ?,
                    trial_end = ?,
                    original_transaction_id = COALESCE(?, original_transaction_id)
                   WHERE id = ?""",
                (
                    new_tier_name, trial_limit, resets_at, now.isoformat(),
                    now.isoformat(), trial_end, _otid, user.id,
                ),
            )
            # Zero Memory capture quota counter on Free → trial upgrade so
            # the new subscriber doesn't start with stale counts that
            # would surface on the first capture.
            if old_tier_name == "free":
                from app.services.memory_capture_quota import zero_memory_quota_on_tier_change
                await zero_memory_quota_on_tier_change(db, user.id)
            asyncio.create_task(cq.notify_tier_change(
                user_id=user.id,
                old_tier=old_tier_name,
                new_tier=new_tier_name,
                event_type="trial_start",
                offer_id=body.offer_id,
                environment=_environment,
            ))
            # History log: a trial start is a subscription in Apple's eyes (an
            # introductory offer), so it marks the user as no longer a "new
            # subscriber" for offer-code eligibility. Revenue for the trial
            # period is $0.
            try:
                from app.services import subscriptions as subs
                await subs.record_subscription_event(
                    db, user_id=user.id, event_type="subscribed", subtype="trial",
                    from_tier=old_tier_name, to_tier=new_tier_name,
                    product_id=_effective_product_id, transaction_id=_txn_id,
                    original_transaction_id=_event_otid,
                    source="verify_receipt", price_usd=0.0,
                    environment=_environment,
                    offer_id=body.offer_id, **identity.money,
                )
            except Exception as e:
                logger.warning("subscription_event (trial) record failed: %s", e)
        else:
            # Idempotent re-verification — only update limit, txn_id, and timestamp.
            # Preserve monthly_used_usd, allocation_resets_at, trial_start, trial_end.
            await db.execute(
                """UPDATE users SET
                    monthly_cost_limit_usd = ?,
                    updated_at = ?,
                    is_trial = 1,
                    original_transaction_id = COALESCE(?, original_transaction_id)
                   WHERE id = ?""",
                (trial_limit, now.isoformat(), _otid, user.id),
            )
        await db.commit()

        # A verified receipt (even an idempotent re-verify) means this user has
        # a subscription, so mark the eligibility cache. Undated: don't overwrite
        # a known first_subscribed_at; reconcile fills the real date from Apple.
        try:
            from app.services import subscriptions as subs
            await subs.mark_ever_subscribed(db, user.id)
        except Exception as e:
            logger.warning("mark_ever_subscribed (trial) failed: %s", e)

        # A verified transaction held elsewhere moves here now, before the
        # read-back, so a carried period end is what the response reports.
        _moved = await plan_moves.move_plan(
            db, _plan_holders, user.id, _may_move_plan, request.app.state.tier_config,
            otid=_otid)
        # Read back the preserved allocation_resets_at for the response
        cursor = await db.execute(
            "SELECT allocation_resets_at, trial_end FROM users WHERE id = ?",
            (user.id,),
        )
        row = await cursor.fetchone()
        return {
            "status": "ok",
            "old_tier": old_tier_name,
            "new_tier": new_tier_name,
            "is_trial": True,
            "moved_from_other_account": _moved,
            "trial_end": row["trial_end"] if row else None,
            "monthly_limit_usd": trial_limit,
            "allocation_resets_at": row["allocation_resets_at"] if row else None,
            "placeholder_report_count": await _placeholder_report_count(db, user.id),
        }

    # Paid subscription (or trial-to-paid conversion)
    if is_state_change:
        # Real upgrade/downgrade/conversion — reset allocation. The Apple
        # webhook will keep allocation_resets_at aligned with Apple's
        # billing on subsequent renewals; this initial value is the
        # 1-month fallback used until the first DID_RENEW lands.
        resets_at = compute_next_reset(now).isoformat()
        await db.execute(
            """UPDATE users SET
                tier = ?,
                monthly_cost_limit_usd = ?,
                monthly_used_usd = 0,
                overage_balance_usd = 0,
                searches_used = 0,
                generations_used = 0,
                allocation_resets_at = ?,
                updated_at = ?,
                simulated_tier = NULL,
                simulated_exhausted = 0,
                is_trial = 0,
                trial_start = NULL,
                trial_end = NULL,
                original_transaction_id = COALESCE(?, original_transaction_id)
               WHERE id = ?""",
            (
                new_tier_name, new_tier.monthly_cost_limit_usd, resets_at,
                now.isoformat(), _otid, user.id,
            ),
        )
        if trial_to_paid:
            event_type = "trial_to_paid"
        else:
            tier_rank = {"free": 0, "plus": 1, "pro": 2, "admin": 3}
            event_type = (
                "upgrade"
                if tier_rank.get(new_tier_name, 0) >= tier_rank.get(old_tier_name, 0)
                else "downgrade"
            )
        asyncio.create_task(cq.notify_tier_change(
            user_id=user.id,
            old_tier=old_tier_name,
            new_tier=new_tier_name,
            event_type=event_type,
            offer_id=body.offer_id,
            environment=_environment,
        ))
        # History log: record the paid state change (new sub, trial conversion,
        # upgrade, or downgrade). Re-verifications (no state change) are skipped
        # so the log isn't spammed on every app launch.
        try:
            from app.services import subscriptions as subs
            _rank = {"free": 0, "plus": 1, "pro": 2, "admin": 3}
            # A trial converting on the same tier is the first paid period,
            # the same event Apple's DID_RENEW reports, so it is labelled
            # "renewed" on both paths. The dashboard's `paid` count keys on
            # renewed/upgraded; "subscribed" here left a conversion seen only
            # by this path reading as not paid.
            if old_tier_name in ("free", None):
                _sub_evt = "subscribed"
            elif new_tier_name == old_tier_name:
                _sub_evt = "renewed"
            elif _rank.get(new_tier_name, 0) > _rank.get(old_tier_name, 0):
                _sub_evt = "upgraded"
            else:
                _sub_evt = "downgraded"
            await subs.record_subscription_event(
                db, user_id=user.id, event_type=_sub_evt,
                subtype="conversion" if trial_to_paid else None,
                from_tier=old_tier_name, to_tier=new_tier_name,
                product_id=_effective_product_id, transaction_id=_txn_id,
                original_transaction_id=_event_otid,
                source="verify_receipt",
                environment=_environment,
                offer_id=body.offer_id, **identity.money,
            )
        except Exception as e:
            logger.warning("subscription_event (paid) record failed: %s", e)
    else:
        # Idempotent re-verification — preserve allocation state
        await db.execute(
            """UPDATE users SET
                monthly_cost_limit_usd = ?,
                updated_at = ?,
                is_trial = 0,
                original_transaction_id = COALESCE(?, original_transaction_id)
               WHERE id = ?""",
            (
                new_tier.monthly_cost_limit_usd, now.isoformat(),
                _otid, user.id,
            ),
        )
    await db.commit()

    # A verified paid receipt (incl. idempotent re-verify) means this user is a
    # subscriber — mark the eligibility cache. Undated so it won't overwrite a
    # known first_subscribed_at; reconcile backfills the real date from Apple.
    try:
        from app.services import subscriptions as subs
        await subs.mark_ever_subscribed(db, user.id)
    except Exception as e:
        logger.warning("mark_ever_subscribed (paid) failed: %s", e)

    # Read back preserved allocation_resets_at
    _moved = await plan_moves.move_plan(
        db, _plan_holders, user.id, _may_move_plan, request.app.state.tier_config,
            otid=_otid)
    cursor = await db.execute(
        "SELECT allocation_resets_at FROM users WHERE id = ?",
        (user.id,),
    )
    row = await cursor.fetchone()
    resets_at = row["allocation_resets_at"] if row else None

    return {
        "status": "ok",
        "old_tier": old_tier_name,
        "new_tier": new_tier_name,
        "is_trial": False,
        "moved_from_other_account": _moved,
        "monthly_limit_usd": new_tier.monthly_cost_limit_usd,
        "allocation_resets_at": resets_at,
        "placeholder_report_count": await _placeholder_report_count(db, user.id),
    }


async def _apple_signed_trial(db: aiosqlite.Connection, user_id: str,
                              product_id: str | None) -> bool | None:
    """Whether Apple's signed offer on this user's subscription to
    `product_id` is a trial, or None when GP holds nothing Apple said about
    it (no row, or a row written from an unsigned claim, whose offer and
    price stay NULL). Trial: an introductory offer (offerType 1) whose
    discount is FREE_TRIAL or whose charge is 0, the #1288 rule."""
    if not product_id:
        return None
    row = await (await db.execute(
        "SELECT offer_type, offer_discount_type, price_paid FROM subscription_status "
        "WHERE user_id = ? AND product_id = ? ORDER BY checked_at DESC LIMIT 1",
        (user_id, product_id))).fetchone()
    if not row:
        return None
    offer_type, discount, price = row[0], row[1], row[2]
    if offer_type is None and price is None:
        return None
    from app.services.subscriptions import is_signed_trial
    return is_signed_trial(offer_type, discount, price)


class SyncSubscriptionRequest(BaseModel):
    """Sent by iOS app on launch to reconcile subscription state."""
    active_product_id: str | None = None  # Current entitlement, or null if none
    is_trial: bool = False


@router.post("/sync-subscription")
async def sync_subscription(
    body: SyncSubscriptionRequest,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Reconcile the user's tier with their current StoreKit entitlement.

    Called by the iOS app on every launch. Handles:
    - Subscription cancelled: active_product_id is null → downgrade to free
    - Subscription active: active_product_id set → verify tier matches
    - Trial state: is_trial flag from StoreKit
    """
    tier_config = request.app.state.tier_config
    now = datetime.now(timezone.utc)

    # An app with its own plan (Tech Rehearsal) has no say over the SS tier
    # on the row it shares: its "no active product" would otherwise take the
    # same person's ShoulderSurf Plus or Pro to free. Its plan state is
    # GET /v1/entitlement.
    from app.routers.config import load_apps as _load_apps_sync
    from app.services import app_entitlements as _app_ent
    _sync_app = getattr(request.state, "app_id", None)
    if _app_ent.products(_load_apps_sync(), _sync_app):
        return {"status": "ok", "action": "none", "tier": user.tier,
                "warning": "app_has_its_own_plan"}

    if body.active_product_id is None:
        # No active subscription — downgrade to free if not already
        if user.tier == "free":
            return {"status": "ok", "action": "none", "tier": "free"}

        # A comped account has no store product by design. The users_comp_floor
        # trigger would undo the write anyway; answering here keeps the device
        # from being told "downgraded" on every launch while the row stays put.
        _comp = await (await db.execute(
            "SELECT comp_tier FROM users WHERE id = ?", (user.id,))).fetchone()
        if _comp and _comp[0]:
            return {"status": "ok", "action": "none", "tier": user.tier,
                    "comp_tier": _comp[0]}

        free_tier = tier_config.tiers.get("free")
        free_limit = free_tier.monthly_cost_limit_usd if free_tier else 0.05

        await db.execute(
            """UPDATE users SET
                tier = 'free',
                monthly_cost_limit_usd = ?,
                monthly_used_usd = ?,
                overage_balance_usd = 0,
                is_trial = 0,
                trial_start = NULL,
                trial_end = NULL,
                updated_at = ?
               WHERE id = ?""",
            (free_limit, free_limit, now.isoformat(), user.id),
        )
        await db.commit()

        asyncio.create_task(cq.notify_tier_change(
            user_id=user.id,
            old_tier=user.tier,
            new_tier="free",
            event_type="cancellation",
        ))

        return {
            "status": "ok",
            "action": "downgraded",
            "old_tier": user.tier,
            "new_tier": "free",
        }

    # Active subscription — build product-to-tier map
    global PRODUCT_TO_TIER
    if not PRODUCT_TO_TIER:
        for name, tier in tier_config.tiers.items():
            for product_id in tier.all_product_ids.values():
                if product_id:
                    PRODUCT_TO_TIER[product_id] = name

    expected_tier = PRODUCT_TO_TIER.get(body.active_product_id)
    if not expected_tier:
        return {"status": "ok", "action": "none", "tier": user.tier,
                "warning": f"Unknown product: {body.active_product_id}"}

    # Trial or paid: Apple's word when GP holds it, the client's otherwise
    # (qa round 2, 2026-12-08, the #1288 rule applied here). This call
    # carries no JWS, but the subscription_status row for the same product
    # holds what Apple signed (ASSN, a signed verify-receipt, or the Server
    # API). Without this a trial user flipped to paid by sending
    # is_trial=false, and the conversion reset the allocation too.
    is_trial = body.is_trial
    _apple_trial = await _apple_signed_trial(db, user.id, body.active_product_id)
    if _apple_trial is not None and _apple_trial != bool(body.is_trial):
        logger.warning(
            "sync-subscription: client is_trial=%s disagrees with Apple's signed offer "
            "user=%s product=%s; Apple's word kept",
            body.is_trial, user.id[:8], body.active_product_id)
    if _apple_trial is not None:
        is_trial = _apple_trial

    # Check if tier needs updating
    if user.tier == expected_tier and bool(user.is_trial) == bool(is_trial):
        return {"status": "ok", "action": "none", "tier": user.tier}

    # Tier mismatch — update (e.g., trial ended and converted to paid)
    # This call carries no proof of purchase, only the client's word for
    # which product is active. When purchases must be Apple verified, that
    # word can keep or lower a plan but never RAISE one: a higher plan is
    # granted by verify-receipt alone. Without this the dial closes one
    # door and leaves this one open to the same two requests.
    _rank = {"free": 0, "plus": 1, "pro": 2, "admin": 3}
    if (_rank.get(expected_tier, 0) > _rank.get(user.tier, 0)
            and receipt_verification.require_signed_transaction(
                request.app.state.remote_configs, get_settings())):
        logger.warning(
            "sync-subscription: unverified upgrade refused user=%s from=%s to=%s",
            user.id[:8], user.tier, expected_tier)
        return {"status": "ok", "action": "none", "tier": user.tier,
                "warning": "purchase_not_verified"}

    new_tier = tier_config.tiers[expected_tier]
    if is_trial and new_tier.trial_cost_limit_usd is not None:
        limit = new_tier.trial_cost_limit_usd
    else:
        limit = new_tier.monthly_cost_limit_usd

    # Trial-to-paid conversion: reset allocation for the first paid month.
    # The user was on a reduced trial allocation — now they're paying,
    # so they get a fresh full-month allocation.
    trial_converted = user.is_trial and not is_trial

    if trial_converted:
        resets_at = compute_next_reset(now).isoformat()
        await db.execute(
            """UPDATE users SET
                tier = ?,
                monthly_cost_limit_usd = ?,
                monthly_used_usd = 0,
                overage_balance_usd = 0,
                searches_used = 0,
                generations_used = 0,
                allocation_resets_at = ?,
                is_trial = 0,
                trial_start = NULL,
                trial_end = NULL,
                updated_at = ?
               WHERE id = ?""",
            (expected_tier, limit, resets_at, now.isoformat(), user.id),
        )
    else:
        await db.execute(
            """UPDATE users SET
                tier = ?,
                monthly_cost_limit_usd = ?,
                is_trial = ?,
                updated_at = ?
               WHERE id = ?""",
            (expected_tier, limit, 1 if is_trial else 0, now.isoformat(), user.id),
        )

    await db.commit()

    if trial_converted:
        event_type = "trial_to_paid"
    else:
        tier_rank = {"free": 0, "plus": 1, "pro": 2, "admin": 3}
        event_type = (
            "upgrade"
            if tier_rank.get(expected_tier, 0) >= tier_rank.get(user.tier, 0)
            else "downgrade"
        )
    asyncio.create_task(cq.notify_tier_change(
        user_id=user.id,
        old_tier=user.tier,
        new_tier=expected_tier,
        event_type=event_type,
    ))

    result = {
        "status": "ok",
        "action": "updated",
        "old_tier": user.tier,
        "new_tier": expected_tier,
        "is_trial": is_trial,
    }
    if trial_converted:
        result["trial_converted"] = True
        result["monthly_limit_usd"] = limit
        result["allocation_resets_at"] = resets_at
    return result


@router.get("/entitlement")
async def app_entitlement(
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """The caller's plan in the calling app, for an app that sells its own
    (Tech Rehearsal). The same object verify-receipt answers, so the client
    can show plan state from GP on launch and after a restore."""
    from app.routers.config import load_apps
    from app.services import app_entitlements
    app_id = getattr(request.state, "app_id", None)
    if not app_entitlements.products(load_apps(), app_id):
        raise HTTPException(status_code=404, detail={
            "code": "no_app_plan", "message": "This app has no plan of its own."})
    return app_entitlements.read_back(
        app_id, await app_entitlements.plan_for(db, user, app_id),
        await app_entitlements.current_row(db, user.id, app_id))


@router.get("/usage/me")
async def usage_me(
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Get the authenticated user's current allocation, overage balance, and usage."""
    tier_config = request.app.state.tier_config
    effective_tier_name = user.effective_tier
    tier = tier_config.tiers.get(effective_tier_name)

    # Trial, regular, or none for an anonymous account with no plan.
    from app.services.allowance import effective_monthly_limit
    monthly_limit = effective_monthly_limit(user, tier) if tier else -1

    # When simulating exhausted, override allocation values
    is_simulated = user.simulated_tier is not None
    sim_exhausted = user.simulated_exhausted

    if sim_exhausted:
        monthly_used = monthly_limit
    else:
        # Read allocation state
        cursor = await db.execute(
            "SELECT monthly_used_usd FROM users WHERE id = ?",
            (user.id,),
        )
        row = await cursor.fetchone()
        monthly_used = float(row["monthly_used_usd"] or 0)

    # Read resets_at + searches_used in one shot — both used by the
    # search section of the response. Searches counter is needed so iOS
    # can render an "N of M used this month" pill without firing a
    # search-enabled request first.
    cursor = await db.execute(
        "SELECT allocation_resets_at, searches_used FROM users WHERE id = ?",
        (user.id,),
    )
    row = await cursor.fetchone()
    resets_at = row["allocation_resets_at"] if row else None
    searches_used_count = int(row["searches_used"] or 0) if row else 0

    # Resolve per-tier search caps for the search block of the response.
    # Locale-agnostic (admin dashboard reads en); the body strings live
    # in the CTA payload that's only rendered on the chat path, not here.
    from app.services.search_caps import get_search_caps as _gsc
    _search_caps = _gsc(
        request.app.state.remote_configs, effective_tier_name, locale=None,
    )

    # This month's usage stats
    cursor = await db.execute(
        """SELECT
            COUNT(*) as requests,
            COALESCE(SUM(input_tokens), 0) as input_tokens,
            COALESCE(SUM(output_tokens), 0) as output_tokens,
            COALESCE(SUM(cached_tokens), 0) as cached_tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as cost
           FROM usage_log
           WHERE user_id = ? AND request_timestamp >= date('now', 'start of month')
             AND status = 'success'""",
        (user.id,),
    )
    stats = await cursor.fetchone()

    # Convert cost to hours for user-friendly display
    model_cost_per_hour = 0.05 if "haiku" in (tier.default_model or "") else 0.19
    hours_used = monthly_used / model_cost_per_hour if model_cost_per_hour > 0 else 0
    # Use hours_per_month from tier config (display value) rather than deriving from cost
    hours_limit = tier.hours_per_month if tier else -1
    # No allowance means no hours (an anonymous account with no plan): the
    # tier's MARKETED hours would otherwise read "5 left" while chat refuses.
    no_allowance = monthly_limit == 0
    if no_allowance:
        hours_limit = 0

    # Credit-denominated allocation. iOS-facing UI should bind to these
    # rather than `hours.*` (which has marketing/cost drift) or
    # `monthly_*_usd` (which exposes vendor pricing). Conversion lives
    # server-side so we can shift the ratio without an iOS update.
    from app.services.budget_gate import dollars_to_credits
    if monthly_limit == -1:
        credits_total = -1
        credits_used = dollars_to_credits(monthly_used)
        credits_remaining = -1
    else:
        credits_total = dollars_to_credits(monthly_limit)
        credits_used = dollars_to_credits(monthly_used)
        credits_remaining = max(0, credits_total - credits_used)

    # Per-app tier overrides (#249): replace specific tier values for the
    # calling app (e.g. TR caps max_images at 1). {} for SS / no header, so the
    # tier value is left untouched there.
    from app.routers.config import tier_overrides_for_app
    _app_overrides = tier_overrides_for_app(getattr(request.state, "app_id", None))
    _img_cap = _app_overrides.get(
        "max_images_per_request", tier.max_images_per_request if tier else 0
    )

    result = {
        "user_id": user.id,
        "tier": effective_tier_name,
        "tier_display_name": tier.display_name if tier else effective_tier_name,
        "allocation": {
            "monthly_limit_usd": monthly_limit,
            "monthly_used_usd": round(monthly_used, 4),
            "monthly_remaining_usd": round(max(0, monthly_limit - monthly_used), 4) if monthly_limit != -1 else -1,
            "percent_used": round(monthly_used / monthly_limit * 100, 1) if monthly_limit > 0 else 0,
            "resets_at": resets_at,
        },
        "credits": {
            "used": credits_used,
            "total": credits_total,
            "remaining": credits_remaining,
            # Hours view of the SAME dollars (SS ask 2026-07-25): one
            # object carries both units so the meter can speak hours
            # without a client-side re-derivation drifting from billing.
            # Nominal per-tier rate (the tier's default-model lane);
            # actual burn varies with routing mix, so client copy should
            # say "about". -1 mirrors the unlimited sentinel.
            # Anchored to the tier's MARKETED hours_per_month and scaled
            # by the actual dollar fraction used, so the meter always
            # agrees with the "~N hours/month" promise and counts down
            # with real spend. Not the nominal-rate derivation: that
            # overpromises whenever the real usage mix runs pricier than
            # the default lane.
            # A zero allowance is 0, never -1: -1 is the UNLIMITED sentinel.
            "hours_used": (0 if no_allowance else
                           round(min(1.0, monthly_used / monthly_limit)
                                 * hours_limit, 2)
                           if monthly_limit > 0 and hours_limit != -1 else -1),
            "hours_total": (round(float(hours_limit), 2)
                            if monthly_limit != -1 and hours_limit != -1 else -1),
            "hours_remaining": (0 if no_allowance else
                                round(max(0.0, 1 - monthly_used / monthly_limit)
                                      * hours_limit, 2)
                                if monthly_limit > 0 and hours_limit != -1 else -1),
            "resets_at": resets_at,
        },
        "hours": {
            "used": round(hours_used, 1),
            "limit": round(hours_limit, 1) if hours_limit != -1 else -1,
            "remaining": round(max(0, hours_limit - hours_used), 1) if hours_limit != -1 else -1,
        },
        "overage": {
            "balance_usd": 0,
            "balance_hours": 0,
        },
        "this_month": {
            "requests": stats["requests"],
            "input_tokens": stats["input_tokens"],
            "output_tokens": stats["output_tokens"],
            "cached_tokens": stats["cached_tokens"],
            "cost_usd": round(stats["cost"], 4),
        },
        # App-specific tier constraints (nested for new clients, top-level for backwards compat)
        "app_config": {
            "summary_mode": tier.summary_mode if tier else "delta",
            "summary_interval_minutes": tier.summary_interval_minutes if tier else 10,
            "max_images_per_request": _img_cap,
        },
        # Search caps + live counter. Lets iOS render an "X of Y used
        # this month" pill near the search toggle WITHOUT firing a
        # request first. The counter is the same field the chat-router
        # gate reads, so this and the search_state sidecar stay in sync.
        # `total: 0` means the tier has no search at all (Free).
        "search": {
            "used": searches_used_count,
            "total": 0 if no_allowance else _search_caps.searches_per_month,
            "soft_threshold": _search_caps.searches_soft_threshold,
            "resets_at": resets_at,
        },
        # Backwards compat: keep top-level fields for existing clients
        "summary_mode": tier.summary_mode if tier else "delta",
        "summary_interval_minutes": tier.summary_interval_minutes if tier else 10,
        "max_images_per_request": _img_cap,
        # Tier features, then the per-user one-time unlocks (Scott
        # 2026-10-13), which no tier matrix can express. SS's client reads
        # features[name] == "enabled" (CloudZapAuthManager.swift:210).
        "features": {
            **resolved_features(
                request.app.state.remote_configs, user.effective_tier,
                _app(request)),
            **(await unlocks_service.features_for(db, user.id)
               if _app_registry_is_default(_app(request)) else {}),
        },
    }

    if is_simulated:
        result["simulation"] = {
            "active": True,
            "simulated_tier": user.simulated_tier,
            "real_tier": user.tier,
            "exhausted": sim_exhausted,
        }

    # Trial state
    if user.is_trial and user.trial_end:
        result["is_trial"] = True
        result["trial_end"] = user.trial_end

    # Marketing email opt-in state — part of the SS startup query so the
    # iOS Settings toggle reflects the latest value (e.g., flips after
    # an email-side unsubscribe or a spam complaint).
    from app.services import marketing_opt_in as marketing
    moi = await marketing.get_marketing_opt_in(db, user.id)
    result["marketing_opt_in"] = {
        "enabled": moi["opt_in"],
        "updated_at": moi["updated_at"],
        "source": moi["source"],
    }

    # Budget-exhausted CTA payload — surfaces when the user is past their
    # monthly cap so iOS can render the upgrade prompt on pre-flight gates
    # (e.g., the meeting-start check) without firing a /v1/chat call first.
    # Same canonical CTA shape the /v1/chat block-response emits. Omitted
    # for unlimited tiers (monthly_limit == -1) since they never exhaust.
    if credits_total != -1 and credits_remaining <= 0:
        from app.routers.config import _parse_accept_language
        from app.services.budget_cta import get_budget_exhausted_cta
        locale = _parse_accept_language(request.headers.get("Accept-Language"))
        result["budget_exhausted_cta"] = get_budget_exhausted_cta(
            request.app.state.remote_configs,
            effective_tier_name,
            locale,
            anonymous=user.is_anonymous,
        )

    return result


# --- Timing hints ---------------------------------------------------------
# Per-call_type latency + output-size percentiles, computed from usage_log,
# so a client can drive an HONEST progress indicator: a curve shaped to what
# we've actually measured, never a countdown to a finish we can't predict.
# When the call streams, the same expected-output-token figure scales the
# real token-flow signal; when it doesn't, the curve is the fallback. The
# hints are aggregated per call_type and NEVER per model, so they can't leak
# which model we picked (the ghost-relay opacity rule).
_TIMING_HINTS_WINDOW_DAYS = 30
# 2, not 5, and the reason is measured rather than a judgement call.
#
# Withholding a hint reads as caution, and its cost is real: the client
# has nothing to size its patience against and falls back to a fixed
# default that knows nothing about the call. Live 2026-08-18, that
# surfaced as an outage. `tr_match_analysis` succeeded in 45.7 seconds,
# every one of its 29 calls has succeeded, and the app said "Tech
# Rehearsal AI is temporarily unavailable" because it gave up waiting.
#
# The threshold was gating on SAMPLE COUNT, and count does not predict
# how predictable a call type is. Measured on 30 days of real traffic,
# ranked by p90/p50 spread:
#
#   tr_research_interviewer  n=2   1.10x   WITHHELD
#   tr_match_analysis        n=3   1.14x   WITHHELD
#   tr_response_analysis     n=39  2.38x   published
#   tr_mock_interview        n=38  2.58x   published
#
# The two tightest estimates we hold were both withheld and the two
# loosest were both served. We were suppressing our best numbers and
# publishing our worst, on a proxy that does not track the thing it
# stands for.
#
# 3, and the number is set by THIS FILE'S estimator rather than by
# taste. `_percentile` is nearest-rank, so the index it picks is
# int(n * p) clamped to n - 1:
#
#   n=1   p50 -> 0, p90 -> 0    same element
#   n=2   p50 -> 1, p90 -> 1    same element (and it is the MAX)
#   n=3   p50 -> 1, p90 -> 2    a range at last
#
# So a floor of 2 admits exactly the case a floor of 2 was chosen to
# exclude: p50 == p90, a spread of 1.00x, and a p50 that is really the
# slower of two observations. That shipped, and `tr_research_interviewer`
# served 14730/14730 in prod until this line moved. The 1.10x quoted for
# it when the floor was lowered came from a percentile method we do not
# serve; ours cannot produce 1.10x at n=2 for any input.
#
# 3 keeps the whole point of lowering the floor: `tr_match_analysis`,
# the call that read as an outage at 45.7s with every one of its 29
# calls succeeding, has n=3 and stays published. At 3 the payload
# carries p50, p90 and `samples`, so a caller has everything needed to
# judge for itself; no new field is added, because a field nobody reads
# yet is a field that looks alive and is not.
_TIMING_HINTS_MIN_SAMPLES = 3
_TIMING_HINTS_TTL_SEC = 600
# Cache keyed by app_id → (computed_at_monotonic, payload). Slow-changing
# aggregate, so a short TTL keeps the per-request DB scan off the hot path.
_timing_hints_cache: dict[str, tuple[float, dict]] = {}


def _percentile(sorted_vals: list[int], p: float) -> int:
    """Nearest-rank percentile of a pre-sorted list (matches dashboard math)."""
    if not sorted_vals:
        return 0
    idx = int(len(sorted_vals) * p)
    return sorted_vals[min(idx, len(sorted_vals) - 1)]


@router.get("/timing-hints")
async def timing_hints(
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Per-call_type expected-duration hints for honest progress UI.

    For each call_type the caller's app has run, returns the p50/p90 of
    response_time_ms and the p50 of output_tokens over the last N days of
    successful requests. A client uses these to render progress
    proportionate to what we expect — and, when streaming, to scale the
    live token-flow against an expected total — instead of a countdown to
    an unpredictable finish.

    Scoped to the caller's app_id when known, so each app sees its own
    call types. Aggregated across models on purpose: we never expose
    per-model timing, which would reveal which model we chose.
    """
    app_id = getattr(request.state, "app_id", "unknown")

    now = time.monotonic()
    cached = _timing_hints_cache.get(app_id)
    if cached and (now - cached[0]) < _TIMING_HINTS_TTL_SEC:
        return cached[1]

    # Pull raw per-call_type samples; percentiles are computed in Python
    # (the row volume is small and SQLite has no native percentile aggregate).
    sql = (
        "SELECT call_type, response_time_ms, output_tokens FROM usage_log "
        "WHERE status = 'success' AND response_time_ms IS NOT NULL "
        "AND call_type IS NOT NULL "
        "AND request_timestamp >= date('now', ?)"
    )
    params: list[object] = [f"-{_TIMING_HINTS_WINDOW_DAYS} days"]
    if app_id and app_id != "unknown":
        sql += " AND app_id = ?"
        params.append(app_id)
    cursor = await db.execute(sql, tuple(params))
    rows = await cursor.fetchall()

    buckets: dict[str, dict[str, list[int]]] = {}
    for r in rows:
        b = buckets.setdefault(r["call_type"], {"ms": [], "out": []})
        b["ms"].append(int(r["response_time_ms"]))
        if r["output_tokens"] is not None:
            b["out"].append(int(r["output_tokens"]))

    hints = {}
    for ct, b in buckets.items():
        if len(b["ms"]) < _TIMING_HINTS_MIN_SAMPLES:
            continue  # too few to be honest about; client falls back to its default
        ms = sorted(b["ms"])
        out = sorted(b["out"])
        hints[ct] = {
            "p50_ms": _percentile(ms, 0.50),
            "p90_ms": _percentile(ms, 0.90),
            "p50_output_tokens": _percentile(out, 0.50) if out else None,
            "samples": len(ms),
        }

    payload = {"window_days": _TIMING_HINTS_WINDOW_DAYS, "hints": hints}
    _timing_hints_cache[app_id] = (now, payload)
    return payload


@router.get("/tiers")
async def list_tiers(request: Request):
    """Return the full tier catalog for display in the iOS subscription UI.

    Public endpoint — no auth required. Supports localization via
    Accept-Language header — looks for a tiers.{lang} remote config,
    falls back to tiers config, then to tiers.yml.

    Display strings (display_name, description, feature_bullets) come from
    the remote config so they can be edited from the dashboard and translated.
    Structural data (hours, features, product IDs) comes from tiers.yml.
    """
    from app.routers.config import _parse_accept_language

    tier_config = request.app.state.tier_config
    feature_config = request.app.state.feature_config
    configs = request.app.state.remote_configs

    # Resolve localized tier display config
    locale = _parse_accept_language(request.headers.get("Accept-Language"))
    localized_name = f"tiers.{locale}" if locale else None
    display_config = None
    if localized_name and localized_name in configs:
        display_config = configs[localized_name]
    elif "tiers" in configs:
        display_config = configs["tiers"]

    display_tiers = display_config.get("tiers", {}) if display_config else {}
    display_features = display_config.get("feature_definitions", {}) if display_config else {}

    # Build feature metadata — prefer remote config, fall back to features.yml
    feature_metadata = {}
    for fname, fdef in feature_config.features.items():
        if fname in display_features:
            feature_metadata[fname] = display_features[fname]
            feature_metadata[fname]["category"] = fdef.category
        else:
            feature_metadata[fname] = {
                "display_name": fdef.display_name,
                "description": fdef.description,
                "teaser_description": fdef.teaser_description,
                "upgrade_cta": fdef.upgrade_cta,
                "category": fdef.category,
            }

    # Per-app tier overrides (#249): TR caps max_images at 1 across the
    # catalog. {} for SS / no header → tier values served unchanged.
    from app.routers.config import tier_overrides_for_app
    app_overrides = tier_overrides_for_app(getattr(request.state, "app_id", None))

    tiers_result = {}
    for name, tier in tier_config.tiers.items():
        if name == "admin":
            continue
        # Merge: display strings from remote config, structural from YAML
        dt = display_tiers.get(name, {})

        # Cost per hour for this tier's default model. Used by clients for
        # pre-flight allocation checks (estimated_minutes × cost_per_hour / 60).
        # Hardcoded by model family today; will become per-model when tiers
        # support mixed-model allocation.
        cost_per_hour_usd = 0.19 if "sonnet" in (tier.default_model or "").lower() else 0.05

        tier_entry = {
            "display_name": dt.get("display_name", tier.display_name),
            "description": dt.get("description", tier.description),
            "hours_per_month": tier.hours_per_month,
            "cost_per_hour_usd": cost_per_hour_usd,
            "monthly_cost_limit_usd": tier.monthly_cost_limit_usd,
            "summary_mode": tier.summary_mode,
            "summary_interval_minutes": tier.summary_interval_minutes,
            "max_images_per_request": app_overrides.get(
                "max_images_per_request", tier.max_images_per_request
            ),
            "features": resolved_features(
                request.app.state.remote_configs, name, _app(request)),
            "feature_bullets": dt.get("feature_bullets", tier.feature_bullets),
            "storekit_product_id": tier.storekit_product_id,
        }
        # Structured display data from remote config (icon hints, status section)
        if "feature_items" in dt:
            tier_entry["feature_items"] = dt["feature_items"]
        if "status_items" in dt:
            tier_entry["status_items"] = dt["status_items"]
        # Per-tier tunables passed through from tiers.json's feature_definitions
        # block. Legacy: feature_definitions.project_chat.max_input_tokens.
        # New iOS clients should prefer /v1/config/client-config (locale-aware
        # max_input_chars); this field is kept for back-compat with iOS builds
        # that haven't migrated. Pass-through, not a re-shape.
        if "feature_definitions" in dt:
            tier_entry["feature_definitions"] = dt["feature_definitions"]
        tiers_result[name] = tier_entry

    # Stamp the response with the version of the live tiers config so iOS can
    # tell at a glance which payload it's looking at — useful when an edit
    # is ambiguous between "not deployed yet" and "deployed but iOS cached."
    response: dict[str, object] = {
        "tiers": tiers_result,
        "feature_definitions": feature_metadata,
    }
    if display_config and "version" in display_config:
        response["version"] = display_config["version"]
    # Paywall copy (Scott 2026-08-23: ALL subscription copy GP-served).
    # This route is a PROJECTION, so a new top-level bundle key does not
    # ride automatically — the block sat in the file and never left the
    # server until SS checked the echo (2026-08-24). Pass-through, not a
    # re-shape: the client renders paywall.* verbatim.
    if display_config and "paywall" in display_config:
        response["paywall"] = display_config["paywall"]
    # One-time unlock packs (Scott 2026-10-13): names, icons and bullets,
    # localized. The price always comes from StoreKit.
    if display_config and "unlocks" in display_config:
        response["unlocks"] = display_config["unlocks"]
    # Plus recall window: fill `{recall_window_days}` from the dial so the
    # served copy and the enforced number can never disagree.
    from app.services.recall_window import render_recall_window_copy
    response = render_recall_window_copy(response, configs)
    if locale:
        return JSONResponse(content=response, headers={"X-Config-Locale": locale})
    return response


@router.post("/chat", response_model=ChatResponse)
async def chat(
    body: ChatRequest,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """The route. Everything it does is `_chat_impl`; this exists to release
    a registered turn id on every way out of the handler that did NOT run
    the turn.

    Found 2026-09-20 building the N-400 stream client: a send refused by the
    rate limiter came back 429, and the SAME turn_id sent again read
    `turn_in_progress` with nothing running. The idempotency block registers
    the id FIRST, on purpose (a record must exist before any SSE frame), and
    every gate after it (tier, rate limit, budget, validation, a canned
    response) leaves without a finish or an abandon. chat_turns has a 240s
    leak valve for exactly this, and its reasoning stands: a rule that needs
    every future early return to remember a cleanup is a rule that fails. So
    this is ONE place, outside all of them, and the valve stays as the net
    under it.

    What is released: an exception out of the handler, and a plain response
    returned without the turn having finished. What is NOT: a
    StreamingResponse, because its turn is still running in a task that
    owns the id, and releasing it would let a resend start a second upstream
    call, which is the double bill turn ids exist to stop. A turn that
    finished or stored a billed failure has already left the in-flight map,
    so releasing it again is a no-op and never un-stores anything.
    """
    _tid = (body.turn_id or "").strip() or None
    try:
        resp = await _chat_impl(body, request, user, db)
    except BaseException:
        if _tid:
            from app.services import chat_turns as _ct
            _ct.abandon(user.id, _tid)
        await _release_unserved_promo(request, user, db)
        raise
    if not isinstance(resp, StreamingResponse):
        # A plain response that never reached a provider (a gate refused it,
        # a canned answer) leaves the promo for the next tap. A served claim
        # is untouched: release deletes only status 'claimed'. A streamed
        # response keeps its claim, because the turn is still running.
        await _release_unserved_promo(request, user, db)
    if _tid and not isinstance(resp, StreamingResponse):
        from app.services import chat_turns as _ct
        # A replay or a `turn_in_progress` answer for an id that is running
        # elsewhere must not release THAT turn: those return before `begin`
        # and are marked by the handler.
        if not getattr(request.state, "turn_id_not_ours", False):
            _ct.abandon(user.id, _tid)
    return resp


async def _release_unserved_promo(request: Request, user: UserRecord,
                                  db: aiosqlite.Connection) -> None:
    """Give back a promo this request claimed and never got a response for.
    Rule: a call that failed upstream does not use the month's promo."""
    _claim = getattr(request.state, "promo_claim", None)
    if not _claim:
        return
    try:
        from app.services import promo_metering
        await promo_metering.release(db, user.id, _claim["promo"], _claim["token"])
    except Exception:  # noqa: BLE001 (a cleanup must not mask the real outcome)
        logger.exception("promo_release_failed promo=%s user=%s", _claim.get("promo"), user.id)


async def _chat_impl(
    body: ChatRequest,
    request: Request,
    user: UserRecord,
    db: aiosqlite.Connection,
):
    """Proxy an LLM request through GhostPour with auth, tier, and rate enforcement."""
    tier_config = request.app.state.tier_config
    provider_router = request.app.state.provider_router
    rate_limiter = request.app.state.rate_limiter
    usage_tracker = request.app.state.usage_tracker
    pricing = request.app.state.pricing
    # App identity (X-App-ID, set by middleware) — threaded into every
    # usage_log write so analytics can be split per app. Captured by the
    # nested event_stream() closure too.
    app_id = getattr(request.state, "app_id", "unknown")

    # Stamp the middleware-minted X-Request-ID into the request meta bag so
    # log_usage lands it in usage_log metadata — partner harnesses quote this
    # response header verbatim when reporting runs, and until now it matched
    # nothing we store. Overwrites any client-sent value: the server-minted
    # id is the one on the wire.
    _rid = getattr(request.state, "request_id", None)
    if _rid:
        if body.metadata is None:
            body.metadata = {}
        body.metadata["request_id"] = _rid

    # N-400 place from the request IP (Scott, 2026-10-05: state and city from
    # the connection AND from the form). Stamped here, overwriting anything
    # the client sent under these keys, and persisted by log_usage. Country,
    # region and city only; the raw IP is never stored.
    from app.services.app_registry import country_only_geo_apps, place_geo_apps
    if app_id in country_only_geo_apps():
        # Country only, from the connection. Region and city are cleared too,
        # so nothing a client sends under those keys can ride along.
        from app.services.client_ip import client_ip
        from app.services import geoip
        if body.metadata is None:
            body.metadata = {}
        body.metadata["geo_country"] = (geoip.lookup(client_ip(request)) or {}).get("country")
        body.metadata.pop("geo_region", None)
        body.metadata.pop("geo_city", None)
    elif app_id in place_geo_apps():
        from app.services.client_ip import client_ip
        from app.services import geoip
        if body.metadata is None:
            body.metadata = {}
        _geo = geoip.lookup(client_ip(request)) or {}
        body.metadata["geo_country"] = _geo.get("country")
        body.metadata["geo_region"] = _geo.get("region")
        body.metadata["geo_city"] = _geo.get("city")
        # The per-IP allowance key (Scott, 2026-10-19), hashed, IPv6 by /64.
        from app.services.anonymous_budget import network_key
        body.metadata["ip_key"] = network_key(client_ip(request))

    # PRE-FLIGHT STOPWATCH. Everything between here and the first SSE byte is
    # silence on the user's phone.
    #
    # #822 flushed the head with the first body chunk and killed 5.00s of a
    # 10.34s wait. The remaining 5.32s is this stretch: document extraction,
    # the generation classifier, recall, prompt assembly. It matters because
    # this morning's two lost turns died at 3s and 9s, INSIDE this window,
    # where no heartbeat exists to keep the socket alive.
    #
    # The obvious fix is to start the envelope before this work and move the
    # pre-flight inside the generator. That is a restructure of the hottest
    # path in the product, and nobody currently knows which phase owns the
    # 5.32s: extraction, the classifier and recall are all plausible and only
    # one of them is worth restructuring around. So MEASURE FIRST. This is
    # the instrument, not the fix.
    _pf_t0 = time.monotonic()
    _pf_marks: list[tuple[str, float]] = []

    def _pf(label: str) -> None:
        _pf_marks.append((label, (time.monotonic() - _pf_t0) * 1000))

    # 0.5. Turn idempotency (2026-08-30). Deliberately the FIRST thing after
    # request identity, before the tier lookup, before document extraction,
    # before the generation_intent classifier and long before any upstream
    # call. A retry that gets this far has already paid the upload; there is
    # no reason for it to pay for anything else.
    #
    # On 2026-08-29 the same question was answered three times at $0.2738,
    # $0.2623 and $0.2633 and delivered zero times. This is the half of the
    # fix that makes the retry free; #820 was the half that stops the drop.
    #
    # Registering here also puts the record in place BEFORE any SSE frame can
    # be written, which is the ordering SS's retry logic depends on: a frame
    # means "there is a row you can look up". See app/services/chat_turns.py.
    _turn_id = (body.turn_id or "").strip() or None
    if _turn_id:
        from app.services import chat_turns as _chat_turns
        _stored = await _chat_turns.lookup_terminal(db, user.id, _turn_id)
        if _stored is not None and _stored["status"] == "done":
            logger.info("chat_turn replayed turn_id=%s user=%s", _turn_id, user.id)
            return JSONResponse(content={**_stored["body"], "replayed": True})
        if _stored is not None:                      # terminal failure
            logger.info("chat_turn replayed failure turn_id=%s", _turn_id)
            # retryable defaults FALSE here and the stored value overrides
            # it. Only a BILLED failure is stored now, so every fresh row
            # already says False; the default exists for rows written by the
            # previous behaviour that are still inside the 6h TTL. An absent
            # field would make the client infer, which is the thing this
            # whole change removes.
            return JSONResponse(
                status_code=200,
                content={"type": "error", "replayed": True,
                         "retryable": False,
                         **(_stored.get("error") or {})})
        _running = _chat_turns.running_info(user.id, _turn_id)
        if _running is not None:
            # The turn is already running in this process. Answering rather
            # than attaching is the point: holding the request open is the
            # long silent socket that started all of this.
            logger.info("chat_turn already in flight turn_id=%s elapsed=%ss",
                        _turn_id, _running["elapsed_seconds"])
            # The id belongs to the request that is still running it. The
            # route wrapper must not release it on this request's way out.
            request.state.turn_id_not_ours = True
            return JSONResponse(status_code=200,
                                content={"type": "turn_in_progress", **_running})
        _chat_turns.begin(user.id, _turn_id)

    # 1. Look up tier (respects simulation override)
    effective_tier_name = user.effective_tier
    tier = tier_config.tiers.get(effective_tier_name)
    if not tier:
        raise HTTPException(
            status_code=500,
            detail={"code": "invalid_request", "message": f"Unknown tier: {effective_tier_name}"},
        )

    # 1.2. Promo calls served off the allowance (Scott, 2026-11-25). SS's
    # "See what Shoulder Surf AI would write" sends its normal summary
    # request with metadata.promo = "compare_summary". Honored only on
    # call_type summary; anything else is logged and metered normally. Here,
    # before every other gate, so a second tap is a cheap 429 and never
    # quietly becomes a metered call. See app/services/promo_metering.py.
    from app.services import promo_metering
    if body.metadata and promo_metering.APPLIED_META_KEY in body.metadata:
        # Server-stamped only. A client cannot mark its own rows free.
        body.metadata.pop(promo_metering.APPLIED_META_KEY, None)
    _promo: str | None = None
    _requested_promo = body.get_meta("promo")
    if _requested_promo is not None:
        from app.routers.config import load_apps as _load_apps_promo
        from app.services.app_budget import meters_on_its_own as _own_meter
        _promo = promo_metering.resolve(
            _requested_promo, body.get_meta("call_type"),
            app_meters_on_its_own=_own_meter(_load_apps_promo(), app_id))
    if _promo:
        if user.is_anonymous:
            logger.info("promo_refused promo=%s user=%s reason=anonymous", _promo, user.id)
            raise HTTPException(status_code=403, detail={
                "code": promo_metering.CODE_REQUIRES_SIGN_IN,
                "message": "This offer needs a signed-in account.",
                "details": {"promo": _promo},
            })
        _promo_token = await promo_metering.claim(db, user.id, _promo, app_id)
        if _promo_token is None:
            logger.info("promo_refused promo=%s user=%s reason=exhausted month=%s",
                        _promo, user.id, promo_metering.month_key())
            raise HTTPException(status_code=429, detail={
                "code": promo_metering.CODE_EXHAUSTED,
                "message": "This offer has already been used this month.",
                "details": {"promo": _promo, "remaining": 0,
                            "resets_at": promo_metering.next_month_iso()},
            })
        request.state.promo_claim = {"promo": _promo, "token": _promo_token}
        if body.metadata is None:
            body.metadata = {}
        body.metadata[promo_metering.APPLIED_META_KEY] = _promo
        logger.info("promo_claimed promo=%s user=%s month=%s",
                    _promo, user.id, promo_metering.month_key())

    # 1.5. Project Chat policy gate. Re-resolves the routing verdict
    # server-side so we can't be tricked by a client that skipped
    # /v1/features/project-chat/check. The budget gate handles Free-tier
    # blocking — this gate is purely about routing.
    if body.get_meta("prompt_mode") == "ProjectChat":
        from app.routers.config import _parse_accept_language
        from app.routers.features import _get_project_chat_config
        from app.services.project_chat_policy import resolve_project_chat_verdict

        _pc_locale = _parse_accept_language(request.headers.get("Accept-Language"))
        _pc_config = _get_project_chat_config(request, _pc_locale)
        # Same inputs as the preflight (features.policy_inputs), so a new
        # build cannot be told one thing there and another here.
        from app.routers.features import policy_inputs as _pc_inputs
        _pc_provider = body.get_meta("selected_provider")
        if _pc_provider not in ("ssai", "apple_cloud", "byok", "on_device"):
            _pc_provider = None
        _pc_session = body.get_meta("session_id")
        _pc_extra = await _pc_inputs(db, user, _pc_provider, _pc_session)
        verdict = resolve_project_chat_verdict(
            is_logged_in=True,  # /v1/chat already requires JWT
            tier=user.effective_tier,
            gp_chat_flag=_pc_config.get("gp_chat_flag", "plus"),
            selected_model=body.get_meta("selected_model") or "ssai",
            **_pc_extra,
        )
        if verdict.verdict == "unlock_required":
            raise HTTPException(status_code=402, detail={
                "code": "unlock_required", "unlock": verdict.unlock,
                "switch_to_ssai": verdict.switch_to_ssai})
        if verdict.verdict == "quota_exhausted":
            raise HTTPException(status_code=402, detail={"code": "quota_exhausted"})
        if (verdict.verdict == "send_to_gp" and _pc_extra
                and user.effective_tier == "free" and _pc_provider == "ssai"):
            from app.services.project_chat_policy import record_taste
            await record_taste(db, user.id, _pc_session)

        if verdict.verdict == "login_required":
            raise HTTPException(
                status_code=401,
                detail={"code": "login_required"},
            )
        if verdict.verdict == "send_to_user_model":
            raise HTTPException(
                status_code=422,
                detail={"code": "use_user_model"},
            )

    # 1.6. Protected-prompts context gate. iOS already enforces requiresContext
    # client-side; this closes the bypass loophole when a non-iOS or modified
    # client sends a context-required prompt without a meeting_id. Activated
    # by flipping `requireMeetingContext: true` in the protected-prompts
    # config — kill switch is per-config (en/ja/es each can flip independently).
    _enforce_meeting_context_gate(
        request.app.state.remote_configs,
        body.get_meta("prompt_mode"),
        body.get_meta("meeting_id"),
    )

    # 1.7. An interviewer lane serves exactly one form. A turn naming another
    # form is refused before anything is spent, never answered by this form's
    # prompt (I-765 lead, 2026-10-21, ahead of the multi-form app).
    from app.services.interviewer_lanes import unknown_form_for_lane
    _lane_form = unknown_form_for_lane(body.get_meta("call_type"), body.get_meta("form_code"))
    if _lane_form is not None:
        logger.error("interviewer_unknown_form call_type=%s form_code=%r expected=%s",
                     body.get_meta("call_type"), body.get_meta("form_code"), _lane_form)
        raise HTTPException(status_code=400, detail={
            "code": "unknown_form",
            "message": f"This interviewer serves {_lane_form} only.",
        })
    # The generic lane serves its own app, and only a form with a published
    # block: no block is a refusal, never the lane text alone.
    from app.services.interviewer_lanes import FORM_BLOCK_CALL_TYPES, form_block_text
    _ct = body.get_meta("call_type")
    if _ct in FORM_BLOCK_CALL_TYPES:
        if getattr(request.state, "app_id", None) != FORM_BLOCK_CALL_TYPES[_ct]:
            raise HTTPException(status_code=400, detail={
                "code": "unknown_call_type",
                "message": "This call type is not available to this app.",
            })
        if form_block_text(_ct, body.get_meta("form_code"), request.app.state.remote_configs) is None:
            logger.error("interviewer_unknown_form call_type=%s form_code=%r expected=a published block",
                         _ct, body.get_meta("form_code"))
            raise HTTPException(status_code=400, detail={
                "code": "unknown_form",
                "message": "No interviewer is published for this form.",
            })

    # 1.8. Tech Rehearsal's interview reference: interview scenarios only,
    # and paid only (Scott, 2026-10-21). Refused before anything is spent;
    # the plan refusal is the lean 200 envelope TR already branches on.
    # TR's plan is the server-side row (app_entitlements, 2026-11-30):
    # paid, free, or none for an anonymous account with no plan. The
    # X-TR-Entitlement header is ignored. None for every other app.
    #
    # The plan itself is read for every app whose apps.yml budget is
    # entitlement-shaped (TR, and any app configured the same way, 2026-12-08),
    # because gate 5.6 below caps those calls by plan. The interview
    # reference is TR's feature, so only TR's plan is offered to it: every
    # other app answers it exactly as before.
    from app.routers.config import load_apps as _load_apps_plan
    from app.services import tr_budget as _ent_budget
    _entitlement_app = _ent_budget.is_entitlement_app(_load_apps_plan(), app_id)
    _app_plan: str | None = None
    if _entitlement_app:
        from app.services import app_entitlements as _tr_ent
        _app_plan = await _tr_ent.plan_for(db, user, app_id)
    _tr_plan: str | None = _app_plan if app_id == "techrehearsal" else None
    from app.services import tr_interview_reference as _tr_ref
    _ref_refusal = _tr_ref.refusal(body.get_meta("call_type"), body.get_meta("scenario"),
                                   _tr_plan)
    if _ref_refusal == "scenario":
        raise HTTPException(status_code=400, detail={
            "code": "scenario_not_supported",
            "message": "The interview reference is built for interview scenarios only.",
        })
    if _ref_refusal == "plan":
        logger.info("tr_interview_reference_plan_required user=%s entitlement=%r",
                    user.id, _tr_plan)
        return JSONResponse(status_code=200, content={
            "text": "",
            "model": body.model,
            "provider": body.provider,
            "feature_state": {
                "feature": "chat",
                "app": "techrehearsal",
                "budget_exhausted": True,
                "code": "techrehearsal_plan_required",
                "cta": _tr_ref.plan_required_cta(request.app.state.remote_configs),
            },
        })

    # 2. Resolve "auto" model — check model-routing config first, then tier default
    managed_routing = body.model == "auto" or body.provider == "auto"
    if managed_routing:
        resolved_model = _resolve_model_routing(request, body, tier, effective_tier_name)
        if not resolved_model:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "invalid_request",
                    "message": "No default model configured for this tier",
                },
            )
        parts = resolved_model.split("/", 1)
        if len(parts) == 2:
            body = body.model_copy(update={"provider": parts[0], "model": parts[1]})
        else:
            body = body.model_copy(update={"model": resolved_model})
        body = _apply_routed_thinking(request, body)

    # 2.5a. A client prompt on a call type we hold config for is a SHADOWED
    # config, and it is silent (2026-08-08, TR handover process note).
    #
    # Assembly runs only for promptless calls, so when a client sends its own
    # system_prompt every served value for that call type is ignored:
    # maxTokens, temperature, thinking, the prompt itself. Nothing errors and
    # nothing logs, so the config looks live in the dashboard and is
    # decoration on the wire.
    #
    # That cost two incidents on one mode. LiveRoundScore truncated a real
    # 44-minute interview at 4096 tokens twice while we held
    # modes.LiveRoundScore.maxTokens: 16384, because the call carried a
    # bootstrap prompt and never consulted it. Both times the fix looked
    # correct and did nothing.
    #
    # It stays a WARNING rather than a rejection. Bootstrap prompting is the
    # legitimate carrying state during a migration, and refusing those calls
    # would break the client mid-flip, which is the opposite of the point.
    # What it must never be again is invisible.
    if body.system_prompt:
        _shadow_call_type = body.get_meta("call_type")
        if _shadow_call_type:
            from app.services.prompt_assembly import shadowed_config_keys
            _shadowed = shadowed_config_keys(
                _shadow_call_type,
                request.app.state.remote_configs,
                prompt_mode=body.get_meta("prompt_mode"),
            )
            if _shadowed:
                logger.warning(
                    "prompt_config_shadowed",
                    extra={
                        "call_type": _shadow_call_type,
                        "prompt_mode": body.get_meta("prompt_mode"),
                        "app_id": app_id,
                        "ignored": sorted(_shadowed),
                    },
                )

    # The N-400 evidence floor needs the applicant's raw words, which step
    # 2.5 folds into the assembled user message.
    _n400_utterance = body.user_content
    _raw_user_content = body.user_content  # the applicant's or the user's own words, pre-assembly

    # Identifiers that reached us UNMASKED on the N-400 interviewer lane
    # (placeholder contract, 2026-09-24): a miss is invisible on the phone
    # and only countable on this hop. Logs shapes, never values; changes
    # nothing on the wire; never raises (app/services/n400_pii_leak.py).
    from app.services.n400_pii_leak import report as _pii_leak_report
    _pii_leak_report(body.get_meta("call_type"),
                     {"user_content": body.user_content,
                      "conversation": body.get_meta("conversation"),
                      "known_facts": body.get_meta("known_facts")},
                     (body.turn_id or "").strip() or None,
                     body.get_meta("surrogates"))

    if body.user_cache_prefix_chars is not None:
        body = body.model_copy(update={"user_cache_prefix_chars": None})

    # 2.5. Server-side prompt assembly — if client sent no system_prompt but
    # has a call_type with a registered prompt config, assemble it server-side.
    if not body.system_prompt:
        from app.services.prompt_assembly import (
            MissingPromptVariables,
            assemble_prompt,
        )
        from app.services.spanish_numerals import numeral_variables as _numeral_variables
        from app.services.n400_interviewer_guard import confirm_part_boundary as _confirm_part_boundary
        call_type = body.get_meta("call_type")
        if call_type:
            try:
                assembled = assemble_prompt(
                    call_type,
                    body.user_content,
                    request.app.state.remote_configs,
                    prompt_mode=body.get_meta("prompt_mode"),
                    scenario_kind=body.get_meta("scenario_kind"),
                    scenario=body.get_meta("scenario"),
                    # Location variant selector. One endpoint, a different
                    # prompt by where the caller is (Scott 2026-09-01).
                    jurisdiction=body.get_meta("jurisdiction"),
                    # The whole metadata bag is offered as named
                    # {{placeholders}}; a config takes what it declares and
                    # ignores the rest, so adding a metadata key can never
                    # change a prompt that does not name it. The N-400
                    # interviewer lane in Spanish also gets a deterministic
                    # reading of the number words in the utterance, beside
                    # it, never in place of it (app/services/spanish_numerals.py).
                    variables={**dict(body.metadata or {}), **_numeral_variables(
                        call_type, body.get_meta("locale"), body.user_content),
                        # The N-400 client's pre-2026-10-16 boundary text told
                        # the lane to skip the part confirmation; rewritten so
                        # shipped builds get the current rule (walk 216).
                        **_confirm_part_boundary(
                            call_type, body.get_meta("section_boundary"))},
                )
            except MissingPromptVariables as exc:
                # 422, not a silent send. A config that says which values it
                # needs must not be assembled without them: the alternative
                # is a well-formed request carrying "{{known_facts}}" to a
                # model, which looks fine everywhere except in the answer.
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "missing_prompt_variables",
                        "message": (
                            "This call_type needs values the request did not "
                            "carry in metadata."
                        ),
                        "details": {
                            "call_type": call_type,
                            "missing": exc.missing,
                        },
                    },
                ) from exc
            if assembled:
                updates = {
                    "system_prompt": assembled["system_prompt"],
                    "user_content": assembled["user_content"],
                }
                if assembled.get("max_tokens"):
                    updates["max_tokens"] = assembled["max_tokens"]
                if assembled.get("temperature") is not None:
                    updates["temperature"] = assembled["temperature"]
                if assembled.get("thinking"):
                    updates["thinking"] = assembled["thinking"]
                if assembled.get("user_cache_prefix_chars"):
                    updates["user_cache_prefix_chars"] = assembled["user_cache_prefix_chars"]
                body = body.model_copy(update=updates)

        if not body.system_prompt:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "invalid_request",
                    "message": "system_prompt is required (or send a call_type with a registered server-side prompt config)",
                },
            )

    # 2.6. Sanitize "(you)" suffixes from system prompt and user content.
    # SS sends [Name (you)] in transcript context to help CQ extraction,
    # but it must not reach the LLM in chat/summary/report prompts.
    from app.services.features.context_quilt_hook import _sanitize_you_suffix
    sanitized_system = _sanitize_you_suffix(body.system_prompt)
    sanitized_content = _sanitize_you_suffix(body.user_content)
    if sanitized_system != body.system_prompt or sanitized_content != body.user_content:
        body = body.model_copy(update={
            "system_prompt": sanitized_system,
            "user_content": sanitized_content,
        })

    # 3. Check provider + model access. The provider/model allowlists are a
    # BYOK guard on user-pinned targets; a managed (auto) call is routed by GP
    # to a tier-appropriate target via model-routing, so it must not be re-gated
    # here (e.g. tr_research_company -> openrouter/sonar, which no customer tier
    # lists as a BYOK provider). The per-tier image cap still applies.
    usage_tracker.check_model_access(body, tier, routed=managed_routing)

    # 4. Rate limit
    # Per-app floor (apps.yml tier_overrides.min_requests_per_minute): N-400
    # gets 15 on every tier, Scott 2026-11-16. Never lowers a tier's own value.
    from app.routers.config import tier_overrides_for_app as _tofa
    _rpm_floor = _tofa(getattr(request.state, "app_id", None)).get("min_requests_per_minute") or 0
    allowed, retry_after = rate_limiter.check(user.id, max(tier.requests_per_minute, int(_rpm_floor)))
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "rate_limited",
                "message": f"Rate limit exceeded. Try again in {retry_after} seconds.",
                "details": {"retry_after": retry_after},
            },
        )

    # 4.4 Scott's on-device N-400 test: only his phone reaches the lane, and
    # the latch below is raised for the run. Off unless n400/budget says so.
    from app.services import n400_device_test
    n400_device_test.enforce(request.app.state.remote_configs, app_id,
                             request.headers.get("User-Agent"))

    # 4.5 Test accounts latch off past 100 model calls in an hour, until
    # Scott clears them (2026-09-29). No-op for every real tier.
    from app.services import automation_cap
    await automation_cap.enforce(
        db, user, cap=n400_device_test.hourly_cap(request.app.state.remote_configs, app_id))

    # 5. Monthly allocation + overage check
    monthly_used, overage_balance = await usage_tracker.check_quota(db, user, tier, promo=_promo)

    # 5.5. Feature hooks (before LLM)
    #
    # Each registered feature hook runs before the LLM call and may modify
    # the request body. The hook_results dict is passed to after_llm and
    # response_headers after the LLM responds.
    feature_hooks = request.app.state.feature_hooks
    skip_teasers = set(body.skip_teasers or [])
    hook_results: dict[str, dict] = {}

    for feature_name, hook in feature_hooks.items():
        state = entitlement_state(
                request.app.state.remote_configs, user.effective_tier,
                feature_name, _app(request))
        run_hook = state != "disabled"
        # Free teaser flip (Scott 2026-08-24): a `teaser` state on a client
        # that sends no context_quilt flag (every Free build, by served
        # entitlement) must still run the People-scoped lane, or the flip
        # would silently drop Free recall and the by_scope block the
        # Free-to-Plus nudge reads. Clients that DO send the flag under
        # teaser keep the hook's metadata-only teaser recall.
        if feature_name == "context_quilt" and state == "teaser":
            run_hook = False
        if not run_hook and feature_name == "context_quilt":
            # People-scoped recall lane (decision 2026-08-11: People
            # launches at full value on every tier, and the assistant may
            # know exactly what the user's own screens show them).
            # context_quilt disabled used to mean the hook never ran, so a
            # free user's assistant claimed ignorance of the People tab in
            # the same app. The hook now runs with the disabled state and
            # branches to a people-scoped recall inside. The people
            # entitlement is read HERE, next to every other entitlement
            # read, so the dashboard toggle that closes the People tab
            # closes this lane with it.
            run_hook = entitlement_state(
                request.app.state.remote_configs, user.effective_tier,
                "people", _app(request)) == "enabled"
        if run_hook:
            # Plus recall window: the tier's Memory window, read from the
            # served tiers dial here, next to every other entitlement
            # read, and handed to the hook so it lands on every recall leg.
            from app.services.recall_window import recall_max_age_days as _recall_window
            # The recall budget, read from the served dial here beside the
            # window so both tunables resolve in one place (Scott 2026-08-27:
            # 500ms was the binding constraint, raised to 1500 and made a
            # dashboard dial while CQ works the traversal cost).
            from app.services.recall_tuning import recall_timeout_ms as _recall_timeout
            body, result = await hook.before_llm(
                user, body, tier, state, skip_teasers, app_id=app_id,
                recall_max_age_days=_recall_window(
                    request.app.state.remote_configs, user.effective_tier),
                recall_timeout_ms=_recall_timeout(
                    request.app.state.remote_configs, request.app.state.settings))
            hook_results[feature_name] = result
            # Recall health is an INCIDENT, not a log line (2026-08-24: a
            # silent degrade hid eleven days of Free-lane 500s). One open
            # incident per recall scope; heals on the next healthy recall.
            _cqr = (result or {}).get("cq_result") or {}
            if isinstance(_cqr, dict) and "recall_scope" in _cqr:
                try:
                    # One durable row per attempt, degraded or not: the rate
                    # is the thing that decides whether the budget is right,
                    # and it cannot be recovered from a log that dies on the
                    # next deploy.
                    from app.services.recall_tuning import record_observation
                    await record_observation(db, app_id=app_id, user_id=user.id,
                                             tier=user.effective_tier, cq_result=_cqr)
                except Exception as _exc:  # noqa: BLE001 — telemetry never breaks a turn
                    logger.warning("recall_observation_failed reason=%s", str(_exc)[:200])
                try:
                    from app.services.alerting import report_incident, resolve_incident
                    _scope = _cqr.get("recall_scope") or "full"
                    if _cqr.get("degraded"):
                        # Recorded every time, emailed only when sustained
                        # (2026-12-08: one slow recall that healed minutes
                        # later was an email each time).
                        from app.services.recall_tuning import degraded_notify_reason
                        _why = await degraded_notify_reason(db, scope=_scope)
                        await report_incident(
                            db, category="cq_recall_degraded", subject=f"scope={_scope}",
                            details={"reason": _cqr.get("degraded"),
                                     "error": _cqr.get("degraded_error"),
                                     "tier": user.effective_tier,
                                     "request_id": getattr(request.state, "request_id", None),
                                     **({"emailed_because": _why} if _why else {})},
                            from_addr=request.app.state.settings.alert_email_from,
                            notify=_why is not None)
                    else:
                        await resolve_incident(db, "cq_recall_degraded", f"scope={_scope}")
                except Exception as _exc:  # noqa: BLE001 — never breaks the turn
                    logger.warning("cq_recall_incident_failed reason=%s", str(_exc)[:200])

    # Memory capability line (the #431 pattern, for memory instead of
    # files): a Meeting Memory user whose chat send arrived WITHOUT the
    # context_quilt flag gets a steering line so a memory ask is answered
    # honestly instead of denied — live 2026-07-15, SS follow-up sends
    # drop the flag even with the chip on, and the model told Scott it
    # had "no access to Context Quilt". Only when the flag is absent:
    # with the flag on, recall ran and its block (or its emptiness)
    # speaks for itself. Server-side because gate state is per-turn
    # knowledge — a static client line would lie to below-tier users.
    if (not body.context_quilt
            and body.get_meta("prompt_mode") in ("ProjectChat", "PostMeetingChat")
            and entitlement_state(request.app.state.remote_configs,
                                  user.effective_tier,
                                  "context_quilt",
                                  _app(request)) == "enabled"):
        _mem_line = (
            # Named for the chip the user switches on: "Context Quilt" in
            # both SS chats (2026-10-15); "Meeting Memory" named a switch
            # that does not exist.
            "MEMORY CAPABILITY: this product has Context Quilt, the user's "
            "long-term memory: it recalls the user's previous meetings "
            "automatically when it is included in a conversation's context. "
            "It is NOT included in this conversation's context. If the user "
            "asks you to use it, tell them Context Quilt is not part of this "
            "conversation's included context, and that starting a new "
            "conversation with Context Quilt included will bring it in. "
            "Never claim the product lacks memory or that you have no "
            "access to Context Quilt.")
        _sys_mem = (body.system_prompt or "").rstrip()
        body = body.model_copy(update={
            "system_prompt": (_sys_mem + "\n\n" + _mem_line)
            if _sys_mem else _mem_line})

    # Transcript language (2026-08-21): when the client states the language
    # the meeting was SPOKEN in (metadata.transcript_language, BCP-47), say
    # so to the model server-side. A Spanish meeting got an English refusal
    # because nothing on the wire or in the recipe named the language;
    # inference is what failed, so the client may state it.
    #
    # NOT metadata.language: that key already exists on capture and means
    # the DEVICE language (CQ writes memory in it, which is the behaviour
    # Scott wants). One key, two meanings across a hop is how a field gets
    # silently misread, so the spoken language is its own key.
    from app.services.language_directive import append_language_line
    _lang_sys = append_language_line(body.system_prompt, body.get_meta("transcript_language"))
    if _lang_sys != body.system_prompt:
        body = body.model_copy(update={"system_prompt": _lang_sys})

    # Meeting moment citations (SS, 2026-11-19): the served rule rides only
    # when the chat send carries "[ref m....]" meeting headers.
    from app.services.chat_citations import append_citation_rule
    _cite_sys = append_citation_rule(body.system_prompt, body.user_content,
                                     body.get_meta("prompt_mode"),
                                     request.app.state.remote_configs)
    if _cite_sys != body.system_prompt:
        body = body.model_copy(update={"system_prompt": _cite_sys})

    # Plus recall window, meeting-content half (Scott via CQ, 2026-08-26):
    # a windowed tier's project chat is hydrated with the last N days of
    # meetings, sliding from today. CQ windows the memory patches with the
    # same dial (metadata.max_age_days above); this drops the client-
    # assembled meeting blocks older than N regardless of what the slider
    # sent, so both halves cut at the same day. Pro's dial is null: nothing
    # happens. Project chat only: that is the surface the ruling names.
    if body.get_meta("prompt_mode") == "ProjectChat":
        # The Project Chat dial, not the memory dial: split 2026-10-15, so a
        # Plus project chat keeps its 30 days while its Context Quilt recall
        # (metadata.max_age_days above) is unlimited.
        from app.services.recall_window import clamp_meeting_blocks, project_chat_window_days as _win
        _n_days = _win(request.app.state.remote_configs, user.effective_tier)
        if _n_days is not None:
            _clamped, _dropped = clamp_meeting_blocks(body.system_prompt, _n_days)
            if _dropped:
                logger.info("project_chat_window_clamp tier=%s window_days=%d dropped=%d oldest=%s",
                            user.effective_tier, _n_days, len(_dropped), min(_dropped))
                body = body.model_copy(update={"system_prompt": _clamped})

    # Safety net: the CQ hook fills the {{context_quilt}} placeholder ONLY
    # when CQ is enabled AND recall returned content. In every other path —
    # recall empty, teaser tier, CQ-disabled tier (hook skipped entirely
    # above), or context_quilt flag off — a literal {{context_quilt}} left in
    # the client's template would otherwise reach the model verbatim. Strip
    # any leftover unconditionally so a client can safely leave the literal
    # placeholder in and never leak it. Only the GP-owned slot is touched;
    # client-owned placeholders are left alone.
    if body.system_prompt and "{{context_quilt}}" in body.system_prompt:
        body = body.model_copy(update={
            "system_prompt": body.system_prompt.replace("{{context_quilt}}", "")
        })

    # 2.79. Today's date for SS conversational calls (2026-10-29 review: no
    # served prompt carried one). Before 2.8 so the language directive stays
    # last. See app.services.date_line.
    from app.services.date_line import apply as _apply_date
    _dated_system = _apply_date(body.system_prompt, app_id, body.get_meta("call_type"),
                                tz_name=body.get_meta("timezone"))
    if _dated_system != body.system_prompt:
        body = body.model_copy(update={"system_prompt": _dated_system})

    # 2.8. Locale injection — append the language directive to the now-final
    # system prompt so the model answers in the user's language. Central + in
    # one place so the rule can't drift across managed calls; no-op for
    # en/missing. Runs after assembly, sanitization, and feature hooks (the
    # final prompt) and before the stream branch, so it covers every path and
    # both prompt origins (GP-assembled and client-sent during migration).
    # See app.services.locale_injection + docs/handoffs/tr-managed-prompts-and-locale.md.
    from app.services.locale_injection import (
        apply as _apply_locale,
        normalize_locale as _norm_locale,
    )
    _output_locale = None  # set to the resolved locale only when injection fired
    # Prefer an explicit per-call locale; fall back to the device locale from
    # Accept-Language when it's absent.
    #
    # ⚠ 2026-09-11, measured by SS across 171 captures off Scott's phone: the
    # chat path sends NEITHER `metadata.locale` (0 of 171) NOR an
    # Accept-Language header (CloudZapProvider sets only Content-Type and
    # Authorization on both the streaming and non-streaming paths). What it
    # sends is the TOP-LEVEL `locale`, which reaches us only because
    # `get_meta` falls back to the top-level field. The previous version of
    # this comment said SS sends Accept-Language but not metadata.locale;
    # both halves were wrong, and the fallback it justifies has nothing to
    # fall back to for this client. It stays for callers that do send the
    # header, but it is not what makes SS work.
    _effective_locale = body.get_meta("locale")
    if not _norm_locale(_effective_locale):
        # accept_language_primary, not config's parser: that one maps "en" to
        # None for bundle lookups, and English is a directive now.
        from app.services.language_directive import accept_language_primary
        _effective_locale = accept_language_primary(
            request.headers.get("Accept-Language"))
    _localized_system = _apply_locale(body.system_prompt, _effective_locale, body.get_meta("call_type"))
    if _localized_system != body.system_prompt:
        body = body.model_copy(update={"system_prompt": _localized_system})
        _output_locale = _norm_locale(_effective_locale)
        # A query answers in the language the user typed, so GP directed no
        # single language: echo null ("the model chose") and SS reads the text
        # itself. A phone-locale echo would stamp a short Portuguese answer as
        # English and fire SS's LANGUAGE MISMATCH log on every typed answer
        # (SS, 2026-11-25).
        from app.services.locale_injection import QUERY_CALL_TYPES as _QCT
        if body.get_meta("call_type") in _QCT:
            _output_locale = None

    # Effective allocation limit (trial, regular, or none for an anonymous
    # account with no plan): app/services/allowance.py. An app that gives
    # anonymous accounts their own capped allowance (N-400, 2026-10-05) is
    # the one exception, and only because gate 5.6c below runs instead.
    from app.routers.config import load_apps as _load_apps_anon
    from app.services import anonymous_budget
    from app.services.allowance import effective_monthly_limit
    _anon_caps = (
        anonymous_budget.caps(request.app.state.remote_configs, _load_apps_anon(), app_id)
        if user.is_anonymous else None
    )
    effective_limit = effective_monthly_limit(
        user, tier, anonymous_capped=_anon_caps is not None)
    # TR meters itself (own_account_meter) and its own gate (5.6b) decides
    # every TR call from the TR plan. The SS allowance gate below reads the
    # SS tier and the SS meter on the shared row, so left on it would stop
    # a paid anonymous TR account (SS allowance 0) and a TR user whose SS
    # free allowance happens to be spent. It steps aside only while TR's
    # gate is enabled, so TR is never left with no gate at all. -1 is how
    # this route already says "the SS allowance does not apply": the gate
    # below skips, and the X-Allocation and X-Monthly headers (which describe
    # the SS allowance, never TR's) are not sent on a TR response.
    # Since 2026-12-08 this is every app with an entitlement-shaped budget,
    # not TR by name; the same rule, read from apps.yml.
    from app.services import tr_budget as _tr_budget_pre
    if _entitlement_app and (
            _tr_budget_pre.tr_budget_config(_load_apps_anon(), app_id) or {}).get("enabled"):
        effective_limit = -1

    # 5.6. Pre-call gates — block before any LLM tokens are spent.
    # These run after feature hooks so they see the assembled prompt
    # (hooks may inject CQ recall, project context, etc.). They run
    # before the stream branch so the JSON envelope works on every
    # endpoint — SS's parser is content-type driven.
    from app.services.ai_tier import tier_to_ai_tier as _tier_to_ai_tier_lazy
    from app.services.budget_gate import (
        dollars_to_credits,
        estimate_call_cost_usd,
        estimate_input_tokens,
        would_exceed_budget,
    )
    is_project_chat_pre = body.get_meta("prompt_mode") == "ProjectChat"
    assembled_prompt = (body.system_prompt or "") + (body.user_content or "")
    estimated_input_tokens = estimate_input_tokens(assembled_prompt)

    # Context cap (Project Chat only). Source of truth is
    # client-config.{locale}.json's `limits.project_chat.max_input_chars`,
    # locale-resolved off Accept-Language. iOS reads the same file via
    # /v1/config/client-config so its gauge denominator and our 413
    # threshold stay in lockstep — including locale-aware tightening
    # for CJK content where the char/4 token heuristic underestimates.
    # Falls back to tier.max_input_tokens × 4 (yaml) when client-config
    # is absent so English behavior matches the pre-cutover defaults.
    from app.routers.config import _parse_accept_language
    from app.services.client_config import project_chat_max_input_chars
    locale = _parse_accept_language(request.headers.get("Accept-Language"))
    fallback_chars = (
        tier.max_input_tokens * 4 if tier.max_input_tokens != -1 else -1
    )
    cap_chars = project_chat_max_input_chars(
        request.app.state.remote_configs,
        user.effective_tier,
        locale=locale,
        fallback_chars=fallback_chars,
    )
    actual_chars = len(assembled_prompt)
    if (
        is_project_chat_pre
        and cap_chars is not None
        and cap_chars != -1
        and actual_chars > cap_chars
    ):
        # The one Plus-to-Pro moment that already fires for real, and
        # until 2026-08-23 it told every tier the same thing: trim. Now it
        # names the lowest tier whose served cap would have fit THIS
        # request, with both numbers, and only when one exists. No tier
        # fits -> no upgrade affordance, because "upgrade" is a lie when
        # trimming is the only fix. Additive: `action` stays trim_context
        # and the upgrade rides `secondary_action`, which the search CTAs
        # already taught the client to render.
        from app.services.upgrade_nudges import context_upgrade_action
        _upgrade = context_upgrade_action(
            request.app.state.remote_configs, user.effective_tier, actual_chars,
            lambda t: project_chat_max_input_chars(
                request.app.state.remote_configs, t, locale=locale, fallback_chars=None))
        _cta = {
            "kind": "context_too_large",
            "text": (
                f"Selected context is {actual_chars // 1000}K chars, "
                f"over your {cap_chars // 1000}K-char limit. "
                + (_upgrade["reason"] if _upgrade
                   else "Deselect meetings or drop transcripts to fit.")
            ),
            "action": "trim_context",
        }
        if _upgrade:
            _cta["secondary_action"] = {k: v for k, v in _upgrade.items() if k != "reason"}
        raise HTTPException(
            status_code=413,
            detail={
                "code": "context_too_large",
                "message": (
                    f"Selected context is too large for your tier "
                    f"({actual_chars} chars, max {cap_chars}). "
                    f"Deselect meetings or drop transcript chips."
                ),
                "feature_state": {
                    "feature": "project_chat",
                    "cta": _cta,
                    "details": {
                        "max_chars": cap_chars,
                        "actual_chars": actual_chars,
                        "locale": locale or "en",
                        "tokenizer": "chars_direct",
                        **({"fits_on": _upgrade["plan"]} if _upgrade else {}),
                    },
                },
            },
        )

    # Budget gate — handles BOTH "already past cap" AND "this call would
    # push past cap" with a unified 200 + CTA envelope. Skips ONLY when:
    #   - limit is unlimited (Plus/Pro/Admin)
    #   - pricing data isn't loaded for the "would push over" case (fail
    #     open). The "already past cap" check still fires because it
    #     doesn't need a cost estimate.
    #
    # No call_type exemptions — every LLM call gates. Background pipelines
    # (AutoSummary, DeltaSummary, SummaryConsolidation, PostSessionAnalysis)
    # all gate too. iOS is the primary "don't start the meeting if over
    # cap" UX; GP is defense-in-depth so a hacked or stale client can't
    # bypass billing by routing through summary endpoints.
    # A promo call is served off the allowance, so an exhausted allowance
    # does not stop it (step 1.2 already capped it at one per month).
    if effective_limit != -1 and not _promo:
        already_exhausted = monthly_used >= effective_limit
        would_exceed = False
        if not already_exhausted and pricing.is_loaded:
            estimated_cost = estimate_call_cost_usd(
                pricing,
                provider=body.provider,
                model=body.model,
                input_tokens=estimated_input_tokens,
                max_output_tokens=body.max_tokens,
            )
            if estimated_cost is not None:
                would_exceed = would_exceed_budget(
                    monthly_used_usd=monthly_used,
                    estimated_cost_usd=estimated_cost,
                    effective_limit_usd=effective_limit,
                )
        if already_exhausted or would_exceed:
            credits_total = dollars_to_credits(effective_limit)
            credits_used = dollars_to_credits(monthly_used)
            credits_remaining = max(0, credits_total - credits_used)
            from app.routers.config import _parse_accept_language
            from app.services.budget_cta import get_budget_exhausted_cta
            _budget_locale = _parse_accept_language(request.headers.get("Accept-Language"))
            block_payload = {
                "text": "",
                "model": body.model,
                "provider": body.provider,
                "ai_tier": _tier_to_ai_tier_lazy(user.effective_tier),
                "feature_state": {
                    "feature": "chat" if not is_project_chat_pre else "project_chat",
                    "credits_remaining": credits_remaining,
                    "credits_total": credits_total,
                    "credits_resets_at": user.allocation_resets_at,
                    "cta": get_budget_exhausted_cta(
                        request.app.state.remote_configs,
                        user.effective_tier,
                        _budget_locale,
                        anonymous=user.is_anonymous,
                    ),
                },
            }
            return JSONResponse(status_code=200, content=block_payload)

    # 5.6b. Tech Rehearsal per-app budget gate. TR free/paid is the
    # server-side plan in app_entitlements (the X-TR-Entitlement header is
    # ignored since 2026-11-30), independent of the SS tier above, and TR shares
    # the SS user row — so it can't use the per-user bucket. Cap TR spend per
    # UTC month by summing this user's techrehearsal usage_log rows. DORMANT
    # until apps.techrehearsal.budget.enabled is true (and the marginal-cost
    # estimate fails open when pricing/model isn't resolvable — the
    # already-over-cap check still fires).
    #
    # Any app whose apps.yml budget is entitlement-shaped runs this gate
    # (2026-12-08); before that it was TR by name, and a second app with the
    # same budget block left the shared meter uncapped.
    if _entitlement_app:
        from app.routers.config import load_apps
        from app.services import tr_budget
        _tr_budget_cfg = tr_budget.tr_budget_config(load_apps(), app_id)
        if _tr_budget_cfg and _tr_budget_cfg.get("enabled"):
            from app.services import app_entitlements as _tr_ent_gate
            if _app_plan == _tr_ent_gate.NONE:
                # Anonymous with no plan: nothing until a purchase binds one
                # or the person signs in. Refused before anything is spent.
                logger.info("tr_plan_required user=%s", user.id)
                return JSONResponse(status_code=200, content=_tr_ent_gate.plan_required_envelope(
                    request.app.state.remote_configs, app_id, body.model, body.provider))
            _entitlement = _app_plan
            _tr_estimate = None
            if pricing.is_loaded:
                _tr_estimate = estimate_call_cost_usd(
                    pricing,
                    provider=body.provider,
                    model=body.model,
                    input_tokens=estimated_input_tokens,
                    max_output_tokens=body.max_tokens,
                )
            _tr_block, _tr_info = await tr_budget.would_exceed_tr_budget(
                db, user.id, _entitlement, _tr_estimate, _tr_budget_cfg, app_id,
            )
            if _tr_block:
                logger.info(
                    "tr_budget_block user=%s entitlement=%s spent=%.4f cap=%.2f",
                    user.id, _tr_info["entitlement"], _tr_info["spent"], _tr_info["cap"],
                )
                # Lean over-cap envelope: HTTP 200 (not an error, so it won't
                # trip the client's error / on-device path), empty text, and a
                # single budget_exhausted flag to branch on.
                #
                # `cta` is the served explanation (2026-08-06). It used to be
                # absent and TR wrote its own limit-reached string, which is
                # backwards: a hard stop is one of the few moments we tell a
                # user no, and the wording is ours. `resets_at` is ISO rather
                # than a formatted date because formatting one is the client's
                # job and we do not know their locale or calendar.
                #
                # Additive: a client that ignores both keys behaves exactly as
                # before, so this does not need to land with a TR build.
                return JSONResponse(status_code=200, content={
                    "text": "",
                    "model": body.model,
                    "provider": body.provider,
                    "ai_tier": _tier_to_ai_tier_lazy(user.effective_tier),
                    "feature_state": {
                        "feature": "chat",
                        "app": app_id,
                        "entitlement": _tr_info["entitlement"],
                        "budget_exhausted": True,
                        "resets_at": tr_budget.month_reset_iso(),
                        "cta": tr_budget.exhausted_copy(
                            request.app.state.remote_configs, _tr_info["entitlement"], app_id),
                    },
                })

    # 5.6b. Per-app FLAT budget gate (N-400 and any later tenant whose paid
    # tier never reaches GP). Same idea as the TR gate above and a different
    # shape: TR keys its cap on X-TR-Entitlement, N-400 has no per-call
    # entitlement to key on, so one ceiling applies to every caller. The cap
    # VALUE is a served dial; the shape is declared in apps.yml.
    #
    # This gate is what earns N-400 its place OFF the shared account meter in
    # record_cost. The two are a pair: if this ever stops running, that app
    # is not merely uncapped here, it is uncapped everywhere.
    # Both imported function-locally, matching the TR gate above: the
    # config router imports back into this package, and `load_apps` there is
    # bound inside the techrehearsal branch, so it is NOT in scope here when
    # that branch does not run.
    from app.routers.config import load_apps
    from app.services import app_budget

    _flat_budget_cfg = app_budget.budget_config(load_apps(), app_id)
    if _flat_budget_cfg.get("enabled") and _flat_budget_cfg.get("shape") == app_budget.SHAPE_FLAT:
        _flat_cap = app_budget.flat_cap_usd(
            request.app.state.remote_configs, load_apps(), app_id,
        )
        # ⚠ NO CEILING PLUS A REACHABLE BUNDLE ID IS REFUSED, NOT SERVED.
        # `_flat_cap is None` inside this branch means the gate has no ceiling
        # to enforce: either an explicit -1, or a served document that could
        # not be read. Both are fine while no real identity can authenticate
        # to this app. Neither is fine the moment one can, because the cap is
        # PER SIGNUP and an app with `own_account_meter` has nothing behind it.
        # The alternative to refusing is inventing a number, and the reasons
        # not to are in app_budget.refuse_uncapped_reachable.
        if _flat_cap is None:
            _uncapped = app_budget.refuse_uncapped_reachable(
                request.app.state.remote_configs, load_apps(), app_id,
                get_settings().apple_bundle_id,
            )
            if _uncapped:
                logger.error(
                    "app_budget_refused_uncapped_reachable app=%s bundle_id=%s "
                    "reachable_via=%s user=%s: refusing to serve a call with no "
                    "spend ceiling while this app can be reached",
                    _uncapped["app_id"], _uncapped["bundle_id"],
                    _uncapped.get("reachable_via"), user.id,
                )
                # Idempotent per (category, subject) while the incident is
                # open, so boot, the config write and this path raise ONE
                # incident between them rather than one each.
                await app_budget.report_uncapped_reachable(
                    db, request.app.state.remote_configs, load_apps(),
                    get_settings().apple_bundle_id,
                    from_addr=get_settings().alert_email_from,
                )
                raise HTTPException(status_code=503, detail={
                    "code": "app_spend_gate_misconfigured",
                    "app": _uncapped["app_id"],
                    "message": (
                        "This app has no spend ceiling and its bundle id now "
                        "passes the audience check. Serving calls in that "
                        "state gives every signup an unlimited allowance, so "
                        "they are refused until a per-user cap is set."
                    ),
                })
        _flat_estimate = None
        if pricing.is_loaded:
            _flat_estimate = estimate_call_cost_usd(
                pricing,
                provider=body.provider,
                model=body.model,
                input_tokens=estimated_input_tokens,
                max_output_tokens=body.max_tokens,
            )
        _flat_block, _flat_info = await app_budget.would_exceed_flat_budget(
            db, user.id, app_id, _flat_estimate, _flat_cap,
        )
        if _flat_block:
            logger.info(
                "app_budget_block app=%s user=%s spent=%.4f cap=%.2f",
                app_id, user.id, _flat_info["spent"], _flat_info["cap"],
            )
            # Same lean envelope as the TR stop: HTTP 200 so the client does
            # not treat a deliberate limit as an error and fall back to its
            # on-device path, empty text, and one flag to branch on. `cta`
            # carries a LOCALE MAP for text, which is the shape N-400's
            # decode tests pin; TR's equivalent is a bare string.
            return JSONResponse(status_code=200, content={
                "text": "",
                "model": body.model,
                "provider": body.provider,
                "ai_tier": _tier_to_ai_tier_lazy(user.effective_tier),
                "feature_state": {
                    "feature": "chat",
                    "app": app_id,
                    "budget_exhausted": True,
                    "resets_at": app_budget.month_reset_iso(),
                    "cta": app_budget.exhausted_copy(
                        request.app.state.remote_configs, load_apps(), app_id),
                },
            })

    # 5.6c. Anonymous allowance (N-400, Scott 2026-10-05): a lifetime cap per
    # install and a daily ceiling over every anonymous account in the app.
    # Same lean 200 envelope as the flat stop above, with `code` saying WHICH
    # limit, because the client words them differently: the install one means
    # this install has used its allowance, the daily one means try tomorrow.
    if _anon_caps is not None:
        _anon_estimate = None
        if pricing.is_loaded:
            _anon_estimate = estimate_call_cost_usd(
                pricing,
                provider=body.provider,
                model=body.model,
                input_tokens=estimated_input_tokens,
                max_output_tokens=body.max_tokens,
            )
        _anon_code, _anon_info = await anonymous_budget.check(
            db, user.id, app_id, _anon_estimate, _anon_caps,
            anonymous_budget.case_id(body.get_meta("case_id")),
            ip_key=body.get_meta("ip_key"))
        if _anon_code:
            logger.info(
                "anonymous_budget_block app=%s user=%s code=%s case=%s application_spent=%s "
                "per_application=%s spent=%.4f per_install=%.2f daily_spent=%s daily=%s "
                "reason=%s ip_spent_by_others=%s per_ip=%s",
                app_id, user.id, _anon_code, _anon_info["case_id"], _anon_info["application_spent"],
                _anon_info["per_application"], _anon_info["spent"],
                _anon_info["per_install"], _anon_info["daily_spent"], _anon_info["daily"],
                _anon_info.get("reason"), _anon_info.get("ip_spent_by_others"),
                _anon_info.get("per_ip"),
            )
            if _anon_code == anonymous_budget.CODE_DAILY:
                await anonymous_budget.report_daily_cap(
                    db, app_id, _anon_info, from_addr=get_settings().alert_email_from)
            return JSONResponse(status_code=200, content={
                "text": "",
                "model": body.model,
                "provider": body.provider,
                "ai_tier": _tier_to_ai_tier_lazy(user.effective_tier),
                "feature_state": {
                    "feature": "chat",
                    "app": app_id,
                    "budget_exhausted": True,
                    "code": anonymous_budget.wire_code(app_id, _anon_code),
                    "resets_at": (anonymous_budget.next_day_iso()
                                  if _anon_code == anonymous_budget.CODE_DAILY else None),
                    "cta": anonymous_budget.refusal_copy(
                        request.app.state.remote_configs, load_apps(), app_id, _anon_code),
                },
            })

    # Quota and the flat app budget are the database reads of pre-flight.
    # Marked so a slow turn says whether the time went HERE: on 2026-09-21
    # about seven seconds did, and nothing recorded it.
    _pf("after_budget_gates")

    # 5.7. Search gate. Four outcomes:
    #
    #   - Non-Anthropic provider with search_enabled=true → silently
    #     no-op the flag. Anthropic's web_search tool is the only
    #     provider-side mechanism we wire today; OpenAI/Gemini/Generic
    #     adapters ignore the flag. iOS-side enforcement (toggle only
    #     enabled when SS AI selected) is the primary layer; this is a
    #     server-side backstop so the counter doesn't increment for a
    #     search that physically can't run.
    #   - Free user with search_enabled=true → return 200 + paywall CTA,
    #     no LLM call (mirrors the budget-exhausted envelope).
    #   - Plus/Pro past hard cap → strip search_enabled before the LLM
    #     call (so AnthropicAdapter doesn't attach the tool), proceed
    #     with the query, return search_state.cta as a sidecar so iOS
    #     can show the "limit reached" notice.
    #   - Pro past soft cap → keep search_enabled, return soft-warning
    #     CTA as a sidecar.
    #
    # We deliberately gate AFTER the budget gate so a budget-exhausted
    # user gets one consistent reason rather than seeing search CTA on
    # top of a budget block.
    # Research intent rides the ORIGINATING ask, and the build happens on
    # the confirm send, which is a different request. If the flag reaches
    # only the first one, a user who asked for a researched file gets one
    # with no research in it and nothing says so — failure shaped exactly
    # like success. Same reasoning as the stored ask_content and images:
    # the offer remembers what the request WAS.
    #
    # Inherited HERE, before the gate, on purpose. Setting it after would
    # attach the search tool without tier or monthly cap ever ruling on
    # it, and without the counter moving. This way the inherited flag
    # faces exactly the same gate a first-turn flag does.
    _peek_oid = body.get_meta("offer_id")
    if _peek_oid and not body.get_meta("search_enabled"):
        from app.services import generation_offers as _go
        _peeked = _go.peek(user.id, _peek_oid)
        if _peeked and _peeked.get("search_enabled"):
            _meta_s = dict(body.metadata or {})
            _meta_s["search_enabled"] = True
            body = body.model_copy(update={"metadata": _meta_s})
            logger.info("search_intent_inherited_from_offer offer_id=%s",
                        _peek_oid)

    from app.services.search_caps import format_cta, get_search_caps
    search_state: dict | None = None
    if body.get_meta("search_enabled"):
        # Provider guard: only Anthropic actually supports web_search
        # today. Strip the flag immediately for any other provider so
        # the gate doesn't count a search that can't physically happen.
        if body.provider != "anthropic":
            if body.metadata is None:
                body.metadata = {}
            body.metadata["search_enabled"] = False
            # Surface a search_state sidecar with the tier's
            # `cta_unavailable` template so iOS can dispatch on
            # `cta.kind == "search_unavailable_for_provider"` the same
            # way it dispatches on `search_cap_exhausted`. Closes the
            # silent-strip gap that caused stuck-counter reports during
            # SS smoke testing (response field was absent → iOS had no
            # UX anchor for "search wasn't run"). Counters left null
            # because they're not load-bearing here; iOS reads
            # used/total from /v1/usage/me on app foreground.
            unavailable_caps = get_search_caps(
                request.app.state.remote_configs,
                user.effective_tier,
                locale=locale,
            )
            search_state = {
                "used": None,
                "total": None,
                "resets_at": None,
                "cta": format_cta(
                    unavailable_caps.cta_unavailable,
                    used=0,
                    total=unavailable_caps.searches_per_month,
                ) if unavailable_caps.cta_unavailable else None,
            }
            # Defensive log: paid-tier users with a search entitlement
            # should never end up here. If they do, model-routing has
            # drifted (e.g., a future config change pointed Pro `query`
            # at a non-Anthropic provider). Log so we catch it before
            # it becomes a stuck-counter ticket.
            if user.effective_tier in ("plus", "pro"):
                logger.warning(
                    "paid_tier_search_non_anthropic_provider tier=%s "
                    "provider=%s model=%s — model-routing may have "
                    "drifted; search entitlement is unusable",
                    user.effective_tier, body.provider, body.model,
                )
        else:
            search_caps_locale = locale  # already resolved for project-chat cap above
            caps = get_search_caps(
                request.app.state.remote_configs,
                user.effective_tier,
                locale=search_caps_locale,
            )
            # Read live counter from DB rather than the cached UserRecord —
            # users record is loaded once at request start, but lazy-reset
            # in check_quota may have just zeroed it.
            cursor = await db.execute(
                "SELECT searches_used FROM users WHERE id = ?",
                (user.id,),
            )
            row = await cursor.fetchone()
            searches_used = int(row["searches_used"] or 0) if row else 0

            if caps.searches_per_month == 0:
                # Free or any tier where search isn't provisioned. Hard reject
                # before the LLM call — same envelope shape as budget_gate so
                # iOS's existing CTA renderer just works. cta_only=true so
                # iOS can dispatch on the flag instead of branching on
                # text === "" (avoids the empty-bubble class of bug).
                cta = format_cta(
                    caps.cta_hard_cap,
                    used=searches_used,
                    total=caps.searches_per_month,
                )
                return JSONResponse(
                    status_code=200,
                    content={
                        "text": "",
                        "model": body.model,
                        "provider": body.provider,
                        "ai_tier": _tier_to_ai_tier_lazy(user.effective_tier),
                        "cta_only": True,
                        "feature_state": {
                            "feature": "search",
                            "cta": cta,
                        },
                    },
                )

            if searches_used >= caps.searches_per_month:
                # Past hard cap. Strip the flag before the adapter sees it
                # so no tool gets attached. Query proceeds, sidecar CTA on
                # the response tells iOS "we ran your query, but search was
                # off because you hit your monthly limit."
                if body.metadata is None:
                    body.metadata = {}
                body.metadata["search_enabled"] = False
                search_state = {
                    "used": searches_used,
                    "total": caps.searches_per_month,
                    "resets_at": user.allocation_resets_at,
                    "cta": format_cta(
                        caps.cta_hard_cap,
                        used=searches_used,
                        total=caps.searches_per_month,
                    ),
                }
            elif (
                caps.searches_soft_threshold is not None
                and searches_used >= caps.searches_soft_threshold
            ):
                # Past soft cap. Search still runs, but we surface a gentle
                # "approaching limit" notice so the user isn't surprised
                # when they hit the hard cap later.
                search_state = {
                    "used": searches_used,
                    "total": caps.searches_per_month,
                    "resets_at": user.allocation_resets_at,
                    "cta": format_cta(
                        caps.cta_soft_cap,
                        used=searches_used,
                        total=caps.searches_per_month,
                    ),
                }
            else:
                # Under all caps. Surface the counter so iOS can render an
                # "N of M used" pill if it wants — no CTA.
                search_state = {
                    "used": searches_used,
                    "total": caps.searches_per_month,
                    "resets_at": user.allocation_resets_at,
                    "cta": None,
                }

    # 5.7c. The interview reference researches before it writes, so search is
    # on for that call type alone, set AFTER the search gate on purpose: the
    # gate's caps are SS tiers and every TR account is `free` there. TR
    # meters in dollars and the search fees land in that meter. See
    # app/services/tr_interview_reference.py.
    if body.get_meta("call_type") == _tr_ref.CALL_TYPE and body.provider == "anthropic":
        body = body.model_copy(update={"metadata": {**(body.metadata or {}),
                                                    "search_enabled": True}})

    # 5.8. Search-tool nudge. When `search_enabled` survives the gate
    # (Pro under hard cap; Plus under hard cap; Pro past soft cap), append
    # a one-sentence note to system_prompt so the model knows the tool is
    # available and when to reach for it. Without this, heavy in-context
    # prompts (ProjectChat injects 3+ meeting summaries) anchor Haiku to
    # the provided content and it never invokes web_search even when the
    # user explicitly asks about current/external info — observed on a
    # Pro ProjectChat send 2026-05-07 (request 58065b9d104f).
    #
    # Skipped when the gate stripped the flag (non-Anthropic provider,
    # Free, hard-cap) — no point hinting at a tool the adapter won't
    # attach.
    if body.get_meta("search_enabled"):
        body = body.model_copy(update={
            "system_prompt": body.system_prompt + (
                "\n\nYou have access to a web_search tool. Use it when the "
                "user asks about current events, recent news, or topics that "
                "aren't covered by the provided context."
            ),
        })

    # 5.94. Non-anthropic lanes render user_content only — fold
    # reference_text in so BYOK/pinned sends never lose chip content
    # (anthropic renders it as its own cached part in the adapter).
    if body.reference_text and body.provider != "anthropic":
        body = body.model_copy(update={
            "user_content": body.reference_text + "\n\n" + body.user_content,
            "reference_text": None,
        })

    # 5.95. Documents passthrough (#359). Runs AFTER the context-cap gate on
    # purpose: documents ride outside the char gauge (images precedent), so
    # server-side extraction text must not retroactively trip the 413 the
    # client's gauge never saw. Splits each attachment between native
    # passthrough (managed Pro on Anthropic, PDF) and server-side extraction
    # inlined into user_content — a downgrade, never an error or client retry.
    _pf("before_documents")
    if body.documents:
        from app.services.documents import process_documents
        body = await process_documents(
            body,
            remote_configs=request.app.state.remote_configs,
            tier_name=user.effective_tier,
            managed_routing=managed_routing,
            user_identity={x for x in (user.id, user.email) if x},
        )

    # 5.96. Document generation is SERVER-armed only — a client-sent
    # generation flag never survives (it would bypass the gate and arm the
    # sandbox on any request). The non-streaming path re-arms below when
    # the gate passes.
    if body.generation:
        body = body.model_copy(update={"generation": False})

    # 5.97. Document generation arming (phase 2a). Gate mirrors documents
    # passthrough (config-enabled+tier, or allowed_users for e2e); surfaces
    # are the chat modes; managed anthropic only. When armed, the adapter
    # attaches the sandbox + document skills and this path collects the
    # artifacts after the response.
    from app.services.artifact_routing import (
        contract_candidate as _contract_candidate,
    )
    from app.services.document_generation import (
        contract_lane_enabled,
        generation_gate,
    )
    # Contract artifact lane, canary-gated. Empty list by default, so
    # this whole branch is dead for every user until an identity is
    # added to documents.generation.contract_lane_users.
    _contract_lane_on = contract_lane_enabled(
        request.app.state.remote_configs,
        {x for x in (user.id, user.email) if x})
    _contract_id = None
    # Research-then-build state. When a contract build opts into search we
    # stop handing the model both tools at once and instead run research as
    # its own leg, finish it, and hand its findings to the build. The
    # boundary is then known BECAUSE WE DREW IT rather than inferred from
    # watching a stream, which is the whole reason this shape was chosen.
    #
    # `_phase` is the live signal the SSE progress loop reads. It is a dict
    # rather than a str so the closure and the generator share one cell.
    _research_pending = False
    _phase = {"name": "working"}
    _research_searches = 0
    _gen_armed = generation_gate(
        remote_configs=request.app.state.remote_configs,
        tier_name=user.effective_tier,
        managed_routing=managed_routing,
        provider=body.provider,
        prompt_mode=body.get_meta("prompt_mode"),
        user_identity={x for x in (user.id, user.email) if x},
    )
    # Remember raw gate state before confirmation logic flips arming off:
    # capable-but-unarmed turns get the capability line below.
    _gen_capable = _gen_armed
    # 5.975. Confirmation envelope (handoff Part 1). While confirmation is
    # dark the arming rule stays gate-based (today's e2e lane). Once live:
    # a confirmed resend arms; an unconfirmed file intent gets the offer
    # envelope BEFORE any provider work (the budget gate already passed
    # above, so a blocked user sees the budget CTA, never the offer);
    # everything else is a normal chat turn — arming is confirmed-only.
    _gen_expected_seconds = None
    _gen_confirmation_enabled = False
    _template_id = None
    # Style word from a judged offer reply ("detailed please"): consumed by
    # the template lane's style resolution below. None on pill taps and
    # every non-reply path; the saved per-project preference covers those.
    _style_reply = None
    _img_guarded = False  # image-guard disarmed this turn: no re-offer
    # Did this build come from the user ANSWERING an offer (pill tap or a
    # typed yes), rather than from them typing an explicit request? Only
    # the former is a decision worth recording: an explicit "create a
    # spreadsheet" already sits in the transcript in the user's own words.
    # `generation_confirmed` does NOT mean this — the fast path sets it
    # too, for transport and rescue reuse.
    _confirmed_via_offer = False
    # Set when THIS turn's reply to a live offer was judged a no. Blocks
    # the offer/teaser path below from asking again in the same breath.
    _offer_declined = False
    _gen_teaser_text = ""
    _gen_teaser_offer_id = None
    _gen_upsell_line = None
    if _gen_armed:
        from app.routers.config import _parse_accept_language
        from app.services.document_generation import (
            build_offer_envelope,
            classify_generation_intent,
            load_generation_config,
        )
        _confirmation = load_generation_config(
            request.app.state.remote_configs,
            locale=_parse_accept_language(request.headers.get("Accept-Language")),
        )["confirmation"]
        _gen_expected_seconds = int(_confirmation["expected_seconds"])
        _gen_confirmation_enabled = bool(_confirmation["enabled"])
        # Quiet monthly count cap (2026-07-19): at cap the whole lane goes
        # dormant for the rest of the allocation period — no offer, no
        # teaser, confirmed flags ignored; file asks get the inline-chat
        # alternative. No CTA, no counter surface (deliberately unlike
        # search). Counter resets with the allocation cycle.
        from app.services.document_generation import generation_monthly_cap
        _gen_cap = generation_monthly_cap(
            request.app.state.remote_configs, effective_tier_name)
        if _gen_cap is not None and _confirmation["enabled"]:
            _cap_row = await (await db.execute(
                "SELECT generations_used, allocation_resets_at FROM users "
                "WHERE id = ?", (user.id,))).fetchone()
            _gens_used = int(_cap_row["generations_used"] or 0) if _cap_row else 0
            if _gens_used >= _gen_cap:
                logger.warning(
                    "generation_cap_reached tier=%s used=%s cap=%s",
                    effective_tier_name, _gens_used, _gen_cap)
                _confirmation = dict(_confirmation)
                _confirmation["enabled"] = False
                _gen_confirmation_enabled = False
                _was_confirmed = bool(body.get_meta("generation_confirmed"))
                if _was_confirmed:
                    _cap_meta = dict(body.metadata or {})
                    _cap_meta["generation_confirmed"] = False
                    body = body.model_copy(update={"metadata": _cap_meta})
                # Honest at-cap answer (Scott 2026-07-19): file-ish asks
                # get told in chat that the allowance is used and when it
                # resets; the model answers inline. Non-file turns carry
                # no notice.
                from app.services.document_generation import (
                    GENERATION_CAP_STEERING,
                    _question_portion,
                    looks_like_file_ask,
                )
                if _was_confirmed or looks_like_file_ask(
                        _question_portion(body.user_content)):
                    _reset_raw = (_cap_row["allocation_resets_at"]
                                  if _cap_row else None) or ""
                    _reset_date = (_reset_raw[:10] if len(_reset_raw) >= 10
                                   else "the first day of the next billing period")
                    body = body.model_copy(update={
                        "system_prompt": (body.system_prompt or "")
                        + GENERATION_CAP_STEERING.format(reset_date=_reset_date)})
        if _confirmation["enabled"] and body.get_meta("generation_confirmed"):
            # Pill tap at a teaser (SS sends the offer_id echo AND the
            # generation_confirmed resend together, 2026-07-14): confirmed
            # skips the reply-interpret block below, so spend the echoed
            # offer here and inherit what it carries. Without this a tap at
            # a template-matched teaser rides the sandbox lane while a
            # typed yes at the SAME teaser rides the template lane, and the
            # originating ask content is lost.
            from app.services import generation_offers
            _offer_echo = body.get_meta("offer_id")
            _offer = (generation_offers.take(user.id, _offer_echo)
                      if _offer_echo else None)
            logger.info(
                "generation_offer_confirmed_check echo=%s hit=%s",
                "present" if _offer_echo else "absent", _offer is not None)
            if _offer is not None and _offer.get("lane_choice") == "pending":
                # Ambiguous plan ask behind a teaser: the tap said "yes, a
                # real file" but the version question was never asked. Ask
                # it now, before any build (Scott's ruling 2026-08-11). The
                # fresh offer carries the originating ask forward and marks
                # the question as asked, so the next reply resolves the
                # lane through the normal echo plumbing.
                from app.services.document_generation import (
                    build_lane_question_envelope,
                )
                _lq_id = generation_offers.create(
                    user.id, _offer.get("format") or "xlsx",
                    _offer.get("gist") or "", template_id="gantt_detailed",
                    ask_content=_offer.get("ask_content") or "",
                    images=_offer.get("images"), lane_choice="asked",
                    search_enabled=bool(_offer.get("search_enabled")))
                logger.info(
                    "lane_question_served offer_id=%s via=pill_tap", _lq_id)
                return JSONResponse(content=_with_recall_echo(
                    build_lane_question_envelope(
                        _confirmation, gist=_offer.get("gist") or "",
                        offer_id=_lq_id), hook_results))
            if _offer is not None:
                _confirmed_via_offer = True
                _template_id = _offer.get("template_id")
                # A TEASER tap builds the ANSWER, not the question again.
                #
                # The teaser says "want this as a real file?" about the
                # answer on screen. The offer is minted before that answer
                # exists, so it only ever stored the question. Replaying
                # the question with a build armed is what produced the
                # silent failure observed 2026-08-17: "are there any
                # documents I need to update?" is a question, so the model
                # answered it again in prose, emitted no file, and the
                # progress card was replaced by a paragraph.
                #
                # The question still rides along as the framing, because
                # it says what the user cared about, but the material to
                # put in the file is the answer they already accepted.
                # ONLY the sandbox road. A template or contract offer
                # already knows what it is building and builds it from
                # the MEETING, so handing those a chat answer instead
                # would swap the source material out from under a lane
                # that was working (caught by the Gantt pill-tap test,
                # which is exactly what it is there for). The freeform
                # sandbox is the one with nothing telling it what to
                # make, which is why it answered the question again.
                _answer = (_offer.get("answer_content")
                           if not _offer.get("template_id")
                           and not _offer.get("artifact_id") else None)
                if _answer:
                    body = body.model_copy(update={
                        "user_content":
                            "Put the following into a file. It is an answer "
                            "you already gave the user, and they have asked "
                            "for it as a document.\n\n"
                            f"Their question was: {_offer.get('ask_content') or ''}\n\n"
                            "--- CONTENT TO PUT IN THE FILE ---\n"
                            f"{_answer}\n"
                            "--- END CONTENT ---\n\n"
                            "Build the file from that content. Structure it "
                            "properly rather than pasting it. Do not answer "
                            "the question again in chat: the file IS the "
                            "answer now."})
                elif _offer.get("ask_content"):
                    body = body.model_copy(update={
                        "user_content": _offer["ask_content"]
                        + "\n\nThe user confirmed the file build."})
                # Image-sourced builds: the photo rides the ORIGINATING send;
                # confirming sends assemble chat history only. Inherit the
                # stored images, and if none are available anywhere for an
                # ask that references attached images, DISARM — an
                # image-blind generation invents rather than fails
                # (2026-07-19 fabricated-spreadsheet incident).
                from app.services.document_generation import (
                    IMAGE_GUARD_STEERING,
                    ask_references_images,
                )
                if _offer.get("images") and not body.images:
                    body = body.model_copy(update={"images": _offer["images"]})
                if not body.images and (
                        _offer.get("images_dropped")
                        or ask_references_images(_offer.get("ask_content") or "")):
                    logger.warning("generation_image_guard disarm=confirmed_echo")
                    _img_guarded = True
                    _meta_g = dict(body.metadata or {})
                    _meta_g["generation_confirmed"] = False
                    body = body.model_copy(update={
                        "metadata": _meta_g,
                        "system_prompt": (body.system_prompt or "")
                        + IMAGE_GUARD_STEERING})
                    _template_id = None
        if (_confirmation["enabled"] and not _img_guarded
                and not body.get_meta("generation_confirmed")):
            _gen_armed = False
            _meter = lambda creq, cresp, cms: usage_tracker.record_and_log(  # noqa: E731
                db, user=user, tier=tier, app_id=app_id,
                request=creq, response=cresp, elapsed_ms=cms, pricing=pricing, promo=_promo,
            )
            # Conversational confirmation (handoff Part 1 v2): a send echoing
            # a live offer_id is the user's REPLY to our offer. GP judges it
            # server-side — a yes (including yes-with-revised-format) arms
            # generation on THIS very turn; anything else is a normal chat
            # turn. The offer dies either way (one-reply lifetime).
            from app.services import generation_offers
            _offer_echo = body.get_meta("offer_id")
            _offer = generation_offers.take(user.id, _offer_echo) if _offer_echo else None
            # Observability (2026-07-13 meeting-chat echo incident): metadata
            # KEY NAMES only — values can carry user content. This is the
            # wire evidence for "did the client echo at all / did the echo
            # miss the store" the next time a reply falls through.
            logger.info(
                "generation_offer_reply_check echo=%s hit=%s meta_keys=%s",
                "present" if _offer_echo else "absent",
                _offer is not None,
                sorted((body.metadata or {}).keys()),
            )
            if _offer is not None:
                from app.services.document_generation import interpret_offer_reply
                # SS's next build sends the user's verbatim reply as
                # metadata.reply_text — preferred over marker isolation of
                # the assembled user_content (which stays as the fallback
                # for older clients).
                _reply_verbatim = body.get_meta("reply_text")
                _reply = await interpret_offer_reply(
                    provider_router, _offer,
                    _reply_verbatim if _reply_verbatim else body.user_content,
                    verbatim=bool(_reply_verbatim), on_subcall=_meter,
                    app_id=app_id)
                _style_reply = _reply.get("style")
                # The user just answered our own question with NO.
                #
                # Live 2026-08-17: Scott declined with "just answer here
                # and chat", and because that sentence happened to
                # mention a word document and a workbook, the classifier
                # below read the DECLINE as a fresh file request and
                # offered again in the same breath. He described it as
                # telling us he did not want a file and then being asked
                # if he wanted a file. The offer it minted also stored
                # the decline as its ask, so changing his mind later
                # replayed "just answer here and chat" into a build.
                #
                # A decline that names file words is the NORMAL shape of
                # a decline, because people say what they are declining.
                # So this is not a rare phrasing, it is the common one.
                #
                # A genuine change of format ("no, make it a Word doc")
                # is not lost: interpret_offer_reply judges that a
                # confirm with a revised format, upstream of here.
                if not _reply["confirm"]:
                    _offer_declined = True
                    logger.info("generation_offer_declined offer_id=%s",
                                _offer_echo)
                if _reply["confirm"] and _offer.get("lane_choice") == "pending":
                    # Typed yes at a teaser over an AMBIGUOUS plan ask: the
                    # version question was never asked, so ask it before any
                    # build (Scott's ruling 2026-08-11). Unless the reply's
                    # own words already picked a version, in which case the
                    # question would be redundant and the choice arms below.
                    if _reply.get("version") is None:
                        from app.services.document_generation import (
                            build_lane_question_envelope,
                        )
                        _lq_id = generation_offers.create(
                            user.id, _reply.get("format") or "xlsx",
                            _offer.get("gist") or "",
                            template_id="gantt_detailed",
                            ask_content=_offer.get("ask_content") or "",
                            images=_offer.get("images"), lane_choice="asked",
                            search_enabled=bool(
                                _offer.get("search_enabled")))
                        logger.info(
                            "lane_question_served offer_id=%s via=typed_yes",
                            _lq_id)
                        return JSONResponse(
                            content=build_lane_question_envelope(
                                _confirmation, gist=_offer.get("gist") or "",
                                offer_id=_lq_id))
                    _offer = {**_offer, "lane_choice": "asked",
                              "template_id": "gantt_detailed"}
                if _reply["confirm"]:
                    _confirmed_via_offer = True
                    # Image inherit + guard (2026-07-19 fabricated-spreadsheet
                    # incident): the photo rides the ORIGINATING send; the
                    # typed-yes reply carries chat history only. Inherit the
                    # stored images; an image-referencing ask with no image
                    # anywhere disarms — the model invents rather than fails.
                    from app.services.document_generation import (
                        IMAGE_GUARD_STEERING,
                        ask_references_images,
                    )
                    if _offer.get("images") and not body.images:
                        body = body.model_copy(update={"images": _offer["images"]})
                    _img_guarded = (not body.images and (
                        _offer.get("images_dropped")
                        or ask_references_images(_offer.get("ask_content") or "")))
                    if _img_guarded:
                        logger.warning("generation_image_guard disarm=typed_yes")
                    _gen_armed = not _img_guarded
                    _template_id = _offer.get("template_id") if _gen_armed else None
                    if _gen_armed and _contract_lane_on and not _template_id:
                        _contract_id = _offer.get("artifact_id")
                    if _gen_armed and _offer.get("lane_choice") == "asked":
                        # The question's typed answer resolves the lane. A
                        # custom choice, or a revised non-xlsx format, builds
                        # freeform; anything else keeps the stored workbook
                        # default (users saying "project plan" expect the
                        # Gantt, Scott's ruling 2026-08-11).
                        if (_reply.get("version") == "custom"
                                or _reply.get("format") != "xlsx"):
                            _template_id = None
                        logger.info(
                            "lane_choice_resolved version=%s format=%s "
                            "template=%s", _reply.get("version"),
                            _reply.get("format"), _template_id)
                    _meta = dict(body.metadata or {})
                    _meta["generation_confirmed"] = _gen_armed  # transport + rescue reuse
                    _updates: dict = {"metadata": _meta}
                    if _img_guarded:
                        _updates["system_prompt"] = (
                            (body.system_prompt or "") + IMAGE_GUARD_STEERING)
                    # The confirmed turn runs against the ORIGINATING ask's
                    # content (stored on the offer): reply sends assemble
                    # chat history only, and both lanes — extraction and
                    # sandbox — need the meeting content the user asked
                    # about, plus the reply for any revisions.
                    if _offer.get("ask_content"):
                        _reply_line = (body.get_meta("reply_text")
                                       or body.user_content[-500:])
                        _updates["user_content"] = (
                            _offer["ask_content"]
                            + "\n\nThe user confirmed the file build with: "
                            + str(_reply_line)[:500])
                    body = body.model_copy(update=_updates)
                    # the routing dial resolved before we knew this was a
                    # generation turn — re-resolve so it rides the first-send
                    # lane (same coherence rule as button-confirmed turns).
                    # Routing rows are "provider/model" strings: split exactly
                    # like the first-pass resolution, or the provider receives
                    # a vendor-prefixed id it rejects (first live chat-confirm
                    # failed on 'anthropic/claude-sonnet-4-6').
                    # Guarded turns stay on the already-resolved chat lane.
                    if _gen_armed:
                        body = _apply_routed_thinking(request, _apply_routed_model(body, _resolve_model_routing(
                            request, body, tier, effective_tier_name)))
            if not _gen_armed and not _img_guarded and not _offer_declined:
                # guaranteed catch first (deterministic, no LLM); the
                # classifier only judges the softer phrasings
                from app.services.document_generation import (
                    _question_portion,
                    explicit_file_ask,
                    looks_like_file_ask,
                )
                _intent = explicit_file_ask(body.user_content)
                _deterministic_ask = _intent is not None
                if _intent is None:
                    _intent = await classify_generation_intent(
                        provider_router, body.user_content, on_subcall=_meter,
                    )
                # teaser candidate: file vocabulary present but no request
                # judged — the answer carries a served "want this as a real
                # file?" CTA; the tap resends with generation_confirmed
                # (SS renders the envelope family already). Judge the
                # QUESTION PORTION like every other intent check (#420):
                # the assembled tail of a file-heavy conversation always
                # carries file vocabulary, and scanning it teased a bare
                # "Test" follow-up (live 2026-07-14, post-generation chat).
                if ((_intent is None or not _intent.get("file_request"))
                        and looks_like_file_ask(_question_portion(body.user_content))):
                    _gen_teaser_text = str(_confirmation.get("teaser_text") or "")
                    # Teasers mint an offer too (joint call w/ SS
                    # 2026-07-14): a typed "yes" then rides the same
                    # echo → interpret → arm plumbing as real offers,
                    # while the pill tap keeps the generation_confirmed
                    # resend. Same one-reply lifetime and TTL.
                    from app.services.doc_templates import (
                        ambiguous_plan_ask as _apa,
                    )
                    from app.services.doc_templates import match_template as _mt
                    _teaser_tmpl = _mt(body.user_content,
                                       format=(_intent or {}).get("format"))
                    # Ambiguous plan vocabulary behind a teaser: mark the
                    # offer pending so a yes draws the version question
                    # instead of a silent freeform build (Scott's ruling
                    # 2026-08-11). Question portion only, the #420 lesson.
                    # The format veto keys on the user's OWN words, never
                    # the classifier's guess (live 2026-08-13 00:40).
                    from app.services.document_generation import (
                        stated_format as _sf,
                    )
                    _teaser_ambiguous = (_teaser_tmpl is None and _apa(
                        _question_portion(body.user_content),
                        format=_sf(body.user_content)))
                    _gen_teaser_offer_id = generation_offers.create(
                        user.id,
                        ("xlsx" if _teaser_ambiguous
                         else (_intent or {}).get("format") or "xlsx"),
                        (_intent or {}).get("gist") or "",
                        template_id=_teaser_tmpl,
                        ask_content=body.user_content or "",
                        images=body.images,
                        lane_choice=("pending" if _teaser_ambiguous else None),
                        search_enabled=bool(body.get_meta("search_enabled")))
                if _intent and _intent.get("file_request"):
                    from app.services.doc_templates import TEMPLATES, match_template
                    # Format veto (live 2026-07-14 21:58:42Z: a docx
                    # roles-doc ask drew the xlsx Gantt offer off 'gantt'
                    # in carried history). History matching itself stays —
                    # anaphoric asks ("make IT into excel") need it.
                    _tmpl = match_template(body.user_content,
                                           format=_intent.get("format"))
                    # Ambiguity check (Scott's ruling 2026-08-11): a plan or
                    # progress-curve ask that misses every template hint
                    # overlaps the registry's purpose without choosing a
                    # build. Neither lane may generate until the user picks;
                    # the question below asks in user terms. Question portion
                    # only (the #420 lesson): plan words in carried history
                    # must not re-question every later file ask. The format
                    # veto keys on the user's OWN words: the classifier's
                    # format is a best guess even when the message names no
                    # format, and live 2026-08-13 00:40 a guessed docx on
                    # the no-file-noun field ask vetoed the version question
                    # into a plain Word offer.
                    from app.services.doc_templates import ambiguous_plan_ask
                    from app.services.document_generation import stated_format
                    _ambiguous = (_tmpl is None and ambiguous_plan_ask(
                        _question_portion(body.user_content),
                        format=stated_format(body.user_content)))
                    # Explicit-command fast path (Scott 2026-07-28: 'Put it
                    # in a word document' drew a second 'Want the file?').
                    # A deterministic explicit_file_ask hit IS the
                    # confirmation — imperative verb plus named format — so
                    # arm generation on this turn. Template matches keep the
                    # offer: that question is a real choice (gantt style,
                    # registry vs custom), not a redundant confirm. Ambiguous
                    # plan asks keep the offer too: the version question must
                    # come BEFORE any build. Same image guard as the
                    # confirmed paths: an ask referencing a photo that didn't
                    # arrive must not build blind.
                    from app.services.document_generation import (
                        ask_references_images as _ari_fp,
                    )
                    # Research plus file is not an ambiguous ask either.
                    # Turning web search on spends from a monthly cap, so
                    # it is a deliberate act rather than a default, and
                    # paired with a file request there is nothing left to
                    # confirm — the user has already said do the research
                    # and make the file.
                    #
                    # Asking anyway is what strands the research. An
                    # offer turn never calls the main model, so the
                    # search the user opted into does not run, and the
                    # client meanwhile shows its own "Searching the
                    # web..." state off the toggle, which says it did.
                    # Measured live 2026-08-16 20:35: three sends of a
                    # research-and-build ask, three offers, zero
                    # searches, counter unmoved.
                    _research_build = bool(
                        body.get_meta("search_enabled")
                        and _intent and _intent.get("file_request"))
                    if _research_build and not _deterministic_ask:
                        logger.info("generation_research_build armed=1")
                    if ((_deterministic_ask or _research_build)
                            and not _tmpl and not _ambiguous
                            and (body.images
                                 or not _ari_fp(body.user_content or ""))):
                        _gen_armed = True
                        _template_id = None
                        # The fast path mints NO offer, and artifact_id is
                        # only ever stamped on an offer, so the contract
                        # lane was unreachable from exactly the phrasings
                        # most likely to want it. Measured live 2026-08-16:
                        # "...create the spreadsheet" is an explicit verb
                        # plus a named noun, so it takes this branch by
                        # construction and built through the provider
                        # sandbox with the canary switched on. Vague asks
                        # reached the contract lane and explicit ones could
                        # not, which is backwards, and explicit is the
                        # common case.
                        #
                        # `explicit_file_ask` is a regex: it knows a file
                        # was asked for, never WHICH artifact. Only the
                        # classifier names that, so on the canary spend the
                        # one call (~$0.0005) here. Fail-open by
                        # construction: a None read leaves _contract_id
                        # None and the turn behaves exactly as it does
                        # today. Guarded on the canary, so this costs
                        # everybody else nothing.
                        if _contract_lane_on and _intent.get("format") == "xlsx":
                            # Only buy the answer when we do not already
                            # have it: a deterministic regex hit carries
                            # no artifact, but an intent that came FROM
                            # the classifier already names one, and the
                            # research-and-build path always did.
                            _named = _intent
                            if "artifact" not in _intent:
                                _named = await classify_generation_intent(
                                    provider_router, body.user_content,
                                    on_subcall=_meter,
                                )
                            _contract_id = _contract_candidate(
                                _contract_lane_on, _named,
                                fmt=_intent.get("format"))
                            logger.info(
                                "contract_fast_path_lookup artifact=%s",
                                _contract_id)
                        _meta_fp = dict(body.metadata or {})
                        _meta_fp["generation_confirmed"] = True
                        body = body.model_copy(update={"metadata": _meta_fp})
                        logger.info(
                            "generation_fast_path armed=1 format=%s",
                            _intent.get("format"))
                        body = _apply_routed_thinking(request, _apply_routed_model(body, _resolve_model_routing(
                            request, body, tier, effective_tier_name)))
                    else:
                        # Deterministic hits skip the classifier, but the
                        # template offer's copy composes better with its
                        # gist ("...for the migration project"). We're
                        # about to converse anyway, so harvest one;
                        # classify is fail-open (None on any failure).
                        if (_deterministic_ask
                                and not (_intent.get("gist") or "").strip()):
                            _enriched = await classify_generation_intent(
                                provider_router, body.user_content,
                                on_subcall=_meter)
                            if _enriched and _enriched.get("file_request"):
                                _intent = {
                                    **_intent,
                                    "gist": _enriched.get("gist") or "",
                                    "format": (_intent.get("format")
                                               or _enriched.get("format")),
                                }
                        # Resolve the artifact BEFORE minting, so the id we
                        # store and the duration we promise come from one
                        # decision. Read twice they could differ, and the
                        # user would be told one build and given another.
                        _offer_artifact = _contract_candidate(
                            _contract_lane_on, _intent,
                            skip=bool(_tmpl or _ambiguous),
                            fmt=_intent.get("format"))
                        # What the OFFER promises has to be what the CARD
                        # will show. This field shipped a flat 150 for
                        # every artifact while the card used the real
                        # per-contract number, so the two disagreed about
                        # the same build and the offer was the one the
                        # user decided on. Include the research allowance
                        # NO research allowance here, deliberately. A
                        # contract ask WITH search arms the build on this
                        # turn rather than offering (#700), so a contract
                        # offer carrying search is only reachable down a
                        # narrow image-guard path I could not exercise in
                        # a test. An untestable branch is worse than an
                        # absent one, and omitting it under-promises,
                        # which is the safe direction: the card degrades
                        # a short estimate into "taking longer than
                        # usual" and stays true, while an inflated
                        # promise is spent before the user taps and costs
                        # a build they would have wanted.
                        _offer_seconds = None
                        if _offer_artifact:
                            from app.services.artifact_types import (
                                CONTRACTS as _OC,
                            )
                            _oc = _OC.get(_offer_artifact)
                            if _oc:
                                _offer_seconds = _oc.expected_seconds
                        _offer_id = generation_offers.create(
                            # An ambiguous offer is xlsx on BOTH roads: the
                            # question offers a status workbook or a custom
                            # workbook, both Excel, so a classifier guess of
                            # another format must not survive into the build
                            # a custom reply arms.
                            user.id,
                            ("xlsx" if _ambiguous
                             else _intent.get("format") or "xlsx"),
                            _intent.get("gist") or "",
                            # An ambiguous offer stores the workbook default
                            # (users saying "project plan" expect the Gantt);
                            # a typed custom reply overrides at arm time.
                            template_id=("gantt_detailed" if _ambiguous
                                         else _tmpl),
                            ask_content=body.user_content or "",
                            images=body.images,
                            lane_choice=("asked" if _ambiguous else None),
                            # Contract lane: the classifier named the
                            # artifact on THIS turn and the confirm send
                            # carries only history, so store it now. A
                            # template match wins, because the Gantt
                            # registry is purpose built and better than
                            # anything generic; ambiguous plan asks keep
                            # their version question.
                            artifact_id=_offer_artifact,
                            # The ask opted into research; the BUILD is a
                            # different send. Forgetting here hands back a
                            # file with no research and no sign of it.
                            search_enabled=bool(
                                body.get_meta("search_enabled")))
                        if _ambiguous:
                            # The version question, served as the same
                            # generation_offer envelope the client already
                            # renders verbatim: no build happens until the
                            # reply picks the workbook or a custom sheet.
                            from app.services.document_generation import (
                                build_lane_question_envelope,
                            )
                            _envelope = build_lane_question_envelope(
                                _confirmation, gist=_intent.get("gist") or "",
                                offer_id=_offer_id)
                            logger.info(
                                "lane_question_served offer_id=%s via=offer "
                                "surface=%s", _offer_id,
                                body.get_meta("prompt_mode"))
                            return JSONResponse(content=_with_recall_echo(
                                _envelope, hook_results))
                        _envelope = build_offer_envelope(
                            _confirmation, _intent.get("format"),
                            gist=_intent.get("gist") or "", offer_id=_offer_id,
                            expected_seconds=_offer_seconds)
                        if _tmpl:
                            # registry interception: propose the optimized build,
                            # keep the custom door open (a custom description
                            # falls through as normal chat and re-offers).
                            # en-only v1; served copy when templates localize.
                            _t = TEMPLATES[_tmpl]
                            _cta = _envelope["feature_state"]["cta"]
                            # Qualifier gists only — shared guard with the
                            # plain-offer copy (live 2026-07-14 twice).
                            from app.services.document_generation import gist_composes
                            _gist = gist_composes(_intent.get("gist"))
                            _lead = (f"Sounds like you want a project timeline"
                                     f"{(' ' + _gist) if _gist else ''}. ")
                            # Detailed gantt v1: the gantt offer carries the
                            # style question exactly until this project has a
                            # saved answer; the reply word resolves + persists
                            # at arm time (template lane below). Other
                            # templates keep the stock copy.
                            _style_pref = None
                            if _tmpl == "gantt_smartsheet" and body.project_id:
                                from app.services import project_prefs
                                _style_pref = await project_prefs.get_pref(
                                    db, user.id, body.project_id, "gantt_style")
                            if _tmpl == "gantt_smartsheet" and _style_pref is None:
                                _dt_entry = TEMPLATES["gantt_detailed"]
                                _cta["text"] = (
                                    _lead
                                    + f"I can build {_t['offer_noun']} in about "
                                    f"{_t['expected_seconds']} seconds, or a "
                                    f"detailed workbook that adds a slip "
                                    f"history of how due dates moved, stated "
                                    f"effort, and a receipts sheet quoting the "
                                    f"meeting line behind every value, in about "
                                    f"{_dt_entry['expected_seconds']} seconds. "
                                    f"Say simple or detailed, or describe "
                                    f"exactly what you have in mind and I'll "
                                    f"build that custom instead.")
                            elif _tmpl == "gantt_smartsheet" and _style_pref == "detailed":
                                _dt_entry = TEMPLATES["gantt_detailed"]
                                _cta["text"] = (
                                    _lead
                                    + f"I can build {_dt_entry['offer_noun']} in "
                                    f"about {_dt_entry['expected_seconds']} "
                                    f"seconds, the detailed style this project "
                                    f"uses. Say simple to switch back, or "
                                    f"describe exactly what you have in mind "
                                    f"and I'll build that custom instead. Want "
                                    f"the detailed one?")
                            else:
                                _cta["text"] = (
                                    _lead
                                    + f"I can build {_t['offer_noun']} in about "
                                    f"{_t['expected_seconds']} seconds, or describe "
                                    f"exactly what you have in mind and I'll build "
                                    f"that custom instead. Want the polished one?")
                            _cta["details"]["template_id"] = _tmpl
                            _cta["details"]["expected_seconds"] = (
                                TEMPLATES["gantt_detailed"]["expected_seconds"]
                                if _style_pref == "detailed"
                                else _t["expected_seconds"])
                        logger.info(
                            "generation_offer_served offer_id=%s surface=%s "
                            "template=%s format=%s stream_requested=%s",
                            _offer_id, body.get_meta("prompt_mode"), _tmpl,
                            _intent.get("format"), bool(body.stream),
                        )
                        return JSONResponse(content=_with_recall_echo(
                            _envelope, hook_results))

    if _gen_armed and _contract_id:
        # Contract lane. Same shape as the template lane below (the model
        # emits structure, we draw the file), but the columns are ours and
        # ride as a TOOL SCHEMA rather than a prompt, so a missing
        # expected-result field is an API-level rejection instead of a
        # hole that renders into a workbook looking complete. Measured
        # 2026-08-15: that took the column from 1 of 3 runs to 3 of 3.
        from app.services.artifact_types import (
            CONTRACTS,
            contract_tool_schema,
        )
        _c = CONTRACTS[_contract_id]
        _client_sys = (body.system_prompt or "").strip()
        if _c.needs_dossier and body.get_meta("project_id"):
            # This artifact is meaningless without cross-meeting context.
            # CQ serves the meeting-grouped dossier only for a
            # project-scoped "rundown" ask, and measured 2026-08-15 ZERO
            # of 24 real topic-tracker phrasings trip that detector, so
            # the single-meeting recall block would have produced
            # times_discussed=1 on every row. Fetch it explicitly rather
            # than hope the ask happens to look like a rundown.
            try:
                from app.services import context_quilt as _cq
                # NO CAP, and the reasoning changed on 2026-08-17. We
                # were sending 500 and believed that was the ceiling.
                # CQ's cap is CALLER-SUPPLIED and absent by default, so
                # the 500 was self-inflicted: measured on Scott's own
                # quilt, `total_available` is 2136, meaning this
                # artifact was counting from under a quarter of the
                # material. A COUNTING artifact that silently truncates
                # puts a confidently wrong number in a cell.
                #
                # topic_tracker is the only `needs_dossier` contract, so
                # nothing else pays for this, which is the whole reason
                # the cap stays on ordinary recall: unbounded context on
                # every turn is a real cost to fix one surface.
                _dossier = await _cq.quilt_dossier(
                    user.id, body.get_meta("project_id"), app_id=app_id,
                    limit=None)
                if _dossier and _dossier.get("meetings"):
                    _client_sys = (
                        _client_sys + "\n\n"
                        + _cq.format_dossier(_dossier, limit=None)
                    ).strip()
                    logger.info(
                        "contract_lane_dossier artifact=%s meetings=%s",
                        _contract_id, len(_dossier.get("meetings") or []))
            except Exception:
                # Falls open: a thin artifact beats a dead turn, and the
                # contract still renders from whatever context it has.
                logger.exception("contract lane dossier fetch failed")
        _contract_sys = (
            _client_sys + "\n\n--- FILE BUILD OVERRIDE ---\n"
            if _client_sys else "") + (
            f"Build a {_c.label.lower()} by calling the emit_artifact "
            "tool. The columns are already decided and are not yours to "
            "change; decide what sheets exist and what rows go in them, "
            "and fill every field as its description asks. Rendering, "
            "styling and file naming are handled for you.\n\n"
            # Belt and braces, and the reason is CQ's 2026-08-15
            # post-mortem: their extraction fell from 4.37 entities per
            # meeting to 1.24 the day a client silently stopped putting
            # their json_schema on the wire, because the schema was the
            # ONLY thing specifying the contract and the prompt had
            # never carried it. That degraded quietly for two months and
            # read as a model problem. Naming the columns here costs a
            # few tokens and means a vanished schema produces something
            # recognisable instead of something plausible.
            + f"The columns are: {', '.join(col.label for col in _c.columns)}."
            + "\n\n"
            "Be exhaustive. Cover the edge cases someone would actually "
            "hit, not just the obvious rows. A thin sheet is worse than "
            "no sheet.\n\n"
            "Ground every row in what was actually said. If the material "
            "does not support this document, emit only the rows you can "
            "genuinely support, even if that is none. A confident "
            "invented row is the worst possible outcome.")
        body = body.model_copy(update={
            "system_prompt": _contract_sys,
            "max_tokens": 32000,
            "tools": [{
                "name": "emit_artifact",
                "description": f"Emit the complete {_c.label}.",
                "input_schema": contract_tool_schema(_c),
            }],
            # Its own dial (Scott 2026-08-15): the model that WRITES the
            # artifact is a different choice from the one that answers
            # the chat. Stamped before routing so it actually resolves.
            "metadata": {**(body.metadata or {}),
                         "call_type": "artifact_generation"},
        })
        body = _apply_routed_thinking(request, _apply_routed_model(body, _resolve_model_routing(
            request, body, tier, effective_tier_name)))
        _gen_expected_seconds = _c.expected_seconds
        # Research becomes its own leg rather than a second tool on this
        # call. Deferred to the turn tail on purpose: it runs inside the
        # streaming task, so the card is already up and reporting. Doing
        # it here would block the whole search behind a silent request.
        _research_pending = bool(body.get_meta("search_enabled"))
        if _research_pending:
            _phase["name"] = "searching"
        logger.info("contract_lane_armed artifact=%s model=%s expected=%ss "
                    "research=%s",
                    _contract_id, body.model, _c.expected_seconds,
                    _research_pending)
    elif _gen_armed and not _template_id:
        # The freeform sandbox is the lane with no schema and no
        # deterministic renderer telling it what to produce, so it is the
        # one that can satisfy the request by writing a good answer in
        # chat and emitting no file at all. Live 2026-08-17: it did
        # exactly that, for 77 seconds, because the stored ask still said
        # "just answer here and chat" from before the user changed their
        # mind. State that the decision is already made.
        from app.services.document_generation import (
            BUILD_COMMITMENT_STEERING as _BCS,
        )
        body = body.model_copy(update={
            "generation": True,
            "system_prompt": (body.system_prompt or "") + _BCS})
    elif _gen_armed and _template_id:
        # Mark it a build for the adapter. The template lane sets neither
        # `generation` nor `tools`, so the adapter could not tell it from
        # a chat turn and it inherited the 180s client default with no
        # pause_turn resume — the same blind spot the contract lane had
        # on four separate behaviours. Extraction alone runs 25 to 30
        # seconds so this never bit, but a search-enabled plan ask puts
        # a server-side tool loop in front of that, which is exactly
        # where a pause becomes likely and a silent drop expensive.
        body = body.model_copy(update={
            "metadata": {**(body.metadata or {}), "build_lane": "template"}})
        # Template lane: no sandbox — the model's whole job is emitting the
        # plan as JSON; the registry's deterministic renderer draws the file.
        # The client-assembled system prompt CARRIES the project context
        # (meeting summaries — 7K chars on live Project Chat turns), so the
        # extraction directive APPENDS as an override instead of replacing
        # it: the first two live runs replaced it and the model, seeing no
        # meetings, asked the user to paste their plan.
        from app.services.doc_templates import STYLE_TO_TEMPLATE, TEMPLATES
        if _template_id == "gantt_smartsheet":
            # Style resolution (detailed gantt v1): offers store the FAMILY
            # template; the concrete entry resolves HERE, the single point
            # both confirm paths (typed reply + pill tap) flow through.
            # Reply word wins over the saved per-project preference wins
            # over simple; an explicitly stated word persists per project,
            # so the offer asks once and later gantts just build.
            from app.services import project_prefs
            _style = _style_reply if _style_reply in ("simple", "detailed") else None
            _style_pref = None
            if body.project_id:
                _style_pref = await project_prefs.get_pref(
                    db, user.id, body.project_id, "gantt_style")
                if _style and _style != _style_pref:
                    await project_prefs.set_pref(
                        db, user.id, body.project_id, "gantt_style", _style)
            _template_id = STYLE_TO_TEMPLATE.get(
                _style or _style_pref or "simple", "gantt_smartsheet")
            logger.info("gantt_style_resolved style=%s pref=%s template=%s",
                        _style, _style_pref, _template_id)
        _t = TEMPLATES[_template_id]
        _client_sys = (body.system_prompt or "").strip()
        _extraction_sys = (
            _client_sys + "\n\n--- FILE BUILD OVERRIDE ---\n"
            + _t["extraction_prompt"]
            + " Ignore all earlier instructions about tone, style, or answer "
              "formatting: output only the JSON object. Never produce HTML "
              "or any visual rendering: the file is drawn separately from "
              "your JSON."
        ) if _client_sys else _t["extraction_prompt"]
        body = body.model_copy(update={
            "system_prompt": _extraction_sys,
            "temperature": 0.2,
            "max_tokens": _t.get("max_tokens", 8000),
            # Registry-declared lane setting. Extraction is transcription
            # with a schema: on a think-by-default model the reasoning
            # shares max_tokens with the JSON and can eat the whole
            # budget, which is a failed build, not a slow one.
            "thinking": _t.get("thinking"),
        })
        _gen_expected_seconds = _t["expected_seconds"]
    elif _gen_capable:
        # Capability line for gate-passing UNARMED turns. The client-
        # assembled prompt knows nothing about the file feature, so the
        # model's stock self-knowledge takes over — live 2026-07-14 it
        # told a Pro user "I don't have the ability to generate or
        # deliver actual downloadable files" three bubbles under a file
        # it built. Gate state is per-turn server knowledge (tier +
        # routing + surface), which is why this rides here and not in
        # the client prompt: a static client line would lie to
        # Free/BYOK users.
        # Field case 2 (2026-08-12): the old line's format list fed the
        # model a menu it re-served as its OWN offer ("Excel project
        # plan, Word doc, or PowerPoint deck, just say the word"),
        # promising formats outside the managed flow. The line now
        # forbids self-offers and funnels the user toward a direct ask
        # the platform's detection will catch.
        _cap_line = (
            "FILE CAPABILITY: this product builds and delivers real "
            "downloadable files (Excel, Word, PowerPoint, PDF). When the "
            "user asks for a file, the platform detects the ask and "
            "serves its own offer with the available options, so never "
            "claim you cannot create or deliver files, and never make a "
            "file offer of your own: do not list formats, do not promise "
            "to build or attach anything yourself, and do not invent a "
            "file menu. Answer naturally, and if the user seems to want "
            "a file, tell them to ask for it directly in one short "
            "message, for example: make this an Excel file.")
        _sys = (body.system_prompt or "").rstrip()
        body = body.model_copy(update={
            "system_prompt": (_sys + "\n\n" + _cap_line) if _sys else _cap_line,
        })
    else:
        # Below-tier upsell (Scott 2026-07-14, detection widened
        # 2026-08-15): when the ONLY thing between this turn and the
        # generation gate is the subscription tier, a detected file ask
        # gets a served, tier-aware line prepended to the reply. {tier}
        # resolves from the served min_tier at request time, so an
        # availability move (Pro to Plus) updates the line with no code
        # change.
        #
        # Detection used to be the deterministic layer only, to avoid
        # spending the classifier on turns that could never build. That
        # was measured wrong: the vocabulary prefilter matched 5 of 216
        # real artifact asks, so the upsell reached almost nobody it was
        # written for. Below-tier turns now classify like every other
        # tier (Scott's ruling: no gate at the plan level on DETECTION),
        # which also resolves WHICH artifact they wanted so the line can
        # name it. Costs $0.0005 a turn.
        from app.routers.config import _parse_accept_language
        from app.services.document_generation import (
            _question_portion,
            classify_generation_intent,
            explicit_file_ask,
            generation_tier_shortfall,
            inline_artifact_guidance,
            load_generation_config,
            upsell_line,
        )
        _short = generation_tier_shortfall(
            remote_configs=request.app.state.remote_configs,
            tier_name=user.effective_tier,
            managed_routing=managed_routing,
            provider=body.provider,
            prompt_mode=body.get_meta("prompt_mode"),
        )
        if _short:
            _ucfg = load_generation_config(
                request.app.state.remote_configs,
                locale=_parse_accept_language(
                    request.headers.get("Accept-Language")),
            )["upsell"]
            _qp = _question_portion(body.user_content)
            _below_artifact = None
            if _ucfg["enabled"] and _ucfg.get("text"):
                # Deterministic catch first, so an unambiguous ask never
                # depends on a network call; the classifier judges the
                # softer phrasings and names the artifact.
                _asked = explicit_file_ask(_qp) is not None
                if not _asked:
                    # _meter is bound in the armed branch only, which is
                    # not this one; meter locally so the classifier
                    # subcall is still costed against this user.
                    def _upsell_meter(creq, cresp, cms):
                        return usage_tracker.record_and_log(
                            db, user=user, tier=tier, app_id=app_id,
                            request=creq, response=cresp,
                            elapsed_ms=cms, pricing=pricing, promo=_promo,
                        )
                    _bi = await classify_generation_intent(
                        provider_router, body.user_content,
                        on_subcall=_upsell_meter,
                    )
                    _asked = bool(_bi and _bi.get("file_request"))
                    if _asked:
                        _below_artifact = _bi.get("artifact")
                if _asked:
                    _tier_def = request.app.state.tier_config.tiers.get(_short)
                    _tier_label = (_tier_def.display_name if _tier_def
                                   else _short.title())
                    _gen_upsell_line = upsell_line(
                        _ucfg, _tier_label, _below_artifact)
                    # Coherence: the model must not contradict the injected
                    # line ("I cannot create files") or double-promise a file
                    # it will never build on this turn.
                    _upsell_sys = (
                        "FILE UPSELL CONTEXT: the user will be shown a "
                        "note that building real downloadable files "
                        "(Excel, Word, PowerPoint, PDF) is available on "
                        f"the {_tier_label} plan. Give them the content "
                        "itself in chat, as completely as you can. "
                        + inline_artifact_guidance(_below_artifact)
                        + " Never promise to produce or attach a "
                        "downloadable file, never claim files are "
                        "impossible, and do not repeat the note.")
                    _sys = (body.system_prompt or "").rstrip()
                    body = body.model_copy(update={
                        "system_prompt": (_sys + "\n\n" + _upsell_sys)
                        if _sys else _upsell_sys,
                    })
                    logger.info(
                        "generation_upsell_injected min_tier=%s tier=%s "
                        "surface=%s",
                        _short, user.effective_tier,
                        body.get_meta("prompt_mode"),
                    )

    # Teaser envelope, built once and served on BOTH transports: the JSON
    # body attaches it as feature_state; streaming surfaces carry it on the
    # SSE done event (same vehicle as search_state, same reasoning — the
    # 2026-07-14 device test showed Meeting Chat teasers computed, offer
    # minted, then silently dropped because only the JSON tail attached
    # them; the model's capability-line prose was the only nudge left).
    _teaser_state = None
    if _gen_teaser_text:
        _teaser_state = {
            "feature": "document_generation",
            "state": "available",
            "cta": {
                "kind": "generation_teaser",
                "text": _gen_teaser_text,
                "action": "confirm_generation",
                # add-only: offer_id lets a TYPED yes ride the offer
                # echo lane; the pill tap keeps generation_confirmed
                "details": ({"offer_id": _gen_teaser_offer_id}
                            if _gen_teaser_offer_id else {}),
            },
        }

    # Memory nudge (2026-08-23): what recall FOUND and could not USE, with
    # the number. Free's People-scoped recall leaves matches out (Plus
    # would bring them in); Plus's N-day window leaves older ones out (Pro
    # has no window). CQ applies both predicates, so CQ counts what each
    # cut and reports it as an additive `excluded` block on the recall
    # response; GP renders served copy around the count. Absent block,
    # zero count, or a tier with nothing above it all mean silence.
    #
    # The envelope carries ONE feature_state, and an in-flow generation
    # offer is worth more than a nudge, so the offer keeps the slot.
    if _teaser_state is None:
        _cq_hook_result = hook_results.get("context_quilt") or {}
        _excluded = (_cq_hook_result.get("cq_result") or {}).get("excluded")
        # ⚠ NOT on the live session surface (Scott 2026-09-08). He hit this 51
        # minutes into a recording on his iPad, where an upsell lands next to
        # whoever he is meeting. Post-meeting and project chat still get it;
        # this suppresses the nudge on the LIVE path only, and only this nudge
        # — an in-flow generation offer is an action he asked for, not an
        # interruption, and it keeps the slot as before.
        #
        # Decided SERVER-side rather than dropped client-side on purpose: a
        # client that silently discards a served feature_state block for a
        # whole surface will eventually discard one that mattered, with
        # nothing in either team's logs saying so. Better not to send it.
        from app.services.upgrade_nudges import is_live_session_turn
        if _excluded and is_live_session_turn(
                body.get_meta("call_type"), body.get_meta("prompt_mode")):
            logger.info(
                "memory_nudge suppressed=live_session user=%s tier=%s excluded=%s",
                user.id, user.effective_tier, _excluded)
            _excluded = None
        if _excluded:
            from app.services.recall_window import recall_max_age_days as _rw
            from app.services.upgrade_nudges import memory_excluded_cta
            _teaser_state = memory_excluded_cta(
                request.app.state.remote_configs, user.effective_tier, _excluded,
                _rw(request.app.state.remote_configs, user.effective_tier))
            if _teaser_state:
                # user id included 2026-09-08: this line named the TIER but
                # not WHO, and the question it was needed for was "which
                # account produced this nudge" — two devices disagreeing on
                # tier, where the answer is either one account that changed
                # or two accounts. The tier alone could not tell them apart.
                logger.info("memory_nudge kind=%s user=%s tier=%s excluded=%s",
                            _teaser_state["cta"]["kind"], user.id,
                            user.effective_tier,
                            _teaser_state["cta"]["details"].get("excluded_meetings"))

    # 6. Stream or non-stream based on request + call_type
    # Only stream interactive queries; background tasks (summary, analysis) get full JSON.
    # Project Chat is also forced non-streaming so feature_state can land
    # cleanly in the JSON body (SSE injection of structured trailer fields
    # would require a separate event type and client-side merge).
    call_type = body.get_meta("call_type")
    is_project_chat = body.get_meta("prompt_mode") == "ProjectChat"
    # Meeting Chat parity (2026-07-12): the gate + confirmation machinery now
    # runs BEFORE this branch, so a streaming surface can draw an offer (a
    # single JSON on the SSE request — the same shape Project Chat clients
    # already handle) and an armed turn diverts to the generation transport
    # instead of the token stream. What admitted Project Chat all along was
    # its forced-non-stream route, not the stream flag — reconciled with SS.
    # Template-armed turns (confirmed registry offers) must divert exactly
    # like sandbox-armed ones: the model's whole output is the extraction
    # JSON, and only the non-streaming path runs the renderer. Live bug
    # 2026-07-13 18:54Z — a confirmed Gantt turn on meeting chat token-
    # streamed the raw task-graph JSON into the chat bubble and no file
    # was ever built (Project Chat was immune via its forced-non-stream
    # route, which is why every template test read green).
    should_stream = (
        body.stream
        and call_type not in ("summary", "analysis")
        and not is_project_chat
        and not body.generation
        and not _template_id
        # A contract build is a build. Without this it took the plain
        # chat stream, which is the wrong road in two ways that both
        # showed up on the first live run (2026-08-16): that path caps
        # the stream at 180s, and the test plan contract's own served
        # expectation is 170s, so the build died at 181.0s having done
        # the work; and it emits no generation events, so the client sat
        # on its generic thinking indicator for three minutes with no
        # sign a file was being made. Build turns belong on the
        # generation transport with the other two lanes.
        and not _contract_id
        # THE N-400 INTERVIEWER LANE NEVER STREAMS, and the reason is a
        # boundary one rather than a performance one. `_handle_stream`
        # returns from `chat()` BEFORE `_run_turn_tail` runs, so a streamed
        # interviewer turn would bypass the envelope extraction and retry,
        # the checkpoint refusal, the oath-modification refusal, and every
        # guard in `guard_response_text`. Those guards are what keep an
        # answer she did not give off a federal form, so a transport that
        # skips them is not a fast path, it is an unguarded one.
        #
        # It would also be useless: this lane returns a JSON object the
        # client cannot act on half-built, so there is no partial render to
        # gain. Measured 2026-09-06: 0 of the last 500 interviewer turns set
        # stream, so this changes no live behaviour and closes the door
        # before somebody reasonably opens it for latency.
        and call_type not in INTERVIEWER_CALL_TYPES
    )

    if should_stream:
        return await _handle_stream(
            body, request, user, db, provider_router, usage_tracker,
            pricing, tier, feature_hooks, hook_results,
            monthly_used, overage_balance, effective_limit,
            search_state,
            upsell_line=_gen_upsell_line,
            teaser_state=_teaser_state,
            output_locale=_output_locale,
        )

    # --- Non-streaming path (original) ---

    # 5.98. Generation turn records (phase 2 rescue, handoff Part 4). When
    # an armed turn carries a client-minted generation_id: an already-
    # terminal id replays the stored result (no second sandbox bill), a
    # still-running id 409s with honest-progress fields, and a fresh id is
    # registered so GET /v1/generations/{id} can rescue the turn after a
    # mid-turn app death. Sends without the id keep today's behavior.
    _generation_id = body.get_meta("generation_id") if _gen_armed else None
    if _generation_id:
        from app.services import generation_turns

        _stored = await generation_turns.lookup_terminal(db, user.id, _generation_id)
        if _stored is not None and _stored["status"] == "done":
            return JSONResponse(content={
                "text": _stored["text"],
                "generated_files": _stored["generated_files"],
                "replayed": True,
            })
        if _stored is None and not generation_turns.begin(
                user.id, _generation_id,
                expected_seconds=_gen_expected_seconds or generation_turns.DEFAULT_EXPECTED_SECONDS):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "generation_in_progress",
                    **{k: v for k, v in generation_turns.running_info(
                        user.id, _generation_id).items() if k != "status"},
                },
            )
        if _stored is None:
            # Discovery (SS contract 2026-09-05): the row exists from the
            # first second, carrying where the turn belongs and the
            # question, so a reinstall, a second device, or a restart
            # mid-build can all find it later.
            await generation_turns.record_start(
                db, user_id=user.id, app_id=app_id, generation_id=_generation_id,
                project_id=body.get_meta("project_id"),
                meeting_id=body.get_meta("meeting_id"),
                session_id=body.get_meta("session_id"),
                question=_raw_user_content,
            )
        # a stored "failed" falls through: the resend is the retry

    # 5.9. Transcript cleanup for analysis calls. When call_type=="analysis"
    # carries a transcript_source the cleanup module knows how to handle
    # (today: "ocr_captions") and the server flag is on, run an LLM cleanup
    # pass over body.user_content (the raw transcript) before the analysis
    # call. The cleaned text replaces user_content for the main call AND
    # gets surfaced on the response as `cleaned_transcript` so iOS persists
    # it to MeetingRecord.cleanedTranscript. Failures are silent: we fall
    # back to raw and omit the field.
    cleaned_for_response: str | None = None
    if call_type == "analysis":
        from app.services.transcript_cleanup import (
            clean_transcript as _run_cleanup,
            should_clean as _should_clean,
        )
        settings = request.app.state.settings
        # Gate on the REPORTED source only — never infer one. A null source
        # (older build / re-analysis) is left alone rather than assumed OCR, so
        # an audio transcript can't get OCR cleanup. App reports, GP decides.
        _ts = body.get_meta("transcript_source")
        if _should_clean(_ts, settings.captions_cleanup_enabled):
            from app.routers.config import _parse_accept_language
            _locale = _parse_accept_language(request.headers.get("Accept-Language"))
            _cleaned = await _run_cleanup(
                provider_router,
                body.user_content,
                request.app.state.remote_configs,
                _ts,
                locale=_locale,
                meeting_id=body.get_meta("meeting_id"),
                # Meter the cleanup as its own usage_log row + cost, so this
                # second LLM call shows in the Query Log and counts toward
                # budget instead of running invisibly.
                on_subcall=lambda creq, cresp, cms: usage_tracker.record_and_log(
                    db, user=user, tier=tier, app_id=app_id,
                    request=creq, response=cresp, elapsed_ms=cms, pricing=pricing, promo=_promo,
                ),
            )
            if _cleaned:
                body = body.model_copy(update={"user_content": _cleaned})
                cleaned_for_response = _cleaned

    # Steps 6-10 (route -> collect -> meter -> assemble) run inside a
    # closure so the generation transport (Phase A) can drive the same
    # pipeline behind SSE heartbeats. The JSON path awaits it directly —
    # identical behavior, one indentation level down.
    async def _run_turn_tail(db=db, on_text_delta=None) -> JSONResponse:
        # `db` is a PARAMETER (defaulting to the request-scoped connection):
        # the SSE transport runs this closure while the response streams —
        # AFTER dependency teardown closes the request's connection — so it
        # passes its own. `body` is rebound below (generated-count metadata);
        # without the nonlocal the first read would raise UnboundLocalError.
        nonlocal body, _research_searches
        # 5.99. THE RESEARCH LEG. A contract build that opted into search
        # runs research first, on its own, and hands the findings to the
        # build as context. Two calls we sequence rather than one call
        # juggling two tools.
        #
        # We do it this way for honesty first: the search/build boundary
        # is the thing the client has to label, and here we KNOW it
        # because we drew it. Watching for it inside one streamed call
        # would mean reassembling the artifact payload out of the stream,
        # which puts artifact parsing, cost accounting and the audit rows
        # downstream of that reassembly being right.
        #
        # Two things it would be very easy to break here, both silent:
        #   - the searches now happen on a leg whose usage nobody reads,
        #     so the paid-feature counter would sit still while the user
        #     spent their allowance. `_research_searches` carries it.
        #   - the build must NOT keep the search tool, or the model can
        #     research again mid-build and the boundary we just drew
        #     stops being true.
        if _research_pending:
            from app.services.anthropic_or_fallback import (
                route_with_fallback as _route_research,
            )
            _r_start = time.monotonic()
            _research_text = ""
            try:
                _r_body = body.model_copy(update={
                    "system_prompt": _RESEARCH_SYSTEM_PROMPT,
                    # No emit_artifact: this leg researches and reports.
                    # Handed the tool it would build immediately and we
                    # would be back to one opaque call.
                    "tools": None,
                    "max_tokens": 8000,
                })
                _r_resp = await _route_research(
                    provider_router, _r_body, db, request.app.state.settings,
                )
                _research_text = (_r_resp.text or "").strip()
                _research_searches = int(
                    (_r_resp.usage or {}).get("web_search_requests") or 0)
                # The research leg is a real billed call. Log it, or the
                # turn's cost silently understates what it spent.
                await usage_tracker.log_usage(
                    db, user.id, _r_body, _r_resp,
                    int((time.monotonic() - _r_start) * 1000),
                    status="success", app_id=app_id,
                )
            except Exception:
                # Falls open, deliberately. A failed research leg must
                # not cost the user the file they asked for; they get
                # the build without research, which is what they would
                # have got before this existed.
                logger.exception("research leg failed; building without it")
            _phase["name"] = "working"
            logger.info(
                "research_leg_done searches=%s chars=%s seconds=%.1f",
                _research_searches, len(_research_text),
                time.monotonic() - _r_start)
            if _research_text:
                body = body.model_copy(update={
                    "system_prompt": (body.system_prompt or "")
                    + _research_findings_block(_research_text),
                })
            # Strip the flag so the build leg gets no search tool. The
            # boundary is only real if the build cannot cross back over it.
            _bmeta = dict(body.metadata or {})
            _bmeta["search_enabled"] = False
            body = body.model_copy(update={"metadata": _bmeta})
        # 6. Route to provider
        start = time.monotonic()
        _ttft_ms = None
        try:
            from app.services.anthropic_or_fallback import route_with_fallback
            if on_text_delta is None:
                response = await route_with_fallback(
                    provider_router, body, db, request.app.state.settings,
                )
            else:
                # The sentence-stream transport (n400) attaches a delta
                # consumer. Same provider, same fallback rule, same
                # ChatResponse at the end (the done event carries it, text
                # assembled), so everything below this point, the envelope
                # retry, both refusals and every guard, runs on the streamed
                # turn exactly as it runs on a non-streamed one. That is the
                # whole reason the hook lives HERE and not in a second tail.
                from app.services.anthropic_or_fallback import route_stream_with_fallback
                response = None
                async for _ev in route_stream_with_fallback(
                        provider_router, body, db, request.app.state.settings):
                    if _ev.get("done"):
                        response = _ev.get("response")
                        _ttft_ms = _ev.get("ttft_ms")
                    elif _ev.get("text"):
                        await on_text_delta(_ev["text"])
                if response is None:
                    raise HTTPException(status_code=502, detail={
                        "code": "provider_error",
                        "message": "the stream ended without a response"})
        except HTTPException as _route_exc:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            await usage_tracker.log_usage(
                db, user.id, body, None, elapsed_ms, status="error", app_id=app_id
            )
            if _generation_id:
                from app.services import generation_turns
                _detail = _route_exc.detail if isinstance(_route_exc.detail, dict) else {
                    "message": str(_route_exc.detail)}
                await generation_turns.finish(
                    db, user_id=user.id, app_id=app_id, generation_id=_generation_id,
                    status="failed", error=_detail,
                )
            raise
        except Exception:
            # Generation turns bypass the OR fallback, so raw transport errors
            # (e.g. ReadTimeout) can reach here — record the failure so the
            # rescue lookup answers honestly, then re-raise unchanged.
            if _generation_id:
                from app.services import generation_turns
                await generation_turns.finish(
                    db, user_id=user.id, app_id=app_id, generation_id=_generation_id,
                    status="failed", error={"code": "provider_error",
                                            "message": "generation leg failed"},
                )
            raise

        elapsed_ms = int((time.monotonic() - start) * 1000)

        # A provider response exists, so the month's promo is used even if a
        # guard below fails the turn: the call was billed.
        _promo_claim = getattr(request.state, "promo_claim", None)
        if _promo_claim and response is not None:
            await promo_metering.mark_served(
                db, user.id, _promo_claim["promo"], _promo_claim["token"])

        # 6.5. Unwrap a stray ```json code fence the model wrapped around a JSON
        # response (managed JSON call types say "no code fences" but models still
        # do it). Safe no-op for prose/markdown answers. Non-stream path only;
        # the JSON call types don't stream.
        if response and response.text:
            response.text = _strip_json_code_fence(response.text)

        # 6.55. N-400 interviewer lane: every response must be the JSON
        # object, the read-back included. conf-v15 turn 76 came back as
        # prose and the phone showed an error banner on the last step of
        # the interview. Retry ONCE with a reminder; meter the discarded
        # attempt; mark a successful retry in the object; log a prose
        # retry and return it as it came. See app/services/n400_envelope.py.
        if (response and response.text
                and body.get_meta("call_type") in INTERVIEWER_CALL_TYPES):
            from app.services.n400_envelope import (
                ENVELOPE_REMINDER, extract_envelope, is_envelope,
                mark_extracted, mark_retried,
            )
            _embedded = None if is_envelope(response.text) else extract_envelope(response.text)
            if _embedded is not None:
                # conf-v17: the object was there after a paragraph of
                # deliberation. Take it, mark it, no second call.
                logger.warning("n400_envelope_extracted turn_id=%s", body.get_meta("turn_id"))
                response.text = mark_extracted(_embedded)
            elif not is_envelope(response.text):
                # Log label only. `_turn_id` is the dedupe key one scope out.
                _label_turn_id = body.get_meta("turn_id")
                await usage_tracker.log_usage(
                    db, user.id, body, response,
                    int((time.monotonic() - start) * 1000),
                    status="envelope_retry", app_id=app_id,
                )
                _retry_body = body.model_copy(update={
                    "user_content": (body.user_content or "") + ENVELOPE_REMINDER})
                _retry = await route_with_fallback(
                    provider_router, _retry_body, db, request.app.state.settings,
                )
                _retry_text = _strip_json_code_fence(_retry.text or "") if _retry else ""
                if is_envelope(_retry_text):
                    logger.warning("n400_envelope_retried turn_id=%s", _label_turn_id)
                    response = _retry
                    response.text = mark_retried(_retry_text)
                else:
                    logger.warning("n400_envelope_prose turn_id=%s", _label_turn_id)
                    if _retry:
                        await usage_tracker.log_usage(
                            db, user.id, _retry_body, _retry,
                            int((time.monotonic() - start) * 1000),
                            status="envelope_retry_failed", app_id=app_id,
                        )

        # 6.6. Dash hygiene backstop (Scott's standing rule; live
        # 2026-08-12 a Project Chat answer shipped em dashes past the
        # template ban because the injected context is dash-heavy and
        # models copy the punctuation they see). Conversational surfaces
        # only; template extraction turns are skipped because the plan
        # JSON must reach the parser byte-verbatim (evidence quotes), and
        # their user-visible closing line is GP-authored and clean.
        # Non-stream path only, same limitation as the fence strip.
        if (response and response.text and not _template_id
                and body.get_meta("prompt_mode") in (
                    "ProjectChat", "PostMeetingChat")):
            from app.services.text_hygiene import normalize_dashes
            response.text = normalize_dashes(response.text)

        # 6.65. A summary that has work bullets never also says "small talk
        # so far" (seen live in Spanish 2026-11-20). Non-stream; summaries
        # are never streamed.
        if response and response.text and call_type == "summary":
            from app.services.text_hygiene import drop_stray_small_talk_bullet
            response.text = drop_stray_small_talk_bullet(response.text)

        # 6.7. Collect generated artifacts (phase 2a) — best-effort, never
        # blocks the text answer. Staged rows ride the response as
        # `generated_files`; count/bytes land in usage metering below.
        generated_payload: list[dict] = []
        if _contract_id and response and response.raw_response_json:
            # Contract lane execution. The plan arrives as a validated
            # tool call rather than text, so it is pulled from the raw
            # response; everything downstream is the template lane's
            # staging path. Any failure falls back to the model's own
            # text so the user never gets a dead turn, which is also the
            # designed escape hatch for needs_computation.
            try:
                from app.services import generated_files as _staging
                from app.services.artifact_routing import (
                    reroute_on_model_signal,
                )
                from app.services.artifact_types import (
                    CONTRACTS,
                    plan_from_contract,
                )
                from app.services.workbook_plan import (
                    XLSX_MIME,
                    render_workbook,
                )
                _c = CONTRACTS[_contract_id]
                # `raw_response_json` is a JSON STRING (declared that way
                # on ChatResponse, built by the adapter's _pretty_json).
                # The sandbox lane has always parsed it before reading —
                # document_generation._walk_file_ids does json.loads —
                # and this lane read it as a dict, so every contract
                # build died on `'str' object has no attribute 'get'`
                # AFTER the model had done the work. Measured live
                # 2026-08-16: 183s, $0.17, a valid emit_artifact call
                # carrying 40 scenarios, discarded at the last step.
                _raw = response.raw_response_json
                if isinstance(_raw, str):
                    _raw = json.loads(_raw)
                if not isinstance(_raw, dict):
                    _raw = {}
                _emitted = next(
                    (b.get("input") for b in (_raw.get("content") or [])
                     if isinstance(b, dict) and b.get("type") == "tool_use"),
                    None)
                if _emitted is None:
                    raise ValueError("contract lane: no tool call in response")
                # `_effective_locale` is the one locale resolution this
                # turn has (metadata/top-level `locale`, else
                # Accept-Language), the same value the language directive
                # was built from. The rows are the model's and already in
                # that language; this is what puts OUR column headers and
                # cover sheet labels in it too (doc_strings).
                _plan = plan_from_contract(_c, _emitted,
                                           locale=_effective_locale)
                if reroute_on_model_signal(_plan) is not None:
                    # The model says this needs real computation. Better
                    # to say so than to render values it guessed.
                    raise ValueError("contract lane: model declared computation")
                _bytes = await asyncio.to_thread(
                    render_workbook, _plan, locale=_effective_locale)
                _row = await _staging.stage(
                    db, user_id=user.id, app_id=app_id,
                    name=_plan.get("filename") or f"{_c.filename_hint}.xlsx",
                    media_type=XLSX_MIME, content=_bytes)
                if _row:
                    generated_payload = [_row]
                    _rows = sum(len(sh.get("rows") or [])
                                for sh in _plan["sheets"])
                    response.text = (
                        f"Built your {_c.label.lower()} with {_rows} rows "
                        f"across {len(_plan['sheets'])} "
                        f"sheet{'s' if len(_plan['sheets']) != 1 else ''}.")
                    _gmeta = dict(body.metadata or {})
                    _gmeta["generated_count"] = 1
                    _gmeta["generated_bytes"] = _row["size_bytes"]
                    # The dimension that answers which artifacts real
                    # users generate. Without it the only honest answer
                    # is a guess, and the first weeks of signal are gone
                    # for as long as it is missing.
                    _gmeta["artifact_type"] = _contract_id
                    _gmeta["call_type"] = "artifact_generation"
                    body = body.model_copy(update={"metadata": _gmeta})
                    logger.info(
                        "contract_lane_built artifact=%s rows=%s bytes=%s",
                        _contract_id, _rows, _row["size_bytes"])
            except Exception:
                logger.exception(
                    "contract lane failed, serving raw text")

        if _template_id and response and response.text:
            # Template lane execution: parse the extraction, render
            # deterministically, stage through the same pipeline as sandbox
            # artifacts. Failures fall back to the raw model text so the
            # user never gets a dead turn.
            try:
                from app.services import generated_files as _staging
                from app.services.doc_templates import (
                    TEMPLATES,
                    artifact_filename,
                    parse_extraction,
                )
                _t = TEMPLATES[_template_id]
                _plan = parse_extraction(response.text)
                # Slip needs the project's prior plan versions (v2): fetch
                # async here, hand them to the (threaded) renderer. Every
                # renderer accepts the kwarg; the simple style ignores it.
                from app.services import plan_snapshots as _snaps
                _history = await _snaps.history(
                    db, user_id=user.id, project_id=body.project_id)
                # locale: the same `_effective_locale` the language
                # directive used. Without it every tab name, header,
                # legend line and status word the renderer writes itself
                # was English under a plan in the user's language (SS
                # report, pt-BR account, tabs "Slip" and "Receipts").
                _bytes = await asyncio.to_thread(
                    _t["renderer"], _plan, history=_history,
                    locale=_effective_locale)
                _row = await _staging.stage(
                    db, user_id=user.id, app_id=app_id,
                    name=artifact_filename(_t, _plan),
                    media_type=_t["media_type"], content=_bytes)
                if _row:
                    generated_payload = [_row]
                    _n = len(_plan.get("tasks") or [])
                    response.text = (f"Built your {_t['format']} with "
                                     f"{_n} tasks and milestones from "
                                     f"{_plan.get('project') or 'the project'}.")
                    # metering stamp (the sandbox block below is skipped on
                    # the template lane — first live run staged+delivered
                    # but showed gen {} in usage metadata)
                    _gmeta = dict(body.metadata or {})
                    _gmeta["generated_count"] = 1
                    _gmeta["generated_bytes"] = _row["size_bytes"]
                    _gmeta["template_id"] = _template_id
                    # Dedicated call_type for the extraction leg: without it
                    # the extraction absorbs into the surface's chat
                    # call_type and is invisible in cost + timing-hint
                    # curves (the captions_cleanup lesson). Stamped in
                    # metadata AFTER routing ran, so it changes metering
                    # only, never model resolution.
                    _gmeta["call_type"] = f"doc_extract_{_template_id}"
                    body = body.model_copy(update={"metadata": _gmeta})
                    # Plan snapshot (detailed gantt v2 groundwork): persist
                    # the extracted task list so slip is computable against
                    # dated history later. Best-effort, never kills a turn.
                    try:
                        from app.services import plan_snapshots as _snaps
                        await _snaps.record(
                            db, user_id=user.id, app_id=app_id,
                            project_id=body.project_id,
                            template_id=_template_id, plan=_plan)
                    except Exception:
                        logger.exception("plan snapshot write failed")
            except Exception:
                logger.exception("template lane render failed — serving raw text")
        if body.generation and response and response.raw_response_json:
            from app.services.document_generation import collect_generated_files
            generated_payload = await collect_generated_files(
                db,
                raw_response_json=response.raw_response_json,
                api_key=key_scope.anthropic_key(request.app.state.settings),
                remote_configs=request.app.state.remote_configs,
                user_id=user.id,
                app_id=app_id,
                generation_id=_generation_id,
            )
            if generated_payload:
                _gmeta = dict(body.metadata or {})
                _gmeta["generated_count"] = len(generated_payload)
                _gmeta["generated_bytes"] = sum(g["size_bytes"] for g in generated_payload)
                body = body.model_copy(update={"metadata": _gmeta})

        if _generation_id:
            from app.services import generation_turns
            await generation_turns.finish(
                db, user_id=user.id, app_id=app_id, generation_id=_generation_id,
                status="done", text=(response.text or ""),
                generated_files=generated_payload,
            )
            # "Your file is ready" (SS contract 2026-09-05). NOT inside
            # finish(), which stays a pure row write and is also called on
            # both failure paths: a fire-and-forget task with its own
            # connection, so Apple's latency never lands in this response
            # and a push failure can never fail a turn that succeeded. The
            # acked_at suppression is re-read inside, at send time.
            async def _push_file_ready(uid: str, gid: str, settings_ref):
                import aiosqlite as _sq
                from app.services.apns import notify_generation_done
                try:
                    _path = settings_ref.database_url.replace("sqlite+aiosqlite:///", "")
                    async with _sq.connect(_path) as _db:
                        _db.row_factory = _sq.Row
                        await notify_generation_done(
                            _db, settings=settings_ref, user_id=uid, generation_id=gid)
                except Exception as _e:  # noqa: BLE001 — never touch the turn
                    logger.warning("apns: file-ready push failed: %s", _e)

            asyncio.create_task(_push_file_ready(
                user.id, _generation_id, request.app.state.settings))
        if generated_payload:
            # Monthly count cap (2026-07-19): count builds that staged
            # artifacts — both lanes (sandbox + template). Failures burn
            # no quota, and neither do plain chat turns that carry a
            # rescue generation_id (those record terminal rows above
            # without files). Lives here, not in generation_turns.finish:
            # quota is the router's concern, and the terminal-record
            # service stays usable against the bare generations DDL.
            # ⚠ generations_used is on the ACCOUNT row, which every app
            # shares (SIWA subject ids are per developer TEAM). Under Scott's
            # multitenancy ruling of 2026-09-02 the apps must not share
            # anything just because their users share an identity, so an app
            # that does not own this lane is REFUSED rather than charged:
            # sharing is the bug, and declining to charge is the safe
            # direction. Measured the same day: artifact_generation is
            # ShoulderSurf's alone (6 calls ever), so this is a tripwire
            # rather than a repair, which is precisely why it is worth
            # having. A latent leak gives no signal on the day it goes live.
            #
            # The permanent fix is a per-app counter table. Not built here:
            # this counter rides the allocation cycle while the memory
            # counter carries its own period, and reconciling the two is a
            # migration rather than a guard.
            from app.services.app_budget import may_charge_shared_counter
            _gen_app = _app(request)
            if not may_charge_shared_counter("generations_used", _gen_app):
                logger.error(
                    "generation_quota_refused app=%s: generations_used lives "
                    "on the shared account row and belongs to shouldersurf. "
                    "Give %s its own counter before enabling this lane.",
                    _gen_app, _gen_app)
            else:
                await db.execute(
                    "UPDATE users SET generations_used = generations_used + 1 "
                    "WHERE id = ?", (user.id,))
                await db.commit()

        # 7. Calculate cost from pricing data
        request_cost = 0.0
        if pricing.is_loaded:
            cost = pricing.calculate_cost(
                provider=body.provider,
                model=body.model,
                usage=response.usage,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
            )
            response.cost = cost
            request_cost = cost.get("total_cost", 0.0)

        # 8. Record cost against allocation/overage. A promo call skips the
        # meter (allowance.counts_toward_allowance); its cost still lands in
        # usage_log below, on a row marked with the promo.
        await usage_tracker.record_cost(db, user.id, request_cost, tier, user=user,
                                        app_id=app_id, promo=_promo)

        # 9. Log usage
        await usage_tracker.log_usage(db, user.id, body, response, elapsed_ms, app_id=app_id,
                                      ttft_ms=_ttft_ms)

        # 9.1. Search-usage tracking: count search invocations Anthropic
        # actually performed (mirrored into usage["web_search_requests"] by
        # AnthropicAdapter), increment the per-user counter, and write an
        # audit row per search-bearing response. Fail-open: if the increment
        # fails (e.g., transient DB error), the user effectively gets the
        # search free for this request — accept it rather than block them.
        try:
            searches_performed = int(
                (response.usage or {}).get("web_search_requests") or 0
            )
        except (TypeError, ValueError):
            searches_performed = 0
        # The research leg's searches are the user's searches. They happen
        # on a call whose response never reaches this block, so without
        # this the counter sits still while a capped, paid allowance is
        # spent — the meter stops exactly when the feature starts working.
        searches_performed += _research_searches

        # Surface "did search actually run?" as an explicit boolean so iOS
        # can branch on it (rather than inferring from CTA presence). Fires
        # for every request that had search_state populated — present even
        # when the user is under all caps and gets a counter pill with no
        # CTA. False when the gate stripped the flag (hard cap) OR when the
        # provider doesn't support search.
        if search_state is not None:
            search_state["was_used"] = searches_performed > 0

        if searches_performed > 0:
            try:
                await db.execute(
                    "UPDATE users SET searches_used = searches_used + ? WHERE id = ?",
                    (searches_performed, user.id),
                )
                # Bump the on-the-wire counter to match the post-increment
                # DB state so iOS's `updateSearchUsage(from: search_state)`
                # advances the pill in lockstep with this response. Without
                # this, search_state.used is the pre-LLM snapshot and iOS
                # writes back the same value it already had — the pill
                # appears frozen until /v1/usage/me is fetched on app
                # foreground (observed bug, request 19:46:00 UTC 2026-05-07).
                if search_state is not None and search_state.get("used") is not None:
                    search_state["used"] = search_state["used"] + searches_performed
                # Audit row: one per response. Cost = $10 / 1000 searches
                # (Anthropic flat fee for web_search tool usage); the input
                # tokens consumed by returned search content are tracked
                # separately under usage_log.estimated_cost_usd.
                import uuid as _uuid
                await db.execute(
                    """INSERT INTO search_usage
                       (id, user_id, request_timestamp, meeting_id, provider,
                        model, searches_count, search_cost_usd, app_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(_uuid.uuid4()),
                        user.id,
                        datetime.now(timezone.utc).isoformat(),
                        body.get_meta("meeting_id"),
                        body.provider,
                        body.model,
                        searches_performed,
                        searches_performed * 0.01,
                        app_id if app_id != "unknown" else None,
                    ),
                )
                await db.commit()
            except Exception as e:
                logger.warning(
                    "search_usage tracking failed for user %s: %s — "
                    "search ran, counter not incremented (fail-open)",
                    user.id, e,
                )

        # 9.5. Feature hooks (after LLM) — async, non-blocking
        for feature_name, hook in feature_hooks.items():
            state = entitlement_state(
                request.app.state.remote_configs, user.effective_tier,
                feature_name, _app(request))
            if feature_name in hook_results:
                await hook.after_llm(user, body, response, hook_results[feature_name], state, app_id=app_id)

        # Server-controlled tier label. Decoupled from `response.model` so we
        # can swap models per tier without breaking iOS attribution UI.
        from app.services.ai_tier import tier_to_ai_tier
        response.ai_tier = tier_to_ai_tier(effective_tier_name)

        # Same normalised stop reason the streaming done event carries, so a
        # client does not have to detect truncation two different ways
        # depending on which transport it happened to use. TR's three long
        # decoders (live round score, compare report, mock scoring) are the
        # ones that need it, and they are not all on the same transport.
        from app.services.stop_reason import audit_missing, normalise_stop_reason
        response.stop_reason = normalise_stop_reason(response.usage)
        if response.stop_reason is None:
            audit_missing(response.usage, provider=response.provider,
                          model=response.model, call_type=body.get_meta("call_type"))

        # N-400 interviewer lane: a VISIBLE backstop for a stale `asking`
        # (the node whose answer just arrived named as the next question).
        # Drops only when every field of that node has a fact in this same
        # response, marks the drop in the JSON and logs it with the turn id,
        # so the auditor can count hits per run. See
        # app/services/n400_interviewer_guard.py.
        if response and response.text and body.get_meta("call_type") == "n400_interviewer_turn":
            from app.services.n400_interviewer_guard import guard_response_text

            # conf-v25 turn 79: the lane claimed Part 9 complete having
            # recorded one of six oath fields, and spoke that claim aloud.
            # The agenda still held q_p9_oath, so GP's own input refuted it.
            # Dropping the object is not enough because the harm is in the
            # REPLY she hears, so the turn is REFUSED and retried once with
            # a reminder naming the open node. Same shape as the envelope
            # retry above. If the retry still contradicts, the object is
            # dropped so nothing downstream can credit a completion that
            # never happened.
            from app.services.n400_interviewer_guard import (
                checkpoint_is_refused, checkpoint_reminder,
                drop_contradicted_checkpoint, mark_checkpoint_refused,
            )
            _agenda = body.get_meta("agenda")
            _known = body.get_meta("known_facts")
            _said = body.get_meta("user_input") or _n400_utterance
            _bad_cp = checkpoint_is_refused(response.text, _agenda, _known, _said)
            if _bad_cp is not None:
                _cp_turn = body.get_meta("turn_id")
                logger.warning(
                    "n400_checkpoint_refused turn_id=%s part=%s reason=%s",
                    _cp_turn, _bad_cp["part"], _bad_cp["reason"])
                _cp_body = body.model_copy(update={
                    "user_content": (body.user_content or "") + checkpoint_reminder(_bad_cp)})
                _cp_retry = await route_with_fallback(
                    provider_router, _cp_body, db, request.app.state.settings,
                )
                _cp_text = _strip_json_code_fence(_cp_retry.text or "") if _cp_retry else ""
                _cp_ok = bool(_cp_text and checkpoint_is_refused(_cp_text, _agenda, _known, _said) is None)
                await _log_guard_retry(
                    usage_tracker, db, user.id, _cp_body, _cp_retry, start,
                    "checkpoint", resolved=_cp_ok, app_id=app_id, pricing=pricing)
                if _cp_ok:
                    logger.warning(
                        "n400_checkpoint_retried turn_id=%s code=%s",
                        _cp_turn, _bad_cp["code"])
                    response = _cp_retry
                    response.text = mark_checkpoint_refused(
                        _cp_text, _bad_cp, retried=True, resolved=True)
                else:
                    logger.warning("n400_checkpoint_retry_failed turn_id=%s", _cp_turn)
                    response.text, _ = drop_contradicted_checkpoint(response.text, _agenda)
                    response.text = mark_checkpoint_refused(
                        response.text, _bad_cp, retried=True, resolved=False)

            # The one harm no later correction reaches: offering a
            # modification of the work-of-national-importance oath clause,
            # which permits none. Refuse and retry, never block: a retry can
            # only rewrite a sentence, while a guard that traps her
            # mid-interview is worse than the thing it guards.
            from app.services.n400_interviewer_guard import (
                OATH_MODIFICATION_REMINDER, mark_impossible_modification,
                offers_impossible_oath_modification,
            )
            _bad_oath = offers_impossible_oath_modification(response.text)
            if _bad_oath is not None:
                _o_turn = body.get_meta("turn_id")
                logger.warning(
                    "n400_impossible_oath_modification turn_id=%s locale=%s offer=%s",
                    _o_turn, _bad_oath["locale"], _bad_oath["offer"])
                _o_body = body.model_copy(update={
                    "user_content": (body.user_content or "") + OATH_MODIFICATION_REMINDER})
                _o_retry = await route_with_fallback(
                    provider_router, _o_body, db, request.app.state.settings,
                )
                _o_text = _strip_json_code_fence(_o_retry.text or "") if _o_retry else ""
                _o_ok = bool(_o_text and offers_impossible_oath_modification(_o_text) is None)
                await _log_guard_retry(
                    usage_tracker, db, user.id, _o_body, _o_retry, start,
                    "oath_modification", resolved=_o_ok, app_id=app_id, pricing=pricing)
                if _o_ok:
                    logger.warning("n400_impossible_oath_modification_retried turn_id=%s", _o_turn)
                    response = _o_retry
                    response.text = mark_impossible_modification(
                        _o_text, _bad_oath, retried=True, resolved=True)
                else:
                    # Marked and allowed through. Never blocked.
                    logger.error(
                        "n400_impossible_oath_modification_UNRESOLVED turn_id=%s sentence=%s",
                        _o_turn, _bad_oath["sentence"])
                    response.text = mark_impossible_modification(
                        response.text, _bad_oath, retried=True, resolved=False)

            # The flag said not over and the sentence told her to file.
            # conf-es-full-1 turns 86, 87 and 99: interview_over was never
            # true, the clear-guard fired correctly all three times, and she
            # was still told "queda completa toda la solicitud" and "usted
            # misma la firma y la presenta" with five oath fields blank. The
            # structured field was right; only the sentence speaks to her.
            from app.services.n400_interviewer_guard import (
                CLOSING_WHILE_OPEN_REMINDER, closes_in_words_while_agenda_open,
                mark_closing_while_open,
            )
            _closing = closes_in_words_while_agenda_open(response.text, _agenda)
            if _closing is not None:
                _c_turn = body.get_meta("turn_id")
                logger.error(
                    "n400_closed_in_words_while_open turn_id=%s locale=%s phrase=%s open=%d",
                    _c_turn, _closing["locale"], _closing["phrase"],
                    len(_closing["open_nodes"]))
                _c_body = body.model_copy(update={
                    "user_content": (body.user_content or "") + CLOSING_WHILE_OPEN_REMINDER})
                _c_retry = await route_with_fallback(
                    provider_router, _c_body, db, request.app.state.settings,
                )
                _c_text = _strip_json_code_fence(_c_retry.text or "") if _c_retry else ""
                _c_ok = bool(_c_text and closes_in_words_while_agenda_open(_c_text, _agenda) is None)
                await _log_guard_retry(
                    usage_tracker, db, user.id, _c_body, _c_retry, start,
                    "closing_while_open", resolved=_c_ok, app_id=app_id, pricing=pricing)
                if _c_ok:
                    logger.warning("n400_closing_while_open_retried turn_id=%s", _c_turn)
                    response = _c_retry
                    response.text = mark_closing_while_open(
                        _c_text, _closing, retried=True, resolved=True)
                else:
                    logger.error(
                        "n400_closing_while_open_UNRESOLVED turn_id=%s phrase=%s",
                        _c_turn, _closing["phrase"])
                    response.text = mark_closing_while_open(
                        response.text, _closing, retried=True, resolved=False)

            # A row that ends before it starts (run 3, 2026-10-07: a prior
            # address filed from 2019-03-03 to 2019-03-02, overwriting the
            # partial 2016-08 she had given). Refused and retried once with
            # the conflicting pair named; if the retry still inverts, the
            # inverted dates are dropped, never filed.
            from app.services.n400_interviewer_guard import (
                date_inversion_reminder, date_inversions, drop_inverted_dates,
                mark_date_inversion,
            )
            _inverted = date_inversions(response.text, _known)
            if _inverted:
                _d_turn = body.get_meta("turn_id")
                logger.warning(
                    "n400_date_inversion turn_id=%s fields=%s",
                    _d_turn, ",".join(i["field_id"] for i in _inverted))
                _d_body = body.model_copy(update={
                    "user_content": (body.user_content or "") + date_inversion_reminder(_inverted)})
                _d_retry = await route_with_fallback(
                    provider_router, _d_body, db, request.app.state.settings,
                )
                _d_text = _strip_json_code_fence(_d_retry.text or "") if _d_retry else ""
                _d_ok = bool(_d_text and not date_inversions(_d_text, _known))
                await _log_guard_retry(
                    usage_tracker, db, user.id, _d_body, _d_retry, start,
                    "date_inversion", resolved=_d_ok, app_id=app_id, pricing=pricing)
                if _d_ok:
                    logger.warning("n400_date_inversion_retried turn_id=%s", _d_turn)
                    response = _d_retry
                    response.text = mark_date_inversion(
                        _d_text, _inverted, retried=True, resolved=True)
                else:
                    logger.error(
                        "n400_date_inversion_UNRESOLVED turn_id=%s fields=%s",
                        _d_turn, ",".join(i["field_id"] for i in _inverted))
                    response.text = mark_date_inversion(
                        drop_inverted_dates(response.text, _inverted), _inverted,
                        retried=True, resolved=False)

            response.text = guard_response_text(
                response.text, _agenda, body.get_meta("turn_id"),
                user_content=body.get_meta("user_input") or _n400_utterance,
                conversation=body.get_meta("conversation"),
                choice_fields=body.get_meta("choice_fields"),
                locale=body.get_meta("locale"),
                known_facts=body.get_meta("known_facts"),
                applicant_line_field_ids=body.get_meta("applicant_line_field_ids"))
            # After the deterministic guards, so it judges only the facts
            # that survived them. Marks, never drops, and every failure
            # leaves the text as it was. See n400_evidence_support.
            from app.services.document_generation import _typesafe_mode
            from app.services.n400_evidence_support import mark_unsupported_enum_facts
            _ts_mode, _ts_key = _typesafe_mode()
            response.text = await mark_unsupported_enum_facts(
                response.text, _agenda,
                body.get_meta("user_input") or _n400_utterance,
                body.get_meta("turn_id"), app_id, _ts_mode, _ts_key,
                # The client's per-field option catalogue (2026-09-22). A
                # dict in metadata never reaches the prompt: prompt_assembly
                # substitutes only the {{names}} a template writes.
                choice_fields=body.get_meta("choice_fields"))
            # After the unsupported check, so a restored fact is not judged
            # twice. Always strips facts_pending_support from the wire; fails
            # closed to "dropped". See restore_supported_carried_facts.
            from app.services.n400_evidence_support import restore_supported_carried_facts
            response.text = await restore_supported_carried_facts(
                response.text, _agenda, body.get_meta("turn_id"), app_id, _ts_mode, _ts_key,
                choice_fields=body.get_meta("choice_fields"))

        # Surface the cleaned transcript (if cleanup ran for this analysis call)
        # so iOS can persist it to MeetingRecord.cleanedTranscript. Absent when
        # cleanup was skipped or failed — iOS falls back to raw silently.
        if cleaned_for_response is not None:
            response.cleaned_transcript = cleaned_for_response

        # 10. Build response with allocation headers
        response_data = response.model_dump()
        # Raw provider wire payloads are metering/debug internals (usage_log
        # metadata), never client wire: raw_request carries the assembled
        # system prompt (GP-owned for managed calls) and raw_response the
        # provider's identity and internal blocks — and together they tripled
        # response size (caught by SS's 74KB console forensics, 2026-07-11).
        response_data.pop("raw_request_json", None)
        response_data.pop("raw_response_json", None)

        # Below-tier upsell: the served tier-aware line leads the reply.
        # Unarmed by construction (the gate failed on tier), so this never
        # coexists with generated_files or the pro teaser envelope.
        if _gen_upsell_line and response_data.get("text"):
            response_data["text"] = (
                response_data["text"] + "\n\n" + _gen_upsell_line)

        # Suggested title (2026-08-17). A meeting title was written by
        # exactly two things: post session analysis, or the full report.
        # The auto summary never wrote one, and a meeting long enough to
        # earn a report has its analysis deliberately SKIPPED because the
        # report was expected to supply it. So a meeting whose report
        # never arrives got neither, and nothing repaired it later: a
        # real 23 minute meeting rendered as "Meeting Summary" while its
        # own summary named QA issues, latency and form availability.
        #
        # ABSENT is a valid and preferred answer. The client treats a
        # served title as authoritative and skips its own fallback, so a
        # generic title from us is strictly worse than none: they still
        # have a date, and a wrong name sticks. `clean_title` enforces
        # that on our side rather than trusting the prompt.
        if (call_type == "summary"
                and body.get_meta("prompt_mode") in _title_modes
                and response_data.get("text")):
            _title = await _meeting_title.suggest_title(
                provider_router, response_data["text"],
                on_subcall=lambda treq, tresp, tms:
                    usage_tracker.record_and_log(
                        db, user=user, tier=tier, app_id=app_id,
                        request=treq, response=tresp, elapsed_ms=tms,
                        pricing=pricing, promo=_promo),
            )
            if _title:
                response_data["suggested_title"] = _title

        # Search-state sidecar (independent of feature_state, which is owned
        # by the project_chat / budget paths). Always populated when the
        # request had search_enabled=true so iOS can render a "searches used
        # this month" pill, with `cta` non-null only when a soft- or hard-cap
        # message needs to surface.
        if search_state is not None:
            response_data["search_state"] = search_state

        # Generated artifacts (phase 2a): additive — absent when none. The
        # client downloads immediately (URLs are a 6h fetch window, not storage).
        if generated_payload:
            response_data["generated_files"] = generated_payload

        # Traceability: a tap is a DECISION and belongs in the record.
        #
        # Scott, 2026-08-17: "if we give somebody a CTA that asks whether
        # they want a file created and they click on it, we should be
        # clear that that is in fact making the file, and leave it in the
        # chat along with all of the other exchanges, so that later if
        # they stumble upon it we can see the complete conversation,
        # including the fact that they made a decision to click on that."
        #
        # A tap currently renders as the original question repeated, so
        # the transcript shows a question that mysteriously produced a
        # file and no sign anybody chose anything. We serve the words
        # rather than let the client invent them, same as every other
        # user-visible string ([[app knobs are ours]]).
        if _gen_armed and _confirmed_via_offer:
            response_data["decision_record"] = {
                "kind": "file_build_confirmed",
                # What the USER's turn should read as in the transcript,
                # instead of the question echoed back at them.
                "user_line": "Yes, create the file.",
                # What we did about it, so the record says a build STARTED
                # even when the outcome later says it produced nothing.
                "assistant_line": "Building the file you asked for.",
                "persist": True,
            }
        #
        # The user tapped a button, watched a progress card count up
        # against a served estimate, and then the card was replaced by a
        # paragraph. Nothing anywhere said a file had failed to appear,
        # so it reads as the app quietly losing the request. Observed
        # live 2026-08-17 on a teaser tap.
        #
        # This is the same rule as the phase label: the client renders
        # what we tell it, so an outcome we do not report is an outcome
        # that did not happen as far as the user can tell. Factual, and
        # it names the thing that DID happen, since the answer above is
        # still worth reading.
        if (_gen_armed and body.get_meta("generation_confirmed")
                and not generated_payload):
            logger.warning(
                "confirmed_build_produced_no_file lane=%s artifact=%s",
                "contract" if _contract_id else
                ("template" if _template_id else "sandbox"),
                _contract_id or _template_id or "-")
            response_data["build_outcome"] = "no_file"
            # SERVED, not hardcoded. This sentence is persisted into the
            # stored answer, so it outlives the view a field lives in,
            # and that durability is exactly why it has to be
            # localizable: written in English here it would sit in
            # English forever inside a French or Japanese transcript,
            # past the reach of our own text hygiene and the client's
            # localization both. `_confirmation` is already resolved
            # against the request's Accept-Language.
            _no_file_text = str(_confirmation.get("no_file_text") or "").strip()
            if response_data.get("text") and _no_file_text:
                response_data["text"] = (
                    f"{response_data['text']}\n\n({_no_file_text})")

        # Reactive capture-quality note (2026-07-20): when a reproduction
        # actually produced a file FROM a submitted image, and that image
        # reads as too soft, append the served capture guidance to the
        # reply. Reactive-in-the-reply beats nagging up front, and scoping
        # to this lane (generated_payload + images) keeps casual photo
        # queries untouched. Gated by served flag, fail-open.
        if generated_payload and body.images and response_data.get("text"):
            from app.services.image_quality import maybe_capture_quality_note
            _quality_note = maybe_capture_quality_note(
                body.images, request.app.state.remote_configs, user.tier)
            if _quality_note:
                response_data["text"] = (
                    response_data["text"] + "\n\n" + _quality_note)

        # Native action block (SS request 2026-07-19): additive, absent by
        # default. Action-items-shaped asks on the chat surfaces get a
        # structured reminders payload extracted from the finished answer
        # (post-answer sub-call — display text stays clean, no sentinels).
        # Never on armed generation turns; fail-open everywhere.
        if (not body.generation and not _template_id and not generated_payload
                and response_data.get("text")):
            from app.services.native_actions import maybe_extract_native_action
            _native_action = await maybe_extract_native_action(
                provider_router, request.app.state.remote_configs,
                prompt_mode=body.get_meta("prompt_mode"),
                question=body.user_content or "",
                answer_text=response_data["text"],
                on_subcall=lambda creq, cresp, cms: usage_tracker.record_and_log(
                    db, user=user, tier=tier, app_id=app_id,
                    request=creq, response=cresp, elapsed_ms=cms,
                    pricing=pricing, promo=_promo),
            )
            if _native_action:
                response_data["native_action"] = _native_action
        if _teaser_state and not generated_payload:
            # soft-intent teaser (SS design, replacing their manual toggle):
            # same envelope family they render everywhere; the tap resends
            # this ask with generation_confirmed. Built once above so the
            # streaming done event serves the identical shape.
            response_data["feature_state"] = _teaser_state
            # Remember WHAT we just offered to turn into a file. The card
            # says "want this as a real file?" about the answer directly
            # above it, and this is the first moment that answer exists.
            # Without it the tap re-runs the question instead, which is
            # how a question shaped like file vocabulary produced a
            # progress card and then a paragraph (live 2026-08-17).
            if _gen_teaser_offer_id and response_data.get("text"):
                from app.services import generation_offers as _go_attach
                _go_attach.attach_answer(
                    user.id, _gen_teaser_offer_id, response_data["text"])

        # The language GP DIRECTED, as a BCP-47 primary subtag, or None when
        # no directive was sent (English or missing locale). None is not
        # reported as "en" on purpose: with no directive the served recipe
        # says "write in the language the participants speak", so an English
        # phone with a Spanish meeting gets Spanish, and a field claiming "en"
        # there would be a status field that lies. SS stamps every generated
        # artifact with this so it knows which rendition still owes
        # (translation redesign, 2026-09-09). Streaming carries the same key
        # on its "done" event.
        response_data["output_language"] = output_language_subtag(_output_locale)
        if _promo:
            # The echo (rule 4): SS compares this against what it asked for.
            response_data["promo"] = promo_metering.echo_body(_promo)
        json_response = JSONResponse(content=response_data)
        if _promo:
            json_response.headers["X-Promo"] = promo_metering.echo_header(_promo)

        # Surface the output-language injection so a Spanish end-to-end run can be
        # confirmed at the wire (GP injected) vs the model merely happening to
        # answer in-language. Present only when the directive was actually applied.
        if _output_locale:
            json_response.headers["X-Output-Locale"] = _output_locale

        if effective_limit != -1:
            new_monthly_used = monthly_used + (0.0 if _promo else request_cost)
            percent = min(100, new_monthly_used / effective_limit * 100)
            json_response.headers["X-Allocation-Percent"] = f"{percent:.1f}"
            if percent >= 80:
                json_response.headers["X-Allocation-Warning"] = "true"
            json_response.headers["X-Monthly-Used"] = f"{new_monthly_used:.4f}"
            json_response.headers["X-Monthly-Limit"] = f"{effective_limit:.2f}"

        # Feature response headers
        for feature_name, hook in feature_hooks.items():
            if feature_name in hook_results:
                state = entitlement_state(
                request.app.state.remote_configs, user.effective_tier,
                feature_name, _app(request))
                for k, v in hook.response_headers(hook_results[feature_name], state).items():
                    json_response.headers[k] = v

        return json_response

    # 6b. Generation transport, Phase A (handoff Part 2). A CONFIRMED
    # generation turn is answered as SSE on every surface: started ->
    # timer-based heartbeats (honest: elapsed vs served expectation, no
    # fake precision) -> result carrying the byte-identical JSON body ->
    # or error. The client's only timeout is "no event for 30s". Unconfirmed
    # armed turns (the dark e2e lane) keep the plain JSON path.
    # `_contract_id` belongs here for the same reason the other two do:
    # it is a confirmed build, and this gate is what turns a turn into
    # started -> heartbeats -> result instead of a silent wait. Without
    # it the contract lane fell through to the plain chat stream, so the
    # client showed its generic thinking indicator for three minutes
    # with no build progress and no served expectation (observed on
    # device 2026-08-16). The user asked for a file and the UI never
    # said one was being made.
    _gen_sse = bool(
        (body.generation or _template_id or _contract_id)
        and body.get_meta("generation_confirmed")
        and _gen_confirmation_enabled
    )
    # 6c. Chat transport (2026-08-29). Project Chat is excluded from
    # `should_stream` above, deliberately and correctly — that exclusion is
    # what kept it immune to the 07-13 bug where a confirmed Gantt turn
    # token-streamed raw task-graph JSON into the bubble and built no file.
    # But the exclusion also took it off the ONLY path that emits heartbeats,
    # so a Project Chat turn sent nothing at all — not one byte, not even
    # HTTP response headers — until the whole JSON was built.
    #
    # Measured on Scott's device 2026-08-29: three turns carrying 400,653
    # bytes of documents ran 66.4s, 56.3s and 56.7s, completed successfully,
    # cost $0.7995, and NONE reached the phone. All three logged 499 at the
    # edge. The turn that survived was the 2.5s one — delivery tracked
    # DURATION, not the files. SS's device log proved the other half: turn 4
    # died in the FOREGROUND after 36s with `request_id=none` and zero lines
    # parsed, so response headers never arrived either.
    #
    # So: keep the model output buffered internally (the renderer and the
    # generation diversion are untouched, nothing token-streams) and change
    # only the TRANSPORT. Heartbeat every `_PROGRESS_TICK_SECONDS`, then
    # deliver the byte-identical JSON body in `generation_result`, which is
    # the frame the client already substitutes for a non-stream body
    # (CloudZapProvider.swift:967). Zero client changes, so builds already
    # on phones get the fix.
    #
    # NOT `generation_started`, and NOT `generation_progress`: any
    # `generation_*` event sets `sawGenerationEvents` on the client, which is
    # what now gates its "your file is still being built" copy. A plain chat
    # turn must never arm that claim, so its heartbeat rides the untyped
    # family instead. Verified in their parser, not assumed.
    # Gated on the build, because the repo can name the floor but cannot say
    # what is installed. SS read build 695 (c08d89c) and build 803 (4661176)
    # line by line: both carry the `generation_result` case AND the JSON
    # branch's `?? result.data` fallback, and either half missing would make
    # the frame useless. Below 695 the envelope would arrive as a stream with
    # no text events and render an EMPTY answer, which is worse than the
    # silence it replaces, so `chat_sse_allowed` fails CLOSED on a build it
    # cannot read. Drop the floor once the installed distribution is known.
    def _chat_sse_build_ok() -> bool:
        from app.routers.config import load_apps
        from app.services import version_gate
        _registry = getattr(request.app.state, "app_versions", {}) or {}
        _apps = load_apps()
        _app = getattr(request.state, "app_id", None)
        return version_gate.chat_sse_allowed(
            version_gate.chat_sse_floor(_registry, _apps, _app),
            version_gate.build_number(
                request.headers.get("X-App-Build"),
                request.headers.get("User-Agent"),
                version_gate.user_agent_app_name(_registry, _apps, _app)))

    async def _run_turn_tracked(db=db, on_text_delta=None) -> JSONResponse:
        """`_run_turn_tail` plus the terminal turn record.

        One wrapper rather than a record at each call site: the tail is
        reached from the plain JSON path and from inside the SSE envelope's
        task, and a store that only covers one of them would make the retry
        free on some turns and not others, which is worse than not having it
        because nobody could predict which.

        A failure is recorded too. "We tried and it failed" is a real answer
        and replaying it beats re-running a turn that will fail the same way.
        """
        if not _turn_id:
            return await _run_turn_tail(db=db, on_text_delta=on_text_delta)
        from app.services import chat_turns as _ct
        try:
            _resp = await _run_turn_tail(db=db, on_text_delta=on_text_delta)
        except HTTPException as _e:
            _d = _e.detail if isinstance(_e.detail, dict) else {"message": str(_e.detail)}
            # Store a terminal failure ONLY when the turn actually cost
            # money. Otherwise abandon the id so a retry RE-RUNS.
            #
            # As merged, #823 stored every failure, so once a turn was
            # recorded failed every subsequent send of that id replayed it
            # instantly and forever without reaching a model. Correct for
            # "do not rebuild work we already did", wrong for a retry
            # button: a client reusing the id, which is what the whole
            # design tells it to do, got an affordance guaranteed to fail.
            # And the failure most likely to be replayed forever was a
            # transient upstream one, which is precisely what a retry fixes.
            #
            # The axis is COST, not the error code. SS proposed a list of
            # transient-versus-terminal codes and the billed property is
            # better: it is the thing "do not rebuild work" is actually
            # about, and it needs no string list to agree across two
            # codebases, which is the misnaming half of the typed-hop class.
            #
            # retryable falls out of the SAME fact rather than a second
            # list: if we abandoned, a retry re-runs and may differ; if we
            # stored, a retry replays this and cannot. One property, one
            # source, nothing for the client to re-derive.
            _billed = _ct.upstream_was_billed()
            # One exception to "retryable is the billed fact", and it is a
            # provider fact, not a code list: when the provider refused the
            # REQUEST itself (its own 4xx, not our key or quota; see
            # provider_refused), the same request is refused again, so a
            # retry button would be an affordance guaranteed to fail. The
            # stream path says the same on its error event (2026-12-08).
            # The id is still abandoned, not stored: nothing was billed.
            from app.services.anthropic_or_fallback import provider_refused
            _retryable = not _billed and not provider_refused(_e)
            _err = {"code": _d.get("code", "provider_error"),
                    "message": _d.get("message", "the turn failed"),
                    "http_status": _e.status_code,
                    "retryable": _retryable}
            if _billed:
                await _ct.finish(db, user_id=user.id, app_id=app_id,
                                 turn_id=_turn_id, status="failed", error=_err)
            else:
                _ct.abandon(user.id, _turn_id)
            logger.info("chat_turn failed turn_id=%s billed=%s stored=%s",
                        _turn_id, _billed, _billed)
            # Re-raise CARRYING retryable, not bare.
            #
            # The first version of this built `_err` for storage and then
            # `raise`d the original exception, so the field reached the
            # stored row and never reached the LIVE response. That is half
            # of what SS asked for, and the half they cannot work around:
            # the live error is the one their retry ladder reads. Caught by
            # writing the test, which had asserted only `status >= 400` and
            # passed without the feature existing.
            #
            # Only enriched when the detail was ALREADY a dict. A string
            # detail promoted to an object would be a wire-shape change for
            # every client parsing it, which is a two-sided deploy, and
            # these paths raise dicts.
            if isinstance(_e.detail, dict):
                raise HTTPException(
                    status_code=_e.status_code,
                    detail={**_e.detail, "retryable": _retryable},
                ) from _e
            raise
        except BaseException:
            # BaseException, not Exception: the sentence stream's wall clock
            # CANCELS this task, and CancelledError is not an Exception, so
            # before 2026-11-16 a stream_timeout ran neither finish nor
            # abandon and the id read in_progress until the 240s valve (found
            # by the Fable auditor). A cancelled turn stores nothing, so a
            # same-id resend runs fresh, and that is the honest answer: we
            # cannot say whether the cancelled call was billed.
            # Never leave the id in flight on an unexpected error: a retry
            # would poll `in_progress` until the leak valve expired it.
            _ct.abandon(user.id, _turn_id)
            raise
        await _ct.finish(db, user_id=user.id, app_id=app_id, turn_id=_turn_id,
                         status="done", body=json.loads(bytes(_resp.body)))
        return _resp

    _pf("preflight_end")

    # One line per turn carrying the whole breakdown, because a phase timing
    # split across several log lines cannot be read as a total and nobody
    # reconstructs it. Emitted for EVERY turn, not only slow ones: a
    # threshold would make the fast turns invisible and the distribution
    # unknowable, and "how long is pre-flight normally" is the question this
    # exists to answer.
    try:
        _pf_total = (time.monotonic() - _pf_t0) * 1000
        logger.info(
            "chat_preflight",
            extra={
                "total_ms": round(_pf_total, 1),
                "marks_ms": {k: round(v, 1) for k, v in _pf_marks},
                "doc_count": len(body.documents or []),
                "call_type": body.get_meta("call_type"),
                "streaming": bool(body.stream),
                "has_turn_id": bool(_turn_id),
            },
        )
    except Exception:
        # An instrument must never break the turn it is watching.
        logger.exception("chat_preflight_probe_failed")

    # Emitted BEFORE the n400 stream branch below. It used to sit after it,
    # so that branch returned first and a streamed interviewer turn logged no
    # pre-flight timing at all, which is how seven seconds of it went
    # unattributed for an evening.
    # THE N-400 INTERVIEWER LANE STREAMS SENTENCES, NOT TOKENS, and only on
    # its own transport. The generic stream gate above still refuses this
    # lane (its wall is unchanged and its reason still holds): that path
    # returns before _run_turn_tail. This one RUNS the tail, with a delta
    # consumer attached, so every guard fires on the streamed turn and only
    # complete sentences leave early. It sits here, after _run_turn_tracked
    # is defined, because that closure is what it hands the transport. See
    # app/services/n400_sentence_stream.py.
    if body.stream and call_type in INTERVIEWER_CALL_TYPES:
        return await _handle_n400_sentence_stream(
            body, request, run_tail=_run_turn_tracked)

    _chat_sse = bool(not _gen_sse and is_project_chat and body.stream
                     and _chat_sse_build_ok())

    if not (_gen_sse or _chat_sse):
        return await _run_turn_tracked()

    import json as _json

    def _sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {_json.dumps(data)}\n\n"

    async def _generation_events():
        _t0 = time.monotonic()
        _expected = _gen_expected_seconds or 150
        # Every artifact estimate we hold was measured on a build ALONE.
        # A research-backed build does the searching first, inside the
        # same turn, and that time is invisible to those numbers — so a
        # turn that legitimately runs 260s was promising 170 and the
        # user watched the counter sail past it wondering what broke.
        #
        # Measured 2026-08-16, same artifact and model: 169.7s and
        # 183.0s without research, 255.0s with it. The allowance is that
        # difference, rounded down, and it is added only when search
        # SURVIVED the gate — a stripped flag means no search will run,
        # so the estimate must not grow for one that cannot happen.
        _researching = bool(body.get_meta("search_enabled"))
        if _researching:
            _expected += SEARCH_PHASE_SECONDS
        _started = {
            "expected_seconds": _expected,
            "expected_format": body.get_meta("expected_format"),
        }
        # Split the estimate so the client can say WHY a long wait is
        # long. `expected_seconds` is the total; this is the research
        # slice of it, and the build slice is the subtraction. One field
        # rather than two so the parts cannot disagree with the total.
        #
        # ABSENT when no research leg will run, which is the signal that
        # there is one expectation to render, exactly as today.
        #
        # ⚠ This is an EXPECTATION, never a phase claim. It says a
        # search usually takes about this long; it does NOT say a search
        # is happening now, and it must not be used to retitle a card on
        # a timer. We cannot yet observe the search/build boundary live
        # (the build is one non-streaming request; measured 2026-08-17,
        # four consecutive builds returned in a single leg), and a
        # timer-driven label would be a fabrication that happens to be
        # right most of the time — the exact defect this began as.
        # SS renders it as caption copy only and holds the same line;
        # the observed `phase` token supersedes it, additively.
        if _researching:
            _started["search_expected_seconds"] = SEARCH_PHASE_SECONDS
        # A plain chat turn announces nothing: no build is starting, and
        # `generation_started` would both promise a file and arm the
        # client's still-building copy. See 6c.
        if not _chat_sse:
            yield _sse("generation_started", _started)
        else:
            # Flush the response head NOW. Measured on Scott's device
            # 2026-08-30, turn 4b5ef89ad55f: the phone did not see headers
            # until +10.34s, and the first 5s tick was written at
            # 03:46:21.120 against headers observed at 03:46:21.140. A 20 ms
            # gap: the head is flushed WITH the first body chunk, never
            # before it, so "time to headers" is really time to first byte
            # and the socket is silent until something is written.
            #
            # That 10.34s was 5.32s of pre-flight (400 KB uplink draining,
            # document extraction, the generation_intent classifier's own
            # 2.15s call, prompt assembly) plus a further 5.00s doing
            # nothing but waiting for the first tick. This kills the second
            # half. The generation lane never had the problem because
            # `generation_started` already flushes at t=0.
            #
            # The remaining 5.32s needs the response to start BEFORE the
            # pre-flight, which is a real change and not this one. Worth
            # doing: this morning's two lost turns died 3s and 9s in.
            yield _sse("progress", {"type": "progress", "elapsed_seconds": 0})
        # Own DB connection: this generator outlives the request scope (the
        # dependency-injected connection is already torn down while the
        # stream body runs — caught by CI, ValueError: no active connection).
        import aiosqlite as _aiosqlite
        _db_path = request.app.state.settings.database_url.replace(
            "sqlite+aiosqlite:///", "")
        _sse_db = await _aiosqlite.connect(_db_path)
        _sse_db.row_factory = _aiosqlite.Row

        async def _tail_owning_db():
            # The TASK owns the connection, not the generator: a client
            # disconnect cancels the generator, but the turn must run to
            # completion and write its rescue row + stage its artifact —
            # that's the entire paid-but-unseen case rescue exists for.
            try:
                return await _run_turn_tracked(db=_sse_db)
            finally:
                await _sse_db.close()

        _task = asyncio.create_task(_tail_owning_db())
        while True:
            done, _ = await asyncio.wait(
                {_task}, timeout=_PROGRESS_TICK_SECONDS)
            if done:
                break
            # OBSERVED, not timed. `_phase` flips when the research leg
            # actually returns, so "searching" means a search call is in
            # flight right now and nothing else. If research is not
            # running this is "working" from the first tick, exactly as
            # before. We never guess this from a clock: a label that is
            # right most of the time is still a fabrication, and it is
            # the fabrication this whole thread began as.
            if _chat_sse:
                # Untyped family on purpose (see 6c). The client stamps
                # `lastEventAt` at the top of processSSELine for EVERY line
                # it parses, handled or not, so this resets its 30s stale
                # guard without claiming a build is underway. No expectation
                # is served because we do not have an honest one for a chat
                # turn, and a fabricated countdown is the defect this whole
                # lane began as.
                yield _sse("progress", {
                    "type": "progress",
                    "elapsed_seconds": int(time.monotonic() - _t0),
                })
            else:
                yield _sse("generation_progress", {
                    "elapsed_seconds": int(time.monotonic() - _t0),
                    "expected_seconds": _expected,
                    "phase": _phase["name"],
                })
        try:
            _resp = _task.result()
            yield _sse("generation_result", _json.loads(bytes(_resp.body)))
        except HTTPException as e:
            _detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
            _ev = {"code": _detail.get("code", "provider_error"),
                   "message": _detail.get("message", "generation failed")}
            if isinstance(_detail.get("details"), dict):
                _ev["details"] = _detail["details"]   # same typed family as HTTP errors
            if _chat_sse:
                # Untyped `error` rather than `generation_error`: the client's
                # generation_* branch sets `sawGenerationEvents`, and this
                # frame is richer anyway (it carries http_status). A chat turn
                # never touches the generation family.
                _ev.update({"type": "error", "http_status": e.status_code})
                yield _sse("error", _ev)
            else:
                yield _sse("generation_error", _ev)
        except Exception:
            logger.exception("chat/generation transport: turn failed")
            if _chat_sse:
                yield _sse("error", {"type": "error", "code": "provider_error",
                                     "message": "the turn failed"})
            else:
                yield _sse("generation_error", {"code": "provider_error",
                                                "message": "generation failed"})

    return StreamingResponse(_generation_events(), media_type="text/event-stream")


async def _handle_n400_sentence_stream(body, request, *, run_tail) -> StreamingResponse:
    """SSE for the interviewer lane: complete sentences early, the guarded
    envelope last, through the same tail the JSON path uses.

    Events, in order:
      sentence  {index, locale, text}      each released sentence (never the last)
      progress  {type, elapsed_seconds}     heartbeat while nothing is ready
      envelope  {<the JSON path's body>, stream: {sentences_released,
                 held_sentence, spoken_prefix_stale, buffered}}
      error     {type, code, message, http_status?, sentences_released}

    `envelope` carries EXACTLY the body the non-streaming path serves, so the
    client applies `text` as it does today (auditor ruling 2: the envelope is
    the record; sentences are speech and screen). `held_sentence` is the last
    sentence, never sent as a sentence event, spoken by the client once the
    envelope is applied (ruling 1). `spoken_prefix_stale` is true only if a
    retry in the tail replaced a reply after sentences were released; the
    client then stops and re-speaks from the envelope (ruling 3). `buffered`
    names why a turn streamed nothing (the reasons in n400_sentence_stream).

    The TASK owns its db connection, as the generation transport does: a
    client disconnect cancels the generator, but the turn runs to completion
    and writes its rows, because it has already cost money.
    """
    import asyncio
    import json as _json
    from app.services.n400_sentence_stream import ReleaseController

    def _sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {_json.dumps(data, ensure_ascii=False)}\n\n"

    md = body.metadata or {}
    rc = ReleaseController(
        locale=str(md.get("locale") or body.locale or "en"),
        agenda=md.get("agenda"), known_facts=md.get("known_facts"),
        turn_id=str(md.get("turn_id") or ""),
        call_type=md.get("call_type"),
    )
    queue: asyncio.Queue = asyncio.Queue()

    async def _on_delta(text: str) -> None:
        for ev in rc.feed(text):
            await queue.put(ev)

    async def _events():
        _t0 = time.monotonic()
        import aiosqlite as _aiosqlite
        _db_path = request.app.state.settings.database_url.replace("sqlite+aiosqlite:///", "")
        _sse_db = await _aiosqlite.connect(_db_path)
        _sse_db.row_factory = _aiosqlite.Row

        async def _tail_owning_db():
            try:
                return await run_tail(db=_sse_db, on_text_delta=_on_delta)
            finally:
                await _sse_db.close()

        _task = asyncio.create_task(_tail_owning_db())
        released = 0
        try:
            while True:
                get = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait({get, _task}, timeout=_PROGRESS_TICK_SECONDS,
                                             return_when=asyncio.FIRST_COMPLETED)
                if get in done:
                    ev = get.result()
                    released += 1
                    yield _sse("sentence", ev)
                    continue
                get.cancel()
                if _task in done:
                    break
                if time.monotonic() - _t0 > _CHAT_STREAM_WALL_CLOCK_SECONDS:
                    _task.cancel()
                    yield _sse("error", {"type": "error", "code": "stream_timeout",
                                         "message": "the turn exceeded the stream ceiling",
                                         "sentences_released": released})
                    return
                yield _sse("progress", {"type": "progress",
                                        "elapsed_seconds": int(time.monotonic() - _t0)})
            # Drain what the tail released in its last moments.
            while not queue.empty():
                released += 1
                yield _sse("sentence", queue.get_nowait())
            _resp = _task.result()
            body_out = _json.loads(bytes(_resp.body))
            res = rc.close()
            stale = _spoken_prefix_stale(body_out.get("text"), rc.locale, res.released)
            body_out["stream"] = {
                "sentences_released": released,
                "held_sentence": (None if stale or res.held is None else
                                  {"index": released, "locale": rc.locale, "text": res.held}),
                "spoken_prefix_stale": stale,
                "buffered": res.buffered_reason,
            }
            if stale:
                logger.warning("n400_stream_spoken_prefix_stale turn_id=%s released=%d",
                               rc.turn_id, released)
            yield _sse("envelope", body_out)
        except HTTPException as e:
            _detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
            yield _sse("error", {"type": "error", "http_status": e.status_code,
                                 "code": _detail.get("code", "provider_error"),
                                 "message": _detail.get("message", "the turn failed"),
                                 "sentences_released": released})
        except Exception:
            logger.exception("n400 sentence stream: turn failed")
            yield _sse("error", {"type": "error", "code": "provider_error",
                                 "message": "the turn failed",
                                 "sentences_released": released})

    return StreamingResponse(_events(), media_type="text/event-stream")


def _spoken_prefix_stale(text: str | None, locale: str, released: list[str]) -> bool:
    """True when sentences were released and the final reply does not begin
    with them, which can only mean a retry in the tail replaced the reply."""
    if not released:
        return False
    import json as _json
    try:
        obj = _json.loads(text or "")
    except (TypeError, ValueError):
        return True
    reply = obj.get("reply") if isinstance(obj, dict) else None
    if isinstance(reply, dict):
        reply = reply.get(locale)
    if not isinstance(reply, str):
        return True
    norm = lambda t: " ".join(t.split())
    return not norm(reply).startswith(norm(" ".join(released)))


async def _handle_stream(
    body, request, user, db, provider_router, usage_tracker,
    pricing, tier, feature_hooks, hook_results,
    monthly_used, overage_balance, effective_limit,
    search_state: dict | None = None,
    upsell_line: str | None = None,
    teaser_state: dict | None = None,
    output_locale: str | None = None,
):
    """SSE streaming path for interactive chat queries.

    Streams text deltas as they arrive from the provider. Cost recording,
    usage logging, and after_llm hooks run after the stream completes.

    `search_state` (when non-None) is the gate's pre-LLM payload: counter,
    cap, optional CTA. It's emitted in the final `done` SSE event with
    `was_used` filled in from the streamed response's usage.

    Note: The generator opens its own DB connection because FastAPI's
    request-scoped Depends(get_db) closes before the generator finishes.
    """
    from app.database import get_db as _get_db
    # App identity (X-App-ID) for the per-app analytics tag on usage_log.
    # Captured by the nested event_stream() closure below.
    app_id = getattr(request.state, "app_id", "unknown")
    # Pre-compute allocation headers (sent before any body chunks)
    headers = {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",  # Disable nginx buffering
    }
    if effective_limit != -1:
        percent = min(100, monthly_used / effective_limit * 100)
        headers["X-Allocation-Percent"] = f"{percent:.1f}"
        if percent >= 80:
            headers["X-Allocation-Warning"] = "true"
        headers["X-Monthly-Used"] = f"{monthly_used:.4f}"
        headers["X-Monthly-Limit"] = f"{effective_limit:.2f}"

    # Feature hook headers
    for feature_name, hook in feature_hooks.items():
        if feature_name in hook_results:
            state = entitlement_state(
                request.app.state.remote_configs, user.effective_tier,
                feature_name, _app(request))
            for k, v in hook.response_headers(hook_results[feature_name], state).items():
                headers[k] = v

    start = time.monotonic()
    _turn_id = (body.turn_id or "").strip() or None

    def _detach(coro) -> asyncio.Task:
        """Run `coro` on a task that outlives this request. Held in a module
        set so the event loop keeps a strong reference until it finishes."""
        task = asyncio.ensure_future(coro)
        _STREAM_BOOKKEEPING.add(task)
        task.add_done_callback(_STREAM_BOOKKEEPING.discard)
        return task

    async def _log_row(response, elapsed_ms, *, status):
        try:
            async for _db in _get_db():
                await usage_tracker.log_usage(
                    _db, user.id, body, response, elapsed_ms, status=status, app_id=app_id)
        except Exception:  # noqa: BLE001 (a log row must not raise into a dead request)
            logger.exception("stream_usage_row_failed status=%s", status)

    async def _record_completed(final_response, request_cost, searches_performed,
                                elapsed_ms, ttft_ms):
        """Meter, log, count searches and run after_llm for a stream whose
        provider call completed. Owns its connection."""
        async for stream_db in _get_db():
            await usage_tracker.record_cost(stream_db, user.id, request_cost, tier,
                                            user=user, app_id=app_id)
            await usage_tracker.log_usage(
                stream_db, user.id, body, final_response, elapsed_ms,
                app_id=app_id, ttft_ms=ttft_ms,
            )

            if searches_performed > 0:
                try:
                    await stream_db.execute(
                        "UPDATE users SET searches_used = searches_used + ? WHERE id = ?",
                        (searches_performed, user.id),
                    )
                    # Mirror the non-streaming path: bump search_state.used
                    # so the SSE done event carries the post-increment count.
                    if (
                        search_state is not None
                        and search_state.get("used") is not None
                    ):
                        search_state["used"] = (
                            search_state["used"] + searches_performed
                        )
                    import uuid as _uuid
                    await stream_db.execute(
                        """INSERT INTO search_usage
                           (id, user_id, request_timestamp, meeting_id, provider,
                            model, searches_count, search_cost_usd, app_id)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            str(_uuid.uuid4()),
                            user.id,
                            datetime.now(timezone.utc).isoformat(),
                            body.get_meta("meeting_id"),
                            body.provider,
                            body.model,
                            searches_performed,
                            searches_performed * 0.01,
                            app_id if app_id != "unknown" else None,
                        ),
                    )
                    await stream_db.commit()
                except Exception as e:
                    logger.warning(
                        "stream search_usage tracking failed for user %s: %s — "
                        "search ran, counter not incremented (fail-open)",
                        user.id, e,
                    )

            for feature_name, hook in feature_hooks.items():
                state = entitlement_state(
                request.app.state.remote_configs, user.effective_tier,
                feature_name, _app(request))
                if feature_name in hook_results:
                    await hook.after_llm(user, body, final_response, hook_results[feature_name], state, app_id=app_id)

    async def _complete_turn(final_response, request_cost, searches_performed,
                             elapsed_ms, ttft_ms):
        """Bookkeeping for a billed stream, then the turn's terminal row.

        The turn is finished even if the bookkeeping raises: the provider
        call happened either way, and a stuck id would answer
        `turn_in_progress` for 240s. The stored body is the JSON path's
        shape (the ChatResponse fields, raw request and response removed,
        exactly as the JSON path pops them), which is what a replay returns.
        """
        try:
            await _record_completed(final_response, request_cost,
                                    searches_performed, elapsed_ms, ttft_ms)
        finally:
            if _turn_id:
                from app.services import chat_turns as _ct
                try:
                    _body = _turn_body(final_response)
                    async for _turn_db in _get_db():
                        await _ct.finish(_turn_db, user_id=user.id, app_id=app_id,
                                         turn_id=_turn_id, status="done", body=_body)
                except Exception:  # noqa: BLE001 (never leave the id in flight)
                    logger.exception("stream_turn_finish_failed turn_id=%s", _turn_id)
                    _ct.abandon(user.id, _turn_id)

    # The done event's extras a replay must carry too, under the JSON
    # path's own key names (SS reads them in its JSON branch).
    _REPLAY_EXTRAS = ("native_action", "search_state", "feature_state",
                      "output_language")

    def _turn_body(final_response, done_data=None, upsell=None):
        """The stored body for a finished streamed turn: the JSON path's
        shape. ChatResponse fields with the raw request and response removed
        (exactly as the JSON path pops them), plus, once they exist, the done
        event's extras and the upsell line appended to the text the way the
        JSON path appends it."""
        body_ = (final_response.model_dump(mode="json")
                 if final_response is not None else {})
        body_.pop("raw_request_json", None)
        body_.pop("raw_response_json", None)
        from app.services.ai_tier import tier_to_ai_tier
        body_["ai_tier"] = body_.get("ai_tier") or tier_to_ai_tier(user.effective_tier)
        for k in _REPLAY_EXTRAS:
            if done_data and done_data.get(k) is not None:
                body_[k] = done_data[k]
        if upsell and body_.get("text"):
            body_["text"] = body_["text"] + "\n\n" + upsell
        return body_

    async def _store_extras(final_response, done_data, upsell):
        """Rewrite the finished turn's body with the done event's extras.
        Best effort: the turn already replays the answer without them."""
        try:
            from app.services import chat_turns as _ct
            async for _turn_db in _get_db():
                await _ct.replace_body(_turn_db, user_id=user.id, turn_id=_turn_id,
                                       body=_turn_body(final_response, done_data, upsell))
        except Exception:  # noqa: BLE001
            logger.exception("stream_turn_extras_failed turn_id=%s", _turn_id)

    def _price(final_response):
        """(request_cost, searches_performed) for a completed stream, and
        final_response.cost filled in, as the JSON path does."""
        # Post-stream: cost calculation, recording, logging, hooks.
        request_cost = 0.0
        if final_response and pricing.is_loaded:
            cost = pricing.calculate_cost(
                provider=body.provider,
                model=body.model,
                usage=final_response.usage,
                input_tokens=final_response.input_tokens,
                output_tokens=final_response.output_tokens,
            )
            final_response.cost = cost
            request_cost = cost.get("total_cost", 0.0)

        # Mirror the non-streaming path: count search invocations from
        # usage, increment the per-user counter, write an audit row.
        # Fail-open on DB errors (search ran; user gets it free this turn).
        try:
            searches_performed = int(
                (final_response.usage if final_response else {} or {}).get(
                    "web_search_requests"
                ) or 0
            )
        except (TypeError, ValueError):
            searches_performed = 0
        return request_cost, searches_performed

    async def event_stream():
        final_response = None
        # Time to first token, measured by the adapter and carried on the
        # done event. None until that event arrives, and None on the
        # error and timeout rows below even when a token was seen, because
        # those rows never receive the done event and the aggregates read
        # success rows only.
        ttft_ms = None
        from app.services.anthropic_or_fallback import route_stream_with_fallback
        # Tracked across the heartbeat loop so it can be cancelled on any
        # exit path (see the finally below).
        pending = None
        try:
            async with asyncio.timeout(_CHAT_STREAM_WALL_CLOCK_SECONDS):
                # Consume the upstream iterator one event at a time via a
                # tracked task instead of `async for`, so a silent gap can
                # emit a heartbeat WITHOUT cancelling the in-flight read.
                # asyncio.wait (unlike wait_for) does not cancel the pending
                # task when its own timeout elapses — that's what makes this
                # safe to run against an async generator.
                agen = route_stream_with_fallback(
                    provider_router, body, db, request.app.state.settings,
                ).__aiter__()
                phase = "waiting"  # pre-first-token; flips to "generating"
                pending = asyncio.ensure_future(agen.__anext__())
                while True:
                    done_set, _ = await asyncio.wait(
                        {pending}, timeout=_STREAM_HEARTBEAT_SECONDS
                    )
                    if not done_set:
                        # No event within the heartbeat window — emit a
                        # liveness/phase ping; the read keeps running. Phase
                        # only, no fabricated fraction.
                        elapsed_ms = int((time.monotonic() - start) * 1000)
                        hb = json.dumps({
                            "type": "progress",
                            "phase": phase,
                            "elapsed_ms": elapsed_ms,
                        })
                        yield f"data: {hb}\n\n"
                        continue
                    try:
                        event = pending.result()
                    except StopAsyncIteration:
                        break
                    pending = asyncio.ensure_future(agen.__anext__())
                    if event.get("done"):
                        final_response = event.get("response")
                        ttft_ms = event.get("ttft_ms")
                    else:
                        if phase == "waiting":
                            phase = "generating"
                        # Yield text delta as SSE
                        sse_data = json.dumps({"type": "text", "text": event["text"]})
                        yield f"data: {sse_data}\n\n"

        except asyncio.TimeoutError:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            async for err_db in _get_db():
                await usage_tracker.log_usage(
                    err_db, user.id, body, None, elapsed_ms, status="timeout", app_id=app_id
                )
            timeout_data = json.dumps({
                "type": "error",
                "code": "stream_timeout",
                "message": f"Stream exceeded {_CHAT_STREAM_WALL_CLOCK_SECONDS}s cap.",
            })
            yield f"data: {timeout_data}\n\n"
            return

        except HTTPException as exc:
            # Surface enough detail for iOS to show a useful message.
            # Without this, the SSE event was just `{"type":"error","text":"Provider error"}`
            # which iOS rendered as the unhelpful "Stream error: stream_error".
            elapsed_ms = int((time.monotonic() - start) * 1000)
            async for err_db in _get_db():
                await usage_tracker.log_usage(
                    err_db, user.id, body, None, elapsed_ms, status="error", app_id=app_id
                )

            detail = exc.detail
            if isinstance(detail, dict):
                msg = detail.get("message") or detail.get("detail") or "Provider error"
                code = detail.get("code") or f"upstream_{exc.status_code}"
            elif isinstance(detail, str) and detail:
                msg = detail
                code = f"upstream_{exc.status_code}"
            else:
                msg = "Provider error"
                code = f"upstream_{exc.status_code}"

            logger.warning(
                "stream_provider_error status=%s code=%s msg=%s",
                exc.status_code, code, str(msg)[:200],
            )

            _err_event = {
                "type": "error",
                "code": code,
                "http_status": exc.status_code,
                "text": msg,
            }
            from app.services.anthropic_or_fallback import provider_refused
            if provider_refused(exc):
                # Additive. The provider refused the request itself, so a
                # resend gets the same refusal; tell the client not to
                # offer a retry. Absent on every other error, as before.
                _err_event["retryable"] = False
            error_data = json.dumps(_err_event)
            yield f"data: {error_data}\n\n"
            return

        except Exception as exc:  # noqa: BLE001 — defense-in-depth for unexpected failures
            elapsed_ms = int((time.monotonic() - start) * 1000)
            async for err_db in _get_db():
                await usage_tracker.log_usage(
                    err_db, user.id, body, None, elapsed_ms, status="error", app_id=app_id
                )
            logger.exception("stream_unexpected_error")
            error_data = json.dumps({
                "type": "error",
                "code": "internal_error",
                "text": "Something went wrong on our side. Try again.",
            })
            yield f"data: {error_data}\n\n"
            return

        except (asyncio.CancelledError, GeneratorExit):
            # The client went away mid-stream. Starlette cancels this
            # generator (or closes it), and nothing below ran: no usage row,
            # so the call was invisible on every dashboard though the
            # provider had billed its input. Record that it happened, on a
            # task of its own, because any await here would be cancelled
            # too. No cost: the adapter never reached its done event, so
            # there is no usage to price, and a guessed number would sit
            # beside real ones with nothing to tell them apart.
            _elapsed = int((time.monotonic() - start) * 1000)
            logger.info("stream_client_disconnect user=%s elapsed_ms=%d billed=%s",
                        user.id, _elapsed, final_response is not None)
            if final_response is not None:
                # The done event was already in hand (the cancel landed
                # between it and the bookkeeping below): the call was billed
                # and priced, so record it and finish the turn exactly as
                # the normal road does.
                _rc, _sp = _price(final_response)
                _detach(_complete_turn(final_response, _rc, _sp, _elapsed, ttft_ms))
            else:
                _detach(_log_row(None, _elapsed, status="client_disconnect"))
            raise

        finally:
            # Cancel any in-flight upstream read so an abandoned stream
            # (wall-clock timeout, provider error, or client disconnect)
            # doesn't leak the task or hold the upstream connection open.
            if pending is not None and not pending.done():
                pending.cancel()
            # The upstream call is over on every road out of here, so the
            # turn id is no longer in flight. The route wrapper deliberately
            # leaves a StreamingResponse's id alone ("its turn is still
            # running"), and before this nothing released it afterwards:
            # every streamed turn sent with a turn_id read `in_progress`
            # until the 240s leak valve, so a retry after a stream error was
            # answered `turn_in_progress` for four minutes.
            #
            # Released here ONLY when the stream never reached the
            # provider's done event (`final_response` still None: error,
            # timeout, disconnect mid-stream):
            # nothing we can price was billed, so a resend runs fresh, the
            # same conservative rule _run_turn_tracked applies. A completed
            # stream is FINISHED below instead, with its answer stored, so a
            # resend replays it rather than paying for a second call (QA on
            # #1282: abandoning here re-billed every same-id resend).
            if _turn_id and final_response is None:
                from app.services import chat_turns as _ct
                _ct.abandon(user.id, _turn_id)

        elapsed_ms = int((time.monotonic() - start) * 1000)
        request_cost, searches_performed = _price(final_response)

        # Fill in was_used so iOS can branch on whether search actually
        # ran for this stream (independent of CTA presence).
        if search_state is not None:
            search_state["was_used"] = searches_performed > 0

        # The provider has answered and billed. Everything that records that
        # runs on a task of its own: a client that disconnects now (it has
        # the whole text, and nothing makes it wait for `done`) cancels this
        # generator, and before this the cancel landed inside these awaits,
        # so a delivered answer could leave no usage row and no charge.
        # The shield lets this generator be cancelled while the task runs on.
        await asyncio.shield(_detach(_complete_turn(
            final_response, request_cost, searches_performed, elapsed_ms, ttft_ms)))

        if upsell_line:
            # Below-tier upsell rides the stream as a synthetic LAST text
            # delta, same event shape the client already concatenates. It
            # follows the answer because it is a teaser about the file,
            # and a teaser in front of the content is just a paywall.
            yield "data: " + json.dumps(
                {"type": "text", "text": "\n\n" + upsell_line}) + "\n\n"

        from app.services.ai_tier import tier_to_ai_tier

        # Final event with metadata (tokens, cost, allocation, search).
        # search_state is included so streaming Meeting Chat queries get
        # the same CTA + counter signal as the JSON path — without it,
        # an iOS streaming consumer would silently miss soft/hard-cap
        # CTAs on the very paths SS wired the inline pill into.
        done_data = {
            "type": "done",
            "input_tokens": final_response.input_tokens if final_response else None,
            "output_tokens": final_response.output_tokens if final_response else None,
            "cost": final_response.cost if final_response else None,
            "usage": final_response.usage if final_response else None,
            "ai_tier": tier_to_ai_tier(user.effective_tier),
            # Same contract as the JSON body: the directed language or None.
            "output_language": output_language_subtag(output_locale),
        }
        # Why the model stopped, normalised to one word (TR ask, 2026-08-07).
        # It was already on the wire inside `usage.finish_reason`, but the
        # three provider vocabularies disagree, so a client branching on it
        # had to know that "max_tokens", "MAX_TOKENS" and "length" are the
        # same event, and would silently stop working the day we route a
        # model through a fourth. Absent when the provider gave none, which
        # means "we do not know" and never "it completed".
        from app.services.stop_reason import audit_missing, normalise_stop_reason
        _stop_usage = final_response.usage if final_response else None
        _stop = normalise_stop_reason(_stop_usage)
        if _stop:
            done_data["stop_reason"] = _stop
        elif final_response is not None:
            # A completed call with no finish reason: the client is back on
            # a shape heuristic without being told. TR asked us to make a
            # new provider announce itself here rather than there.
            audit_missing(_stop_usage, provider=body.provider, model=body.model,
                          call_type=body.get_meta("call_type"))
        if search_state is not None:
            done_data["search_state"] = search_state
        if teaser_state is not None:
            # Streaming surfaces get the teaser here — same envelope shape
            # the JSON path serves as feature_state (add-only on done).
            done_data["feature_state"] = teaser_state
        # Native action block on the streaming done event — same additive
        # contract as the JSON path (SS request 2026-07-19). Extraction
        # runs after the text finished streaming, so it only delays the
        # done event, never the visible answer.
        if final_response and final_response.text:
            from app.services.native_actions import maybe_extract_native_action

            async def _meter_native(creq, cresp, cms):
                # Its own connection. `stream_db` belongs to the bookkeeping
                # loop above and is CLOSED by the time this runs (get_db
                # exits its `async with` when that loop ends), so metering
                # on it raised "no active connection": the extractor call
                # went unrecorded and, because the raise lands inside
                # maybe_extract_native_action's fail-open, the block was
                # dropped from every streamed done event.
                async for _native_db in _get_db():
                    await usage_tracker.record_and_log(
                        _native_db, user=user, tier=tier, app_id=app_id,
                        request=creq, response=cresp, elapsed_ms=cms,
                        pricing=pricing)

            _native_action = await maybe_extract_native_action(
                provider_router, request.app.state.remote_configs,
                prompt_mode=body.get_meta("prompt_mode"),
                question=body.user_content or "",
                answer_text=final_response.text,
                on_subcall=_meter_native,
            )
            if _native_action:
                done_data["native_action"] = _native_action
        if effective_limit != -1:
            new_used = monthly_used + request_cost
            done_data["allocation_percent"] = min(100, new_used / effective_limit * 100)
        if _turn_id and final_response is not None:
            # The turn row was written when the provider finished; now that
            # the extras exist, the replay gets them too (action chip,
            # search CTA). Shielded like the bookkeeping, so a client that
            # leaves right here still gets the fuller replay.
            await asyncio.shield(_detach(_store_extras(
                final_response, done_data, upsell_line)))
        yield f"data: {json.dumps(done_data)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers=headers,
    )


@router.get("/chat/turns/{turn_id}")
async def lookup_chat_turn(
    turn_id: str,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Recover a chat turn whose answer never reached the client.

    Owner-only. `in_progress` carries observed elapsed seconds and no
    prediction, because we hold no honest estimate for a chat turn.

    Never-existed, expired, not-yours and lost-to-restart are ONE
    indistinguishable 404, matching /v1/generations, because the client's
    answer to all four is identical: resend the turn in full. It is also the
    cheap case, since a turn we have no record of never reached an upstream
    call and so was never billed.
    """
    from app.services import chat_turns
    running = chat_turns.running_info(user.id, turn_id)
    if running is not None:
        return JSONResponse(running, headers={"Cache-Control": "private, no-store"})
    stored = await chat_turns.lookup_terminal(db, user.id, turn_id)
    if stored is not None:
        return JSONResponse(stored, headers={"Cache-Control": "private, no-store"})
    raise HTTPException(status_code=404, detail="not found")
