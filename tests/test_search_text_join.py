"""Text after a web search starts on its own paragraph (SS, 2026-12-14: "I'll
check the latest forecasts.Disk drives (NAND/SSDs)..." on phone and Mac).
Anthropic sends one text block before the server_tool_use and another after
the result; the second has no leading whitespace. A citation split, by
contrast, is mid-sentence and must join exactly as sent."""
import json

from tests.test_anthropic_stream_errors import _DELTA_END, _START, _STOP, _collect, _text


def _block(kind, **extra):
    cb = {"type": kind, **extra}
    return 'data: ' + json.dumps({"type": "content_block_start", "index": 0, "content_block": cb})


def _streamed(events):
    return "".join(e["text"] for e in events if e.get("type") == "text")


def test_text_after_a_search_starts_a_new_paragraph():
    events, err = _collect([
        _START, _block("text", text=""), _text("I'll check the latest forecasts."),
        _block("server_tool_use", id="s1", name="web_search", input={}),
        _block("web_search_tool_result", tool_use_id="s1", content=[]),
        _block("text", text=""), _text("Disk drives (NAND/SSDs) are up."),
        _DELTA_END, _STOP])
    assert err is None
    assert _streamed(events) == "I'll check the latest forecasts.\n\nDisk drives (NAND/SSDs) are up."
    # full_text (what usage_log and the saved answer keep) carries the same break
    assert events[-1]["response"].text == _streamed(events)


def test_a_citation_split_joins_as_sent():
    events, err = _collect([
        _START, _block("text", text=""), _text("Prices rose "),
        _block("text", text="", citations=[]), _text("12% in Q3"),
        _block("text", text=""), _text(", analysts said."),
        _DELTA_END, _STOP])
    assert err is None
    assert _streamed(events) == "Prices rose 12% in Q3, analysts said."


def test_no_extra_break_when_the_first_text_already_ends_in_whitespace():
    events, _ = _collect([
        _START, _block("text", text=""), _text("Checking.\n\n"),
        _block("server_tool_use", id="s1", name="web_search", input={}),
        _block("web_search_tool_result", tool_use_id="s1", content=[]),
        _block("text", text=""), _text("Found it."), _DELTA_END, _STOP])
    assert _streamed(events) == "Checking.\n\nFound it."
