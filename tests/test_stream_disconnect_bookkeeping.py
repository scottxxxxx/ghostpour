"""The token stream's bookkeeping survives the client leaving, and its turn id
is released when the upstream call ends.

Three defects in `_handle_stream`, each pinned below:

  1. A client that disconnects AFTER the provider finished (it has the whole
     text; nothing makes it wait for `done`) cancelled the generator inside
     the post-stream awaits, so a delivered, billed answer could leave no
     usage row and no allowance charge.
  2. A client that disconnects MID-stream left no row at all, so abandoned
     streams were uncountable though the provider had billed their input.
  3. A streamed turn's turn_id was registered and never released: the route
     wrapper leaves a StreamingResponse's id alone, and nothing released it
     afterwards, so a same-id retry read `turn_in_progress` for up to 240s.
     The id is now released only when nothing was billed (error, timeout,
     mid-stream disconnect). A completed stream is FINISHED with its answer
     stored, so a same-id resend replays it instead of paying for a second
     call (QA on #1282 caught the first version abandoning on every road).

The disconnect is driven through the real ASGI app with the ASGI 2.3
receive/send contract uvicorn 0.34 speaks, which is what makes Starlette
cancel the generator when `http.disconnect` arrives. TestClient never sends
a disconnect, so a TestClient-only test could not see 1 or 2.
"""

import asyncio
import json
import sqlite3
import time
from unittest.mock import patch

from app.models.chat import ChatResponse

_MODEL = "claude-haiku-4-5-20251001"


def _resp(text: str) -> ChatResponse:
    return ChatResponse(text=text, input_tokens=10, output_tokens=5, model=_MODEL,
                        provider="anthropic",
                        usage={"input_tokens": 10, "output_tokens": 5,
                               "finish_reason": "end_turn"})


def _payload(turn_id: str | None = None) -> dict:
    p = {"provider": "anthropic", "model": _MODEL, "system_prompt": "s",
         "user_content": "What did Bob say?", "stream": True,
         "metadata": {"prompt_mode": "PostMeetingChat", "call_type": "query"}}
    if turn_id:
        p["turn_id"] = turn_id
    return p


def _drive_and_disconnect(client, headers: dict, payload: dict,
                          delay: float = 0.0) -> list[dict]:
    """POST through the ASGI app and send http.disconnect `delay` seconds
    after the first text frame has gone out. Runs on the TestClient's loop."""
    async def drive():
        sent: list[dict] = []
        first_text = asyncio.Event()
        state = {"requested": False}
        raw = json.dumps(payload).encode()

        async def receive():
            if not state["requested"]:
                state["requested"] = True
                return {"type": "http.request", "body": raw, "more_body": False}
            await first_text.wait()
            await asyncio.sleep(delay)
            return {"type": "http.disconnect"}

        async def send(msg):
            sent.append(msg)
            if msg["type"] == "http.response.body" and b'"type": "text"' in msg.get("body", b""):
                first_text.set()

        hdrs = [(b"content-type", b"application/json"), (b"host", b"testserver")]
        hdrs += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/v1/chat", "raw_path": b"/v1/chat", "query_string": b"",
            "root_path": "", "headers": hdrs,
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
        }
        await client.app(scope, receive, send)
        return sent

    return client.portal.call(drive)


def _rows(db_path: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT call_type, status, estimated_cost_usd FROM usage_log "
            "ORDER BY request_timestamp").fetchall()
    finally:
        conn.close()


def _monthly_used(db_path: str, user_id: str) -> float:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT monthly_used_usd FROM users WHERE id = ?",
                            (user_id,)).fetchone()[0]
    finally:
        conn.close()


def _wait_for(pred, seconds: float = 5.0):
    """Bookkeeping now runs on a detached task; give it a moment."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(0.05)
    return pred()


def test_disconnect_after_the_answer_still_meters_and_logs_it(
        client_with_cq, free_user, tmp_db_path):
    """Defect 1. The disconnect comes 0.3s after the text, by which time the
    done event has been read, and record_cost is slowed to 1.5s so the
    cancel lands inside the bookkeeping, where it used to kill it."""
    from app.services.usage_tracker import UsageTracker

    original = UsageTracker.record_cost

    async def slow_record_cost(self, *a, **k):
        await asyncio.sleep(1.5)
        return await original(self, *a, **k)

    async def fake_stream(_body):
        yield {"type": "text", "text": "Bob said ship it.", "done": False}
        yield {"type": "text", "text": "", "done": True, "response": _resp("Bob said ship it.")}

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: fake_stream(b)), \
            patch.object(UsageTracker, "record_cost", slow_record_cost):
        sent = _drive_and_disconnect(client_with_cq, free_user["headers"], _payload(),
                                     delay=0.3)
        assert any(b"Bob said ship it." in m.get("body", b"") for m in sent)
        rows = _wait_for(lambda: [r for r in _rows(tmp_db_path) if r[0] == "query"])
        used = _wait_for(lambda: _monthly_used(tmp_db_path, "test-free-user") > 0)

    assert rows == [("query", "success", 0.001)], rows
    assert used, "the delivered answer's cost never reached the allowance meter"


def _turn_status(db_path: str, turn_id: str):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT status FROM chat_turns WHERE turn_id = ?",
                           (turn_id,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_disconnect_after_the_answer_finishes_the_turn(
        client_with_cq, free_user, tmp_db_path):
    """The billed answer was delivered, so its id must replay, not re-run,
    even though the client never read `done`."""
    from app.services import chat_turns

    async def fake_stream(_body):
        yield {"type": "text", "text": "Bob said ship it.", "done": False}
        yield {"type": "text", "text": "", "done": True, "response": _resp("Bob said ship it.")}

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: fake_stream(b)):
        _drive_and_disconnect(client_with_cq, free_user["headers"],
                              _payload("turn-disc-done"), delay=0.3)
        status = _wait_for(lambda: _turn_status(tmp_db_path, "turn-disc-done"))
    assert status == "done", status
    assert chat_turns.running_info("test-free-user", "turn-disc-done") is None


def test_disconnect_mid_stream_leaves_a_client_disconnect_row(
        client_with_cq, free_user, tmp_db_path):
    """Defect 2. The upstream is still generating when the client leaves."""
    async def slow_stream(_body):
        yield {"type": "text", "text": "Bob said", "done": False}
        await asyncio.sleep(30)
        yield {"type": "text", "text": "", "done": True, "response": _resp("Bob said")}

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: slow_stream(b)):
        t0 = time.monotonic()
        _drive_and_disconnect(client_with_cq, free_user["headers"], _payload())
        elapsed = time.monotonic() - t0
        rows = _wait_for(lambda: [r for r in _rows(tmp_db_path) if r[0] == "query"])

    assert elapsed < 20, "the request should end at the disconnect, not wait out the upstream"
    assert rows == [("query", "client_disconnect", None)], rows


def test_a_disconnected_stream_releases_its_turn_id(client_with_cq, free_user):
    """Defect 3 on the disconnect road."""
    from app.services import chat_turns

    async def slow_stream(_body):
        yield {"type": "text", "text": "Bob said", "done": False}
        await asyncio.sleep(30)
        yield {"type": "text", "text": "", "done": True, "response": _resp("Bob said")}

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: slow_stream(b)):
        _drive_and_disconnect(client_with_cq, free_user["headers"], _payload("turn-disc-1"))
    assert chat_turns.running_info("test-free-user", "turn-disc-1") is None


def test_a_completed_stream_releases_its_turn_id(client_with_cq, free_user):
    """Defect 3 on the success road: the id is no longer in flight once the
    stream has ended (it is finished; the next test pins the replay)."""
    from app.services import chat_turns

    async def fake_stream(_body):
        yield {"type": "text", "text": "done", "done": False}
        yield {"type": "text", "text": "", "done": True, "response": _resp("done")}

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: fake_stream(b)):
        r = client_with_cq.post("/v1/chat", headers=free_user["headers"],
                                json=_payload("turn-ok-1"))
    assert r.status_code == 200 and '"type": "done"' in r.text
    assert chat_turns.running_info("test-free-user", "turn-ok-1") is None


def test_a_failed_stream_releases_its_turn_id_so_a_retry_runs(client_with_cq, free_user):
    """Defect 3 on the error road, the one a retry button actually meets."""
    from fastapi import HTTPException

    from app.services import chat_turns

    async def failing_stream(_body):
        raise HTTPException(status_code=502, detail={"code": "provider_error",
                                                     "message": "anthropic stream: boom"})
        yield  # pragma: no cover

    async def ok_stream(_body):
        yield {"type": "text", "text": "second try", "done": False}
        yield {"type": "text", "text": "", "done": True, "response": _resp("second try")}

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: failing_stream(b)):
        r1 = client_with_cq.post("/v1/chat", headers=free_user["headers"],
                                 json=_payload("turn-err-1"))
    assert '"type": "error"' in r1.text
    assert chat_turns.running_info("test-free-user", "turn-err-1") is None

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: ok_stream(b)):
        r2 = client_with_cq.post("/v1/chat", headers=free_user["headers"],
                                 json=_payload("turn-err-1"))
    assert "second try" in r2.text, r2.text[:300]
    assert "turn_in_progress" not in r2.text


def test_resend_of_a_completed_streamed_turn_does_not_bill_twice(
        client_with_cq, free_user, tmp_db_path):
    """qa-ux's repro for #1282, committed as found. The client lost the done
    frame and resends the SAME turn id, per the turn contract: that must cost
    a lookup, not a second provider call."""
    calls = []

    async def fake_stream(_b):
        calls.append(1)
        yield {"type": "text", "text": "answer", "done": False}
        yield {"type": "text", "text": "", "done": True, "response": _resp("answer")}

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: fake_stream(b)):
        r1 = client_with_cq.post("/v1/chat", headers=free_user["headers"],
                                 json=_payload("qa-turn-1"))
        r2 = client_with_cq.post("/v1/chat", headers=free_user["headers"],
                                 json=_payload("qa-turn-1"))
    assert '"type": "done"' in r1.text
    assert len(calls) == 1, (
        f"a resend of a finished, billed turn id ran the provider again ({len(calls)} calls)")
    rows = [r for r in _rows(tmp_db_path) if r[1] == "success"]
    assert len(rows) == 1, rows
    replay = r2.json()
    assert replay["replayed"] is True and replay["text"] == "answer", replay
    assert "raw_request_json" not in replay and "raw_response_json" not in replay


def test_a_resend_while_the_answer_is_being_recorded_is_told_in_progress(
        client_with_cq, free_user):
    """The window the replay test cannot see: between the provider's done
    event and the stored turn row, the bookkeeping runs (record_cost slowed
    to 1.5s here). A resend inside it must read `turn_in_progress`, not run
    a second billed call. The first fix released the id in the stream's
    `finally`, which runs BEFORE the bookkeeping, so this window re-billed;
    the replay test stayed green because the stored row lands afterwards."""
    from app.services.usage_tracker import UsageTracker

    original = UsageTracker.record_cost
    calls = []

    async def slow_record_cost(self, *a, **k):
        await asyncio.sleep(1.5)
        return await original(self, *a, **k)

    async def fake_stream(_b):
        calls.append(1)
        yield {"type": "text", "text": "answer", "done": False}
        yield {"type": "text", "text": "", "done": True, "response": _resp("answer")}

    def _scope(raw_headers):
        return {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1", "method": "POST", "scheme": "http",
                "path": "/v1/chat", "raw_path": b"/v1/chat", "query_string": b"",
                "root_path": "", "headers": raw_headers,
                "client": ("127.0.0.1", 50000), "server": ("testserver", 80)}

    async def drive():
        hdrs = [(b"content-type", b"application/json"), (b"host", b"testserver")]
        hdrs += [(k.lower().encode(), v.encode()) for k, v in free_user["headers"].items()]
        raw = json.dumps(_payload("turn-window-1")).encode()
        first_text = asyncio.Event()
        finished = asyncio.Event()

        def make(sent, on_text=None):
            state = {"requested": False}

            async def receive():
                if not state["requested"]:
                    state["requested"] = True
                    return {"type": "http.request", "body": raw, "more_body": False}
                await finished.wait()
                return {"type": "http.disconnect"}

            async def send(msg):
                sent.append(msg)
                if on_text and msg["type"] == "http.response.body" and b'"type": "text"' in msg.get("body", b""):
                    on_text.set()
            return receive, send

        sent1, sent2 = [], []
        r1, s1 = make(sent1, first_text)
        t1 = asyncio.ensure_future(client_with_cq.app(_scope(hdrs), r1, s1))
        await first_text.wait()
        await asyncio.sleep(0.4)                 # done event read; bookkeeping running
        r2, s2 = make(sent2)
        await client_with_cq.app(_scope(hdrs), r2, s2)
        await t1
        finished.set()
        return b"".join(m.get("body", b"") for m in sent2 if m["type"] == "http.response.body")

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: fake_stream(b)), \
            patch.object(UsageTracker, "record_cost", slow_record_cost):
        body2 = client_with_cq.portal.call(drive)

    assert len(calls) == 1, f"a resend inside the bookkeeping window ran the provider again ({len(calls)} calls)"
    assert b"turn_in_progress" in body2, body2[:300]


def test_a_replayed_stream_carries_the_done_events_extras(client, free_user, mock_provider):
    """A replayed turn must still show the action chip and the language the
    live done event carried: the stored body gets the done event's extras
    under the JSON path's key names, and never the raw request/response."""
    client.app.state.remote_configs.setdefault("client-config", {})[
        "native_actions"] = {"enabled": True, "kinds": ["reminders"]}
    canned = mock_provider.canned_response
    answer_text = "Here are your action items:\n1. Review HubSpot pipeline"
    answer = canned.model_copy(update={"text": answer_text,
                                       "raw_request_json": '{"secret": "prompt"}',
                                       "raw_response_json": '{"secret": "reply"}'})
    mock_provider.side_effect = [canned.model_copy(update={"text": json.dumps(
        {"items": [{"title": "Review HubSpot pipeline", "due": None, "owner": None}]})})]
    calls = []

    async def fake_stream(_body):
        calls.append(1)
        yield {"type": "text", "text": answer_text, "done": False}
        yield {"type": "text", "text": "", "done": True, "response": answer}

    payload = {"provider": "anthropic", "model": _MODEL, "system_prompt": "s",
               "user_content": "What are my action items?", "stream": True,
               "turn_id": "turn-extras-1",
               "metadata": {"prompt_mode": "PostMeetingChat", "call_type": "query"}}
    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: fake_stream(b)):
        r1 = client.post("/v1/chat", headers=free_user["headers"], json=payload)
        r2 = client.post("/v1/chat", headers=free_user["headers"], json=payload)

    done = [json.loads(line[len("data: "):]) for line in r1.text.split("\n")
            if line.startswith("data: ") and '"done"' in line][-1]
    assert done.get("native_action"), done
    replay = r2.json()
    assert len(calls) == 1 and replay["replayed"] is True
    assert replay["text"] == answer_text
    assert replay.get("native_action") == done["native_action"], replay
    assert "output_language" in done and replay.get("output_language") == done["output_language"]
    assert "raw_request_json" not in replay and "raw_response_json" not in replay


# --- Round 2 gap tests (2026-12-08) -------------------------------------------

def test_a_disconnect_after_the_done_event_but_before_the_bookkeeping_bills_once(
        client_with_cq, free_user, tmp_db_path):
    """The `except CancelledError` branch with the answer already in hand.

    The adapter has sent its done event but has not ended its iterator yet
    (here it hangs for 30 s after done), so the generator is still inside
    the provider loop, with `final_response` set, when the client leaves.
    That cancel must record the billed answer exactly as the normal road
    does: one success row with its cost, the allowance charged, and the turn
    FINISHED so a same-id resend replays instead of paying again."""
    calls = []

    async def done_then_hang(_b):
        calls.append(1)
        yield {"type": "text", "text": "Bob said ship it.", "done": False}
        yield {"type": "text", "text": "", "done": True, "response": _resp("Bob said ship it.")}
        await asyncio.sleep(30)

    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: done_then_hang(b)):
        t0 = time.monotonic()
        _drive_and_disconnect(client_with_cq, free_user["headers"],
                              _payload("turn-billed-cancel"), delay=0.3)
        elapsed = time.monotonic() - t0
        status = _wait_for(lambda: _turn_status(tmp_db_path, "turn-billed-cancel"))
        rows = _wait_for(lambda: [r for r in _rows(tmp_db_path) if r[0] == "query"])
        used = _wait_for(lambda: _monthly_used(tmp_db_path, "test-free-user") > 0)
        r2 = client_with_cq.post("/v1/chat", headers=free_user["headers"],
                                 json=_payload("turn-billed-cancel"))

    assert elapsed < 20, "the request should end at the disconnect"
    assert rows == [("query", "success", 0.001)], rows
    assert used, "the billed answer never reached the allowance meter"
    assert status == "done", status
    assert len(calls) == 1, f"the resend ran the provider again ({len(calls)} calls)"
    assert r2.json().get("replayed") is True


def _stream_with(client, free_user, mock_provider, turn_id, **inject):
    """Run one streamed turn with the given done-event extras injected at
    `_handle_stream`'s own arguments (the upstream logic that decides them
    is not what is under test here), then resend the same id. Returns
    (live done event, live text, replay body)."""
    import app.routers.chat as chat_mod
    real = chat_mod._handle_stream

    async def wrapped(*a, **kw):
        a = list(a)
        if "search_state" in inject:
            a[13] = inject["search_state"]            # positional: search_state
        if "teaser_state" in inject:
            kw["teaser_state"] = inject["teaser_state"]
        if "upsell_line" in inject:
            kw["upsell_line"] = inject["upsell_line"]
        return await real(*a, **kw)

    answer = mock_provider.canned_response.model_copy(update={"text": "the answer"})

    async def fake_stream(_b):
        yield {"type": "text", "text": "the answer", "done": False}
        yield {"type": "text", "text": "", "done": True, "response": answer}

    payload = {"provider": "anthropic", "model": _MODEL, "system_prompt": "s",
               "user_content": "What did Bob say?", "stream": True, "turn_id": turn_id,
               "metadata": {"prompt_mode": "PostMeetingChat", "call_type": "query"}}
    with patch("app.services.provider_router.ProviderRouter.route_stream",
               side_effect=lambda b: fake_stream(b)), \
            patch.object(chat_mod, "_handle_stream", wrapped):
        r1 = client.post("/v1/chat", headers=free_user["headers"], json=payload)
        r2 = client.post("/v1/chat", headers=free_user["headers"], json=payload)
    events = [json.loads(line[len("data: "):]) for line in r1.text.split("\n")
              if line.startswith("data: ")]
    done = [e for e in events if e.get("type") == "done"][-1]
    text = "".join(e.get("text", "") for e in events if e.get("type") == "text")
    return done, text, r2.json()


def test_a_replay_carries_the_upsell_line(client, free_user, mock_provider):
    done, text, replay = _stream_with(client, free_user, mock_provider, "turn-x-upsell",
                                      upsell_line="Files are on the Pro plan.")
    assert text == "the answer\n\nFiles are on the Pro plan.", text
    assert replay["replayed"] is True
    assert replay["text"] == text, replay["text"]


def test_a_replay_carries_search_state(client, free_user, mock_provider):
    state = {"cta": "upgrade", "remaining": 0}
    done, _, replay = _stream_with(client, free_user, mock_provider, "turn-x-search",
                                   search_state=state)
    assert done["search_state"]["cta"] == "upgrade", done
    assert replay["replayed"] is True
    assert replay.get("search_state") == done["search_state"], replay
    assert "feature_state" not in replay and replay["text"] == "the answer"


def test_a_replay_carries_feature_state(client, free_user, mock_provider):
    teaser = {"feature": "people", "state": "teaser", "cta": "Try People on Plus"}
    done, _, replay = _stream_with(client, free_user, mock_provider, "turn-x-feature",
                                   teaser_state=teaser)
    assert done["feature_state"] == teaser, done
    assert replay["replayed"] is True
    assert replay.get("feature_state") == teaser, replay
    assert "search_state" not in replay and replay["text"] == "the answer"
