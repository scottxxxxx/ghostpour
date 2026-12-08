"""A streamed Anthropic call that fails must fail out loud.

Two shapes reached the router as something other than what they were:

  1. An `error` event inside a 200 stream (how Anthropic reports an
     overload once the stream is open). The adapter had no branch for it,
     so the stream ended with no text and a done event: an empty answer,
     logged as a success, and no OpenRouter fallback, because the wrapper
     saw a healthy first event.
  2. A non-200 at open. The reason Anthropic gave ("prompt is too long")
     was read and thrown away; the error said only "Provider returned 400".

A stream cut before message_stop is deliberately NOT changed here: it still
ends in a done event with a null stop_reason, which
tests/test_streamed_response_is_logged.py pins as "we do not know".

Each test below names which of those it holds, and each was run against
the adapter with its fix removed (see the PR body for the sabotage log).
"""

import asyncio
import json
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException

from app.models.chat import ChatRequest
from app.services.providers.anthropic import AnthropicAdapter

_START = ('data: {"type":"message_start","message":{"id":"msg_1",'
          '"model":"claude-sonnet-4-6","usage":{"input_tokens":11}}}')
_BLOCK = ('data: {"type":"content_block_start","index":0,'
          '"content_block":{"type":"text","text":""}}')
_DELTA_END = ('data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
              '"usage":{"output_tokens":3}}')
_STOP = 'data: {"type":"message_stop"}'
_OVERLOADED = ('data: {"type":"error","error":{"type":"overloaded_error",'
               '"message":"Overloaded"}}')


def _text(t: str) -> str:
    return ('data: {"type":"content_block_delta","index":0,'
            '"delta":{"type":"text_delta","text":%s}}' % json.dumps(t))


def _adapter() -> AnthropicAdapter:
    return AnthropicAdapter(api_key="test", base_url="https://api.anthropic.com/v1/messages",
                            auth_header="x-api-key", auth_prefix="")


def _req(**kw) -> ChatRequest:
    base = dict(provider="anthropic", model="claude-sonnet-4-6",
                system_prompt="sys", user_content="hi", stream=True)
    base.update(kw)
    return ChatRequest(**base)


def _fake_lines(lines, closed: list | None = None):
    async def fake_post_stream(_self, _url, _body, _headers):
        try:
            for line in lines:
                yield line
        finally:
            if closed is not None:
                closed.append(True)
    return fake_post_stream


def _collect(lines, closed=None):
    """(events, exception) from one adapter stream over `lines`."""
    async def run():
        events = []
        with patch.object(AnthropicAdapter, "_post_stream", _fake_lines(lines, closed)):
            try:
                async for ev in _adapter().send_request_stream(_req()):
                    events.append(ev)
            except HTTPException as e:
                return events, e
        return events, None
    return asyncio.run(run())


# --- 1. error event inside a 200 stream ------------------------------------

def test_overloaded_error_before_any_text_raises_instead_of_an_empty_success():
    events, exc = _collect([_START, _OVERLOADED])
    assert exc is not None, (
        f"an overloaded_error event must raise; the stream returned {events!r}")
    assert not any(e.get("done") for e in events), "no done event may precede the error"
    assert exc.status_code == 502
    assert exc.detail["code"] == "provider_error"
    assert "overloaded_error" in exc.detail["message"]
    assert exc.detail["details"] == {"status_code": 529, "error_type": "overloaded_error"}


def test_error_after_text_keeps_the_text_already_sent_and_then_raises():
    events, exc = _collect([_START, _BLOCK, _text("Hel"), _OVERLOADED])
    assert [e["text"] for e in events] == ["Hel"]
    assert exc is not None and "overloaded_error" in exc.detail["message"]


def test_an_error_event_closes_the_upstream_connection_at_once():
    """Checked INSIDE the loop, at the moment the exception surfaces.
    asyncio.run closes every leftover async generator on its way out, so a
    check after it returns would pass whether or not the adapter closed
    anything (the first draft of this test did exactly that)."""
    closed: list = []

    async def run():
        with patch.object(AnthropicAdapter, "_post_stream",
                          _fake_lines([_START, _OVERLOADED, _text("never read")], closed)):
            try:
                async for _ in _adapter().send_request_stream(_req()):
                    pass
            except HTTPException:
                return list(closed)
        return None

    assert asyncio.run(run()) == [True], (
        "the provider stream must be closed when the adapter raises, not "
        "left to the garbage collector")


def test_an_error_event_before_text_falls_back_to_openrouter():
    """The point of raising: the fallback wrapper only acts on an exception
    before the first event, so an overload at open now reaches OpenRouter."""
    from app.services import anthropic_or_fallback as fb

    seen: list[str] = []

    async def or_stream(_req):
        yield {"type": "text", "text": "from OR", "done": False}
        yield {"type": "text", "text": "", "done": True, "response": None, "ttft_ms": None}

    class _Router:
        def route_stream(self, request):
            seen.append(request.provider)
            if request.provider == "anthropic":
                return _adapter().send_request_stream(request)
            return or_stream(request)

    async def run():
        out = []
        with patch.object(AnthropicAdapter, "_post_stream", _fake_lines([_START, _OVERLOADED])), \
                patch.object(fb, "_alert_on_fallback", new=_noop_alert):
            async for ev in fb.route_stream_with_fallback(
                    _Router(), _req(), db=None, settings=object()):
                out.append(ev)
        return out

    out = asyncio.run(run())
    assert seen == ["anthropic", "openrouter"], seen
    assert out[0]["text"] == "from OR"


async def _noop_alert(*_a, **_k):
    return None


# --- 2. non-200 at open keeps the reason -----------------------------------

def test_a_refused_stream_carries_anthropics_reason_and_status():
    async def refused(_self, _url, _body, _headers):
        req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        resp = httpx.Response(400, request=req, json={
            "type": "error",
            "error": {"type": "invalid_request_error",
                      "message": "prompt is too long: 210000 tokens > 200000 maximum"}})
        raise httpx.HTTPStatusError("Provider returned 400", request=req, response=resp)
        yield  # pragma: no cover (makes this an async generator)

    async def run():
        with patch.object(AnthropicAdapter, "_post_stream", refused):
            async for _ in _adapter().send_request_stream(_req()):
                pass

    with pytest.raises(HTTPException) as ei:
        asyncio.run(run())
    assert ei.value.status_code == 502
    assert "prompt is too long" in ei.value.detail["message"]
    assert ei.value.detail["details"] == {"status_code": 400}


# --- the healthy path is unchanged -------------------------------------------

def test_a_complete_stream_still_ends_in_one_done_event():
    events, exc = _collect([_START, _BLOCK, _text("Hi"), _DELTA_END, _STOP])
    assert exc is None
    done = [e for e in events if e.get("done")]
    assert len(done) == 1 and done[0]["response"].text == "Hi"
    assert done[0]["response"].usage["finish_reason"] == "end_turn"
