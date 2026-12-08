"""QA (qa-backend, round 3) on #1317: can racing requests skip the whale
check while the headroom memo is stale? All in-process, no network."""
import asyncio
import time

import pytest

from app.services import cost_alerts as ca


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(ca, "_HEADROOM", {})
    reads = []

    async def fake_read(user_id):
        reads.append(user_id)
    monkeypatch.setattr(ca, "_check_whale_own_connection", fake_read)
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "cost_alert_threshold_usd", 10.0, raising=False)
    return reads


def test_concurrent_small_costs_cannot_step_over_the_crossing(env):
    ca._HEADROOM["u"] = (ca._month(), 9.0, time.monotonic())

    async def go():
        await asyncio.gather(*[asyncio.sleep(0, ca.check_whale_later("u", 0.15)) for _ in range(20)])
        await asyncio.sleep(0)
    asyncio.run(go())
    # 9.00 + 7*0.15 = 10.05: from the 7th cost on, every call must go to the ledger.
    assert len(env) == 14, env


def test_one_large_cost_goes_to_the_ledger(env):
    ca._HEADROOM["u"] = (ca._month(), 0.0, time.monotonic())

    async def go():
        ca.check_whale_later("u", 50.0)
        await asyncio.sleep(0)
    asyncio.run(go())
    assert env == ["u"]


def test_stale_read_overwrite_is_bounded_by_the_ttl(env, monkeypatch):
    """The one lost-update shape: a ledger read that started before a cost
    was committed stores its (smaller) total after that cost was added to
    the memo. The alert is then skipped until the TTL, never longer."""
    ca._HEADROOM["u"] = (ca._month(), 5.0, time.monotonic())
    ca.check_whale_later("u", 4.0)                                 # memo 9.0
    ca._HEADROOM["u"] = (ca._month(), 5.0, time.monotonic())       # stale read lands
    ca.check_whale_later("u", 4.5)                                 # true 13.5, memo 9.5
    assert env == []                                               # skipped: the race
    # After the TTL the ledger is read whatever the memo says.
    m = ca._HEADROOM["u"]
    ca._HEADROOM["u"] = (m[0], m[1], time.monotonic() - ca._HEADROOM_TTL_SECONDS - 1)

    async def go():
        ca.check_whale_later("u", 0.01)
        await asyncio.sleep(0)
    asyncio.run(go())
    assert env == ["u"]
