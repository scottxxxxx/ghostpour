"""The live summary lane gets an output floor from its model-routing row.

A new Plus user's 53-minute meeting on 2026-12-01 had two live summaries
stop on the 4,096 default with finish_reason max_tokens (request ids
f7c58f036526 and 0e9e2d5ad81e). The summary is rewritten in full every ten
minutes, so it grows with the meeting, and the model's thinking spends the
same budget. The client sends no cap, so the row raises it.
"""

from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace

import pytest

from app.models.chat import ChatRequest
from app.routers.chat import (_apply_routed_model, _apply_routed_thinking,
                              _resolve_model_routing)

ROUTING = json.loads(
    (pathlib.Path(__file__).resolve().parents[1]
     / "config/remote/model-routing.json").read_text())
SS = ROUTING["apps"]["shouldersurf"]["call_types"]
FLOOR = 12000


def _request():
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(
            remote_configs={"model-routing": ROUTING})),
        state=SimpleNamespace(app_id="shouldersurf"))


def _route(call_type, max_tokens=None, request=None, tier_name="plus"):
    request = request or _request()
    body = ChatRequest(provider="auto", model="auto", user_content="q",
                       max_tokens=max_tokens, metadata={"call_type": call_type})
    tier = SimpleNamespace(default_model="anthropic/claude-sonnet-5")
    body = _apply_routed_model(body, _resolve_model_routing(request, body, tier, tier_name))
    return request, _apply_routed_thinking(request, body)


def test_only_the_summary_row_carries_the_floor():
    assert SS["summary"]["max_tokens"] == FLOOR
    assert [k for k in SS if k != "summary" and "max_tokens" in SS[k]] == []


@pytest.mark.parametrize("tier_name", ["free", "plus", "pro", "automation"])
def test_a_summary_with_no_cap_gets_the_floor(tier_name):
    _, body = _route("summary", tier_name=tier_name)
    assert body.max_tokens == FLOOR


def test_a_smaller_client_cap_is_raised_to_the_floor():
    _, body = _route("summary", max_tokens=4096)
    assert body.max_tokens == FLOOR


def test_a_larger_client_cap_is_never_lowered():
    _, body = _route("summary", max_tokens=20000)
    assert body.max_tokens == 20000


@pytest.mark.parametrize("call_type", ["query", "report", "analysis"])
def test_other_lanes_keep_their_own_cap(call_type):
    _, body = _route(call_type)
    assert body.max_tokens is None


def test_a_re_route_to_a_row_without_a_floor_drops_it():
    request, body = _route("summary")
    assert body.max_tokens == FLOOR
    body = body.model_copy(update={"metadata": {"call_type": "report"}})
    tier = SimpleNamespace(default_model="anthropic/claude-sonnet-5")
    body = _apply_routed_thinking(request, _apply_routed_model(
        body, _resolve_model_routing(request, body, tier, "plus")))
    assert body.max_tokens is None


@pytest.mark.parametrize("call_type,prompt_mode,expected", [
    ("summary", "AutoSummary", FLOOR),
    ("query", "Emids2", None),
])
def test_the_real_chat_route_sends_the_floor(client, pro_user, call_type,
                                             prompt_mode, expected):
    """Drives /v1/chat, so a router that stopped applying the row fails here
    even though every unit above passes."""
    from unittest.mock import AsyncMock, patch
    from app.models.chat import ChatResponse
    seen = []

    async def _capture(*args, **kwargs):
        for a in list(args) + list(kwargs.values()):
            if isinstance(a, ChatRequest):
                seen.append(a)
        return ChatResponse(text="ok", input_tokens=1, output_tokens=1,
                            model="claude-sonnet-5", provider="anthropic", usage={},
                            raw_request_json="{}", raw_response_json="{}")

    with patch("app.services.anthropic_or_fallback.route_with_fallback",
               new=AsyncMock(side_effect=_capture)):
        r = client.post("/v1/chat", json={
            "provider": "auto", "model": "auto", "user_content": "transcript so far",
            "system_prompt": "You summarize a live meeting.",
            "metadata": {"call_type": call_type, "prompt_mode": prompt_mode},
        }, headers={**pro_user["headers"], "X-App-ID": "shouldersurf"})
    assert r.status_code == 200, r.text[:300]
    assert seen, "the provider call was never reached"
    assert seen[-1].max_tokens == expected
