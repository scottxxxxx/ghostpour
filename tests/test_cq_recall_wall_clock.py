"""The recall budget is a wall clock, and the token mint is single flight.

recall_tuning says the served timeout_ms is "a hold on every chat turn".
It was not: httpx's timeout is per operation, so the token mint (the
client's 5 s default) and the transport's connect retries sat outside it.
Measured locally on 2026-12-08 against an unreachable CQ, a 1,500 ms budget
held turns for 1.5 to 2.9 s.

Pinned here:
  1. A slow CQ (slower than the budget at any step) degrades the recall
     within the budget.
  2. A slow token mint cut off by the budget still completes and caches,
     so the next turn does not pay for it again.
  3. Concurrent recalls that all find the token expired share ONE mint.
"""

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from app.services import context_quilt as cq


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for d in (cq._tokens, cq._auth_failures, cq._auth_strikes, cq._mint_inflight,
              cq._token_lifetimes):
        d.clear()
    monkeypatch.setattr(cq, "get_settings", lambda: SimpleNamespace(
        cq_base_url="http://cq.test", cq_recall_timeout_ms=200))
    monkeypatch.setattr(cq, "_debug_dump_recall", lambda *_a, **_k: None)
    monkeypatch.setattr(cq, "_cq_identity", lambda _a=None: ("cq-app", "s3cret"))
    yield
    for d in (cq._tokens, cq._auth_failures, cq._auth_strikes, cq._mint_inflight,
              cq._token_lifetimes):
        d.clear()
    monkeypatch.setattr(cq, "_client", None)


def _install(monkeypatch, *, mint_delay=0.0, recall_delay=0.0, calls=None):
    calls = calls if calls is not None else {"mint": 0, "recall": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/auth/token":
            calls["mint"] += 1
            await asyncio.sleep(mint_delay)
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        calls["recall"] += 1
        await asyncio.sleep(recall_delay)
        return httpx.Response(200, json={"context": "ctx", "matched_entities": [],
                                         "patch_count": 1})

    client = httpx.AsyncClient(base_url="http://cq.test",
                               transport=httpx.MockTransport(handler))
    monkeypatch.setattr(cq, "_client", client)
    return calls


def test_a_slow_recall_degrades_inside_the_budget(monkeypatch):
    _install(monkeypatch, recall_delay=3.0)
    cq._tokens["cq-app"] = ("tok", time.time() + 3600)

    async def run():
        t = time.monotonic()
        res = await cq.recall("u1", "hi", timeout_ms=200)
        return res, time.monotonic() - t

    res, elapsed = asyncio.run(run())
    assert res.get("degraded") == "timeout", res
    assert elapsed < 0.8, f"recall held the turn {elapsed:.2f}s against a 0.2s budget"


def test_a_slow_token_mint_is_bounded_by_the_budget_and_still_caches(monkeypatch):
    calls = _install(monkeypatch, mint_delay=0.6)

    async def run():
        t = time.monotonic()
        first = await cq.recall("u1", "hi", timeout_ms=200)
        elapsed = time.monotonic() - t
        await asyncio.sleep(0.8)              # the shielded mint finishes
        second = await cq.recall("u1", "hi", timeout_ms=200)
        return first, elapsed, second

    first, elapsed, second = asyncio.run(run())
    assert first.get("degraded") == "timeout", first
    assert elapsed < 0.5, f"the mint held the turn {elapsed:.2f}s against a 0.2s budget"
    assert "cq-app" in cq._tokens, "the cut-off mint must still cache its token"
    assert second.get("context") == "ctx", second
    assert calls["mint"] == 1, calls


def test_concurrent_recalls_share_one_token_mint(monkeypatch):
    calls = _install(monkeypatch, mint_delay=0.05)

    async def run():
        return await asyncio.gather(*(cq.recall(f"u{i}", "hi", timeout_ms=2000)
                                      for i in range(6)))

    results = asyncio.run(run())
    assert all(r.get("context") == "ctx" for r in results), results
    assert calls["mint"] == 1, calls
    assert calls["recall"] == 6


def test_a_token_near_expiry_is_refreshed_in_the_background(monkeypatch):
    """QA follow-up to #1283: the hourly mint ran inside some turn's budget.
    A token in its last minutes is used as is while a background mint
    replaces it, so the turn does not wait."""
    calls = _install(monkeypatch, mint_delay=0.6)
    cq._tokens["cq-app"] = ("old-tok", time.time() + 120)   # inside the 300 s window

    async def run():
        t = time.monotonic()
        res = await cq.recall("u1", "hi", timeout_ms=200)
        elapsed = time.monotonic() - t
        await asyncio.sleep(0.9)                               # the refresh completes
        return res, elapsed

    res, elapsed = asyncio.run(run())
    assert res.get("context") == "ctx", res
    assert elapsed < 0.5, f"the turn waited {elapsed:.2f}s on a refresh"
    assert calls["mint"] == 1, calls
    assert cq._tokens["cq-app"][0] == "tok", "the background refresh must replace the token"


def test_a_fresh_token_starts_no_refresh(monkeypatch):
    calls = _install(monkeypatch)
    cq._tokens["cq-app"] = ("tok", time.time() + 3000)

    async def run():
        res = await cq.recall("u1", "hi", timeout_ms=500)
        await asyncio.sleep(0.05)
        return res

    assert asyncio.run(run()).get("context") == "ctx"
    assert calls["mint"] == 0, calls


def test_a_short_lived_token_does_not_mint_on_every_turn(monkeypatch):
    """QA's guard: a token issued for 120 s would sit inside a 300 s window
    from birth, so every turn would start a mint. The window is capped at
    half the lifetime, so a fresh 120 s token starts none."""
    calls = _install(monkeypatch)
    cq._tokens["cq-app"] = ("tok", time.time() + 110)       # 10 s into 120
    cq._token_lifetimes["cq-app"] = 120.0

    async def run():
        for i in range(3):
            await cq.recall(f"u{i}", "hi", timeout_ms=500)
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert calls["mint"] == 0, calls
