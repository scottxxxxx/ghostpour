"""The report reads the summary, analysis and live queries a meeting produced.

Prod 2026-12-09, meeting 0042B2E6: four AutoSummaries on Sonnet 5 each
opened with a `thinking` block, the assembler read only content[0], and the
report prompt said "(No summary available)". The one live query was listed
with question "Ask", the mode name, instead of what was asked.
"""
from __future__ import annotations

import asyncio
import json

import aiosqlite

from app.services.meeting_report import gather_meeting_data

MID, UID = "M-0042", "u1"


def _resp(*blocks):
    return json.dumps({"content": list(blocks)})


async def _gather(rows):
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.execute("CREATE TABLE meeting_transcripts (meeting_id, user_id, transcript, project, created_at)")
    await db.execute("CREATE TABLE usage_log (meeting_id, user_id, status, call_type, prompt_mode, request_timestamp, metadata)")
    for i, (ct, mode, meta) in enumerate(rows):
        await db.execute("INSERT INTO usage_log VALUES (?,?,?,?,?,?,?)",
                         (MID, UID, "success", ct, mode, f"2026-12-09T19:0{i}:00", json.dumps(meta)))
    out = await gather_meeting_data(db, UID, MID)
    await db.close()
    return out


def test_a_summary_that_opens_with_thinking_still_reaches_the_report():
    d = asyncio.run(_gather([
        ("summary", "AutoSummary", {"raw_response": _resp(
            {"type": "thinking", "thinking": "plan"},
            {"type": "text", "text": "New users and pilot: Rhonda."})}),
    ]))
    assert d["summary"] == "New users and pilot: Rhonda."


def test_the_latest_summary_wins_and_plain_first_text_still_works():
    d = asyncio.run(_gather([
        ("summary", "AutoSummary", {"raw_response": _resp({"type": "text", "text": "old"})}),
        ("summary", "AutoSummary", {"raw_response": _resp(
            {"type": "thinking", "thinking": "x"}, {"type": "text", "text": "new"})}),
    ]))
    assert d["summary"] == "new"


def test_a_live_query_carries_what_was_asked_not_the_mode_name():
    req = {"messages": [{"role": "user", "content":
           "Transcript:\n[Scott] lots of talk\n\nWho was the Greek reference  who was pushing a rock perpetually up a hill"}]}
    d = asyncio.run(_gather([
        ("query", "Ask", {"raw_request": json.dumps(req), "raw_response": _resp(
            {"type": "thinking", "thinking": "x"}, {"type": "text", "text": "Sisyphus."})}),
    ]))
    q = d["queries"][0]
    assert q["question"] == "Who was the Greek reference who was pushing a rock perpetually up a hill"
    assert q["response"].startswith("Sisyphus")


def test_a_query_whose_last_paragraph_is_not_a_question_falls_back_to_the_mode():
    req = {"messages": [{"role": "user", "content": "x " * 400}]}
    d = asyncio.run(_gather([
        ("query", "Ask", {"raw_request": json.dumps(req), "raw_response": _resp({"type": "text", "text": "a"})}),
    ]))
    assert d["queries"][0]["question"] == "Ask"
