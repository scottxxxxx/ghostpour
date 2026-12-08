"""Anthropic-direct call wrapper with OpenRouter fallback.

When a request targeted at the `anthropic` provider fails (auth, rate
limit, 5xx, timeout, network), retry the same model through OpenRouter
so user-facing calls stay unblocked while we investigate. Every
fallback fires an operator email via the existing alerting infra
under category `anthropic_fallback_to_or`.

Fallback is only triggered on conditions where OR could plausibly
succeed:
- 401/403 (our Anthropic key is bad → OR has a different key)
- 429 (Anthropic rate limited us → OR may have headroom)
- 5xx (Anthropic infra blip → OR routes via a different path)
- Network / timeout (likewise)

NOT triggered on:
- 400 / 422 (request shape problem; OR wouldn't fix it)
- Any explicit Anthropic-side rejection that's about content/policy

Why route through OR even for a 401? Because the goal is "user query
keeps working while operator investigates," not "hide the auth issue."
The alert email lights up immediately; the user just doesn't notice.

Streaming considerations: the fallback only kicks in BEFORE any
tokens have flowed downstream. Once the SSE stream has started, we
can't reset and reissue without surfacing the failure. The wrapper
catches initial-connection errors only on the streaming path.
"""

from __future__ import annotations

import logging
from typing import AsyncIterator

import httpx
from fastapi import HTTPException

from app.config import Settings
from app.models.chat import ChatRequest, ChatResponse
from app.services import key_scope

logger = logging.getLogger("ghostpour.anthropic_or_fallback")


# Anthropic native model id → OpenRouter model id.
# OR uses dotted versions and a vendor prefix. Add entries as new
# Anthropic models go into production routing.
_OR_MODEL_TRANSLATION: dict[str, str] = {
    "claude-haiku-4-5-20251001": "anthropic/claude-haiku-4.5",
    "claude-sonnet-4-6": "anthropic/claude-sonnet-4.6",
    "claude-opus-4-7": "anthropic/claude-opus-4.7",
    # 2026-09-29: every SS route moved to Sonnet 5 on 09-28 (#1041, #1044)
    # with no entry here, so the fallback was silently OFF for all of them.
    # The org spend cap then returned a 400 for every call and nothing
    # failed over. A test now holds every Anthropic model in model-routing
    # to an entry here.
    "claude-sonnet-5": "anthropic/claude-sonnet-5",
    "claude-sonnet-5-5": "anthropic/claude-sonnet-5.5",
    "claude-opus-5": "anthropic/claude-opus-5",
    "claude-opus-5-5": "anthropic/claude-opus-5.5",
    "claude-opus-4-8": "anthropic/claude-opus-4.8",
    "claude-fable-5-1": "anthropic/claude-fable-5.1",
}


def fallback_targets() -> frozenset[str]:
    """The OpenRouter ids the fallback may route to (server-chosen)."""
    return frozenset(_OR_MODEL_TRANSLATION.values())


def translate_to_or_model_id(anthropic_model: str) -> str | None:
    """Look up the OR-compatible model id for a native Anthropic id.
    Returns None when we don't have a mapping — caller should NOT
    attempt fallback in that case (no point routing to OR if we don't
    know which OR model name to use)."""
    return _OR_MODEL_TRANSLATION.get(anthropic_model)


# Provider statuses in the 4xx range that are about US (our key, our quota,
# a slow socket), not about the request, so OpenRouter may well succeed.
_RECOVERABLE_PROVIDER_4XX = frozenset({401, 402, 403, 408, 429})


def provider_refused(exc: Exception) -> bool:
    """True when Anthropic refused the REQUEST itself (prompt too long, bad
    shape, unknown model): sending it again, here or through OpenRouter,
    gets the same answer.

    The adapters wrap every non-200 as a 502 and put Anthropic's own status
    in `detail.details.status_code`, so the wrapper's status alone cannot
    tell a refusal from an outage; this reads the provider's.

    The 2026-09-29 spend cap is the exception that has to stay recoverable:
    it arrives as a 400 ("You have reached your specified API usage
    limits"), and failing over is exactly what that outage needed. It is
    matched by the same text the provider health check alerts on.
    """
    if not isinstance(exc, HTTPException) or not isinstance(exc.detail, dict):
        return False
    # Anthropic's errors only. Other adapters put their provider's status in
    # the same field, and their 4xx do not mean the same thing: Gemini
    # answers a bad API key with 400 INVALID_ARGUMENT, so classifying it
    # here would tell clients a GP-side key outage is not retryable (QA,
    # 2026-12-08). The Anthropic adapter's messages, and only its, start
    # with "anthropic" ("anthropic: ..." and "anthropic stream: ...").
    if not str(exc.detail.get("message") or "").startswith("anthropic"):
        return False
    upstream = (exc.detail.get("details") or {}).get("status_code")
    if not isinstance(upstream, int) or not 400 <= upstream < 500:
        return False
    if upstream in _RECOVERABLE_PROVIDER_4XX:
        return False
    from app.services.provider_health import _BUDGET_TEXT
    if _BUDGET_TEXT.search(str(exc.detail.get("message") or "")):
        return False
    return True


def _should_fallback(exc: Exception) -> bool:
    """Decide whether this exception is the kind OR could plausibly
    recover from. Keep narrow so we don't paper over real bugs."""
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
        return True
    if provider_refused(exc):
        # A refused request fails the same way at OpenRouter, so falling
        # back only doubled the latency and paged the operator for a
        # prompt problem (QA, 2026-12-08).
        return False
    if isinstance(exc, HTTPException):
        code = exc.status_code
        # Auth: OR has its own key → may succeed.
        # Rate limit: independent quota → may succeed.
        # 5xx: infrastructure flap → likely succeeds elsewhere.
        return code in (401, 403, 429) or 500 <= code < 600
    return False


async def _alert_on_fallback(
    db,
    settings: Settings,
    *,
    original_model: str,
    or_model: str,
    failure: Exception,
) -> None:
    """Fire an operator email so the underlying Anthropic issue gets
    investigated. Dedupe by subject so a sustained outage emails once
    per 30 minutes, not once per request."""
    try:
        from app.services.alerting import report_incident
        if db is None:
            # Callers outside a request (titles, cleanup, classifiers) have no
            # connection; the alert must not be lost for that.
            import aiosqlite
            path = settings.database_url.replace("sqlite+aiosqlite:///", "")
            async with aiosqlite.connect(path) as own:
                own.row_factory = aiosqlite.Row
                return await _alert_on_fallback(own, settings, original_model=original_model,
                                                or_model=or_model, failure=failure)
        await report_incident(
            db,
            category="anthropic_fallback_to_or",
            subject=f"anthropic_call_failed_{type(failure).__name__}",
            details={
                "original_provider": "anthropic",
                "original_model": original_model,
                "fallback_provider": "openrouter",
                "fallback_model": or_model,
                "failure_type": type(failure).__name__,
                "failure_message": str(failure)[:500],
            },
            from_addr=settings.alert_email_from,
        )
    except Exception as e:
        # Alerting failure must not break the user-facing fallback.
        logger.warning("anthropic fallback alert dispatch failed: %s", e)


async def _or_request(request: ChatRequest, or_model: str) -> ChatRequest:
    """Clone a request to retarget OpenRouter with the translated id.
    Passthrough documents are flattened to extracted text first — the OR
    adapters don't render document blocks, so leaving them on the request
    would silently drop the attachment's content from the fallback answer."""
    from app.services.documents import flatten_documents_for_or

    flattened = await flatten_documents_for_or(request)
    updates = {"provider": "openrouter", "model": or_model}
    if flattened.reference_text:
        # OR adapters render user_content only — fold the reference part in
        # so the fallback answer still sees the chips' content
        updates["user_content"] = (flattened.reference_text + "\n\n"
                                   + flattened.user_content)
        updates["reference_text"] = None
    return flattened.model_copy(update=updates)


async def route_with_fallback(
    provider_router,
    request: ChatRequest,
    db=None,
    settings: Settings | None = None,
) -> ChatResponse:
    """Non-streaming wrapper around `provider_router.route()`. EVERY model
    call goes through this or its streaming twin (Scott, 2026-09-29: "if we
    cannot reach anthropic or do not have tokens, we should fall back to
    open router"); tests/test_spend_cap_outage.py fails on a direct call.
    `db` and `settings` are optional for callers outside a request."""
    if settings is None:
        from app.config import get_settings
        settings = get_settings()
    if request.provider != "anthropic" or key_scope.using_test_key():
        # A harness request never falls back: OpenRouter is production's
        # account, so a fallback would move test spend past the test key's
        # cap (key_scope) instead of stopping at it.
        return await provider_router.route(request)
    if request.generation:
        # Generation turns never fall back: OR can't arm the sandbox, so a
        # fallback silently converts "make me a file" into a text answer —
        # and a timed-out Anthropic leg may have completed and billed with
        # nobody collecting the artifact. Fail honestly; the client's
        # confirm-button retry is the recovery.
        return await provider_router.route(request)

    or_model = translate_to_or_model_id(request.model)
    if or_model is None:
        # No mapping → no fallback. Let the original call raise normally.
        return await provider_router.route(request)

    try:
        return await provider_router.route(request)
    except Exception as exc:
        if not _should_fallback(exc):
            raise
        logger.warning(
            "anthropic call failed (%s), falling back to OR model=%s",
            type(exc).__name__, or_model,
        )
        await _alert_on_fallback(
            db, settings,
            original_model=request.model, or_model=or_model, failure=exc,
        )
        return await provider_router.route(await _or_request(request, or_model))


async def route_stream_with_fallback(
    provider_router,
    request: ChatRequest,
    db=None,
    settings: Settings | None = None,
) -> AsyncIterator[dict]:
    """Streaming wrapper around `provider_router.route_stream()`. The
    fallback only kicks in on the INITIAL connection error (before any
    SSE event has flowed). `db` and `settings` are optional. Once we've sent the first event downstream,
    we're committed — a mid-stream failure surfaces as a stream error.

    Implementation: peek the first event, if the upstream raises before
    yielding anything, fall back. Otherwise pass through."""
    if settings is None:
        from app.config import get_settings
        settings = get_settings()
    if request.provider != "anthropic" or request.generation or key_scope.using_test_key():
        # Harness requests never fall back (see route_with_fallback).
        # Generation is never streamed today, but keep the no-fallback rule
        # symmetric with route_with_fallback if that ever changes.
        async for event in provider_router.route_stream(request):
            yield event
        return

    or_model = translate_to_or_model_id(request.model)
    if or_model is None:
        async for event in provider_router.route_stream(request):
            yield event
        return

    upstream = provider_router.route_stream(request)
    try:
        first_event = await upstream.__anext__()
    except StopAsyncIteration:
        # Empty stream from Anthropic — fall back like a normal failure.
        await _alert_on_fallback(
            db, settings,
            original_model=request.model, or_model=or_model,
            failure=RuntimeError("anthropic stream returned no events"),
        )
        async for event in provider_router.route_stream(await _or_request(request, or_model)):
            yield event
        return
    except Exception as exc:
        if not _should_fallback(exc):
            raise
        logger.warning(
            "anthropic stream init failed (%s), falling back to OR model=%s",
            type(exc).__name__, or_model,
        )
        await _alert_on_fallback(
            db, settings,
            original_model=request.model, or_model=or_model, failure=exc,
        )
        async for event in provider_router.route_stream(await _or_request(request, or_model)):
            yield event
        return

    # Anthropic stream is alive. Pass through, no fallback past this point.
    yield first_event
    async for event in upstream:
        yield event
