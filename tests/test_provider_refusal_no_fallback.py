"""A request Anthropic refuses is not retried at OpenRouter (QA, 2026-12-08).

Every non-200 from an adapter is a 502 with Anthropic's own status in
`detail.details.status_code`. The fallback read only the 502, so a stream
refused with 400 "prompt is too long" went to OpenRouter (which refuses the
same prompt), doubled the wait and fired the operator alert.

Pinned: a request refusal (4xx) skips the fallback and the alert, keeps the
reason, and the SSE error says `retryable: false`. Still falling back: 5xx,
529 overload, 429, 401/403 (our key), timeouts, and the 2026-09-29 spend cap,
which is a 400 whose text names the usage limit.
"""

import asyncio
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app.models.chat import ChatRequest
from app.services import anthropic_or_fallback as fb

_SONNET = "claude-sonnet-4-6"
_HAIKU = "claude-haiku-4-5-20251001"   # the free tier's model, for the route tests


def _req(**kw) -> ChatRequest:
    base = dict(provider="anthropic", model=_SONNET, system_prompt="s",
                user_content="hi", stream=True)
    base.update(kw)
    return ChatRequest(**base)


def _refusal(status: int, message: str) -> HTTPException:
    return HTTPException(status_code=502, detail={
        "code": "provider_error", "message": f"anthropic stream: {message}",
        "details": {"status_code": status}})


class _Router:
    def __init__(self, exc):
        self.exc, self.seen = exc, []

    def route_stream(self, request):
        self.seen.append(request.provider)
        exc = self.exc

        async def gen():
            if request.provider == "anthropic":
                raise exc
            yield {"type": "text", "text": "from OR", "done": False}
            yield {"type": "text", "text": "", "done": True, "response": None}
        return gen()

    async def route(self, request):
        self.seen.append(request.provider)
        if request.provider == "anthropic":
            raise self.exc
        return "OR answer"


def _stream(exc):
    router, alerts = _Router(exc), []

    async def alert(*_a, **_k):
        alerts.append(1)

    async def run():
        out = []
        with patch.object(fb, "_alert_on_fallback", alert):
            try:
                async for ev in fb.route_stream_with_fallback(router, _req(), settings=object()):
                    out.append(ev)
            except HTTPException as e:
                return out, e
        return out, None

    out, err = asyncio.run(run())
    return router.seen, alerts, out, err


def test_a_stream_refused_as_too_long_does_not_fall_back_or_alert():
    seen, alerts, _out, err = _stream(_refusal(400, "prompt is too long: 210000 tokens"))
    assert seen == ["anthropic"], seen
    assert alerts == []
    assert err is not None and "prompt is too long" in err.detail["message"]


@pytest.mark.parametrize("status,message", [
    (400, "You have reached your specified API usage limits. You will regain access soon."),
    (400, "Your credit balance is too low to access the Anthropic API."),
    (429, "rate limited"), (401, "invalid x-api-key"), (403, "forbidden"),
    (408, "request timeout"), (500, "api_error"), (529, "overloaded_error: Overloaded"),
])
def test_recoverable_failures_still_fall_back(status, message):
    seen, alerts, out, err = _stream(_refusal(status, message))
    assert err is None, err
    assert seen == ["anthropic", "openrouter"], (status, seen)
    assert alerts == [1]
    assert out[0]["text"] == "from OR"


def test_a_bare_502_with_no_provider_status_still_falls_back():
    seen, _alerts, _out, err = _stream(HTTPException(status_code=502, detail="boom"))
    assert err is None and seen == ["anthropic", "openrouter"]


def test_the_non_streaming_call_skips_the_fallback_on_a_refusal_too():
    router = _Router(_refusal(400, "anthropic: messages: at least one message is required"))

    async def alert(*_a, **_k):
        raise AssertionError("no alert for a refused request")

    async def run():
        with patch.object(fb, "_alert_on_fallback", alert):
            return await fb.route_with_fallback(router, _req(stream=False), settings=object())

    with pytest.raises(HTTPException):
        asyncio.run(run())
    assert router.seen == ["anthropic"]


def test_the_stream_error_event_says_not_retryable_and_keeps_the_reason(
        client_with_cq, free_user):
    async def refused(_body):
        raise _refusal(400, "prompt is too long: 210000 tokens > 200000 maximum")
        yield  # pragma: no cover

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: refused(b)):
        r = client_with_cq.post("/v1/chat", headers=free_user["headers"], json={
            "provider": "anthropic", "model": _HAIKU, "system_prompt": "s",
            "user_content": "hi", "stream": True,
            "metadata": {"prompt_mode": "PostMeetingChat", "call_type": "query"}})
    assert '"type": "error"' in r.text
    assert '"retryable": false' in r.text, r.text[:400]
    assert "prompt is too long" in r.text


def test_a_5xx_stream_error_event_carries_no_retryable_field(client_with_cq, free_user):
    async def down(_body):
        raise HTTPException(status_code=502, detail={
            "code": "provider_error", "message": "anthropic stream: api_error",
            "details": {"status_code": 500}})
        yield  # pragma: no cover

    with patch("app.services.anthropic_or_fallback.translate_to_or_model_id", lambda _m: None), \
            patch("app.services.provider_router.ProviderRouter.route_stream",
                  side_effect=lambda b: down(b)):
        r = client_with_cq.post("/v1/chat", headers=free_user["headers"], json={
            "provider": "anthropic", "model": _HAIKU, "system_prompt": "s",
            "user_content": "hi", "stream": True,
            "metadata": {"prompt_mode": "PostMeetingChat", "call_type": "query"}})
    assert '"type": "error"' in r.text and "retryable" not in r.text, r.text[:400]


@pytest.mark.parametrize("message", [
    "google: API key not valid. Please pass a valid API key.",
    "openai: Incorrect API key provided",
])
def test_only_anthropic_errors_are_classified_as_refusals(message):
    exc = HTTPException(status_code=502, detail={
        "code": "provider_error", "message": message, "details": {"status_code": 400}})
    assert fb.provider_refused(exc) is False
    assert fb.provider_refused(_refusal(400, "prompt is too long")) is True
