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
    for d in (cq._tokens, cq._auth_failures, cq._auth_strikes, cq._mint_inflight):
        d.clear()
    monkeypatch.setattr(cq, "get_settings", lambda: SimpleNamespace(
        cq_base_url="http://cq.test", cq_recall_timeout_ms=200, cq_recall_debug_dump=True))
    monkeypatch.setattr(cq, "_debug_dump_recall", lambda *_a, **_k: None)
    monkeypatch.setattr(cq, "_cq_identity", lambda _a=None: ("cq-app", "s3cret"))
    yield
    for d in (cq._tokens, cq._auth_failures, cq._auth_strikes, cq._mint_inflight):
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


def test_the_recall_debug_dump_runs_off_the_event_loop(monkeypatch):
    """The dump is synchronous file I/O; on the loop it stalled every other
    request in the process. It must run on a worker thread, and the
    recall must not wait for it."""
    import threading

    _install(monkeypatch)
    cq._tokens["cq-app"] = ("tok", time.time() + 3600)
    seen = {}
    release = threading.Event()

    def slow_dump(body, result):
        seen["thread"] = threading.current_thread()
        release.wait(2.0)                         # a slow disk
        seen["result_keys"] = set(result)

    monkeypatch.setattr(cq, "_debug_dump_recall", slow_dump)

    async def run():
        t = time.monotonic()
        res = await cq.recall("u1", "hi", timeout_ms=1000)
        elapsed = time.monotonic() - t
        release.set()
        await asyncio.gather(*list(cq._DUMP_TASKS))
        return res, elapsed, threading.current_thread()

    res, elapsed, loop_thread = asyncio.run(run())
    assert res.get("context") == "ctx"
    assert seen["thread"] is not loop_thread, "the dump ran on the event loop thread"
    assert elapsed < 1.0, f"the recall waited {elapsed:.2f}s for the dump"
    assert "duration_ms" not in seen["result_keys"], "the dump must get its own copy"


def test_a_file_another_dump_already_pruned_is_not_an_error(monkeypatch, tmp_path, caplog):
    """QA on #1314: with dumps on worker threads, two of them can prune the
    same old file; the second unlink found it gone and logged
    cq_recall_debug_dump_failed. Simulated deterministically: the glob
    returns one file that is no longer there."""
    import logging
    import pathlib

    from app import database
    monkeypatch.undo()          # restore the real dump the autouse fixture stubbed out
    monkeypatch.setattr(database, "_db_path", str(tmp_path / "gp.db"), raising=False)
    real_glob = pathlib.Path.glob
    phantom = tmp_path / "cq_recall_debug" / "recall-00000000T000000_000000.json"

    def glob_with_phantom(self, pattern):
        found = list(real_glob(self, pattern))
        return [phantom] + found if self.name == "cq_recall_debug" else found

    monkeypatch.setattr(pathlib.Path, "glob", glob_with_phantom)
    for i in range(cq._RECALL_DUMP_KEEP):
        cq._debug_dump_recall({"i": i}, {"ok": True})
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=cq.logger.name):
        cq._debug_dump_recall({"i": "last"}, {"ok": True})
    assert not [r for r in caplog.records if "cq_recall_debug_dump_failed" in r.getMessage()], \
        [r.getMessage() for r in caplog.records]
    assert len(list(real_glob(tmp_path / "cq_recall_debug", "recall-*.json"))) == cq._RECALL_DUMP_KEEP


@pytest.mark.parametrize("enabled", [True, False])
def test_the_recall_debug_dump_follows_its_setting(monkeypatch, enabled):
    """CZ_CQ_RECALL_DEBUG_DUMP (default true, so nothing changes until it
    is set): false writes no new dump, and recall is otherwise identical."""
    _install(monkeypatch)
    cq._tokens["cq-app"] = ("tok", time.time() + 3600)
    monkeypatch.setattr(cq, "get_settings", lambda: SimpleNamespace(
        cq_base_url="http://cq.test", cq_recall_timeout_ms=200,
        cq_recall_debug_dump=enabled))
    dumped = []
    monkeypatch.setattr(cq, "_debug_dump_recall", lambda b, r: dumped.append(b))

    async def run():
        res = await cq.recall("u1", "hi", timeout_ms=1000)
        await asyncio.gather(*list(cq._DUMP_TASKS))
        return res

    assert asyncio.run(run()).get("context") == "ctx"
    assert len(dumped) == (1 if enabled else 0), dumped


def test_the_dump_setting_defaults_on():
    from app.config import Settings
    assert Settings.model_fields["cq_recall_debug_dump"].default is True
