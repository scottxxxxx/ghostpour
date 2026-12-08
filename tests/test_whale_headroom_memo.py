"""The whale check skips the ledger while a user is known to be under the
threshold (2026-12-08).

It opened a connection and ran an aggregate for every costed request. The
month-to-date total read last time plus the costs logged since is the
current total, so while that stays under the threshold nothing runs. The
memo only ever SKIPS a check; reaching the threshold, a new month, or the
TTL sends it back to the ledger, which alone decides an alert.
"""

import asyncio
import datetime
import sqlite3
import time

import pytest

from app.services import cost_alerts as ca
from tests.conftest import _insert_user


@pytest.fixture
def ran(monkeypatch):
    """Count the checks that would open a connection, without opening one."""
    calls: list = []

    async def fake(user_id):
        calls.append(user_id)
    monkeypatch.setattr(ca, "_check_whale_own_connection", fake)
    monkeypatch.setattr(ca.get_settings(), "cost_alert_threshold_usd", 10.0)
    ca._HEADROOM.clear()
    yield calls
    ca._HEADROOM.clear()


def _schedule(*args):
    async def go():
        t = ca.check_whale_later(*args)
        if t is not None:
            await t
        return t
    return asyncio.run(go())


def test_a_user_with_headroom_is_answered_from_the_memo(ran):
    ca._HEADROOM["u"] = (ca._month(), 2.0, time.monotonic())
    assert _schedule("u", 0.5) is None
    assert _schedule("u", 0.5) is None
    assert ran == []
    assert ca._HEADROOM["u"][1] == 3.0, "the memo must carry the costs logged since"


def test_reaching_the_threshold_goes_back_to_the_ledger(ran):
    ca._HEADROOM["u"] = (ca._month(), 9.0, time.monotonic())
    assert _schedule("u", 0.5) is None
    assert _schedule("u", 0.6) is not None        # 10.1 >= 10
    assert ran == ["u"]


@pytest.mark.parametrize("memo", [
    ("1999-01", 1.0, None),                        # a new month
    (None, 1.0, -ca._HEADROOM_TTL_SECONDS - 1),     # stale
])
def test_a_new_month_or_a_stale_memo_reads_the_ledger(ran, memo):
    month = memo[0] or ca._month()
    at = time.monotonic() + (memo[2] or 0)
    ca._HEADROOM["u"] = (month, memo[1], at)
    assert _schedule("u", 0.1) is not None
    assert ran == ["u"]


def test_no_memo_or_no_cost_always_reads_the_ledger(ran):
    assert _schedule("u", 0.1) is not None
    ca._HEADROOM["u"] = (ca._month(), 1.0, time.monotonic())
    assert _schedule("u") is not None              # callers that pass no cost
    assert ran == ["u", "u"]


@pytest.mark.anyio
async def test_the_ledger_read_fills_the_memo_and_a_crossing_still_alerts(
        client, app_env, monkeypatch):
    """End to end on the real check: a read under the threshold fills the
    memo with the ledger's total; once logged costs take the running total
    past the threshold, the real check runs and the incident fires."""
    import aiosqlite

    db_path = app_env["CZ_DATABASE_URL"].split("///")[-1]
    monkeypatch.setattr(ca.get_settings(), "cost_alert_threshold_usd", 10.0)
    ca._HEADROOM.clear()
    _insert_user(db_path, "memo-user", tier="pro")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()

    def add(cost, i):
        conn = sqlite3.connect(db_path)
        conn.execute("INSERT INTO usage_log (id, user_id, provider, model, "
                     "estimated_cost_usd, request_timestamp, status, call_type) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (f"m-{i}", "memo-user", "anthropic", "m", cost, now, "success", "query"))
        conn.commit()
        conn.close()

    add(8.0, 1)
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await ca.check_whale(db, "memo-user")
    assert ca._HEADROOM["memo-user"][1] == pytest.approx(8.0)

    add(1.0, 2)
    assert ca.check_whale_later("memo-user", 1.0) is None      # 9.0, skipped
    add(1.5, 3)
    task = ca.check_whale_later("memo-user", 1.5)              # 10.5, read
    assert task is not None
    await task
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT category FROM alert_incidents").fetchall()
    conn.close()
    assert rows == [("user_cost_whale",)], rows
    assert "memo-user" not in ca._HEADROOM


@pytest.mark.asyncio
async def test_log_usage_hands_its_cost_to_the_memo(client, monkeypatch):
    """The chokepoint must pass the cost it logged, or the memo never sees a
    cost and every request reads the ledger again."""
    import aiosqlite

    from app import database
    from app.models.chat import ChatRequest, ChatResponse
    usage_tracker = client.app.state.usage_tracker
    monkeypatch.setattr(ca.get_settings(), "cost_alert_threshold_usd", 10.0)
    ran: list = []

    async def fake(user_id):
        ran.append(user_id)
    monkeypatch.setattr(ca, "_check_whale_own_connection", fake)
    ca._HEADROOM.clear()
    ca._HEADROOM["memo-u"] = (ca._month(), 1.0, time.monotonic())
    req = ChatRequest(provider="anthropic", model="claude-sonnet-5", user_content="hi",
                      metadata={"call_type": "query"})
    resp = ChatResponse(text="ok", input_tokens=10, output_tokens=5, model="claude-sonnet-5",
                        provider="anthropic", usage={"input_tokens": 10, "output_tokens": 5},
                        cost={"total_cost": 0.25})
    async with aiosqlite.connect(database._db_path) as db:
        await usage_tracker.log_usage(db, "memo-u", req, resp, 100, app_id="shouldersurf")
    await asyncio.sleep(0)
    assert ran == [], "log_usage scheduled a ledger read for a user with headroom"
    assert ca._HEADROOM["memo-u"][1] == pytest.approx(1.25)
    ca._HEADROOM.clear()
