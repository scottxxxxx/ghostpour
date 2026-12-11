"""SS live Copilot asks route to Sonnet 5.5 (Scott, 2026-12-11, after his Kaya
interview: on the 15:33 design turn Sonnet 5 narrated the setup and declined
while Sonnet 5.5 answered, 0.78 s to the first token). Thinking stays off, and
on Sonnet 5.5 off is `between_tools`, because `disabled` is a 400 there."""
from __future__ import annotations

import pytest

from app.services.providers.reasoning import anthropic_thinking_block
from tests.test_query_lane_minimal_thinking import SS, _route


@pytest.mark.parametrize("tier_name", ["free", "plus", "pro", "automation"])
@pytest.mark.parametrize("call_type", ["query", "query_follow_up"])
def test_a_live_ask_routes_to_sonnet_5_5_with_thinking_off(call_type, tier_name):
    _, body = _route(call_type, "Kaya Tech", tier_name=tier_name)
    assert body.model == "claude-sonnet-5-5"
    assert body.thinking == "disabled"
    assert anthropic_thinking_block(None, body.model, disabled=True) == {"type": "between_tools"}


def test_only_the_live_rows_moved():
    assert SS["meeting_chat"]["models"]["pro"] == "anthropic/claude-sonnet-5"
    assert SS["summary"]["models"]["pro"] == "anthropic/claude-sonnet-5"
