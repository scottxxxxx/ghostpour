"""CQ tokens are minted at startup, in the background (2026-12-08).

The background refresh (#1298) covers every mint but the first one after a
restart; this covers that one. Pinned: each distinct CQ identity with a
secret is minted once, a secretless identity is skipped, and the app's
startup and /health never wait on it.
"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app.services import context_quilt as cq


@pytest.fixture
def _clean(monkeypatch):
    for d in (cq._tokens, cq._auth_failures, cq._auth_strikes, cq._mint_inflight):
        d.clear()
    yield
    for d in (cq._tokens, cq._auth_failures, cq._auth_strikes, cq._mint_inflight):
        d.clear()
    monkeypatch.setattr(cq, "_client", None)


def _mock_cq(monkeypatch, minted: list, delay: float = 0.0):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/auth/token"
        minted.append(dict(httpx.QueryParams(request.content.decode()))["username"])
        await asyncio.sleep(delay)
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
    monkeypatch.setattr(cq, "_client", httpx.AsyncClient(
        base_url="http://cq.test", transport=httpx.MockTransport(handler)))


def test_each_configured_identity_is_minted_once(monkeypatch, _clean):
    ids = {None: ("ghostpour", "s1"), "shouldersurf": ("ghostpour", "s1"),
           "techrehearsal": ("techrehearsal", "s2"), "n400": ("n400-cq", "")}
    monkeypatch.setattr(cq, "_cq_identity", lambda a=None: ids.get(a, ids[None]))
    monkeypatch.setattr("app.routers.config.load_apps", lambda: {"apps": {
        "shouldersurf": {}, "techrehearsal": {}, "n400": {}}})
    minted: list = []
    _mock_cq(monkeypatch, minted)

    n = asyncio.run(cq.prewarm_tokens())
    assert n == 2
    assert sorted(minted) == ["ghostpour", "techrehearsal"], minted
    assert set(cq._tokens) == {"ghostpour", "techrehearsal"}


def test_startup_and_health_do_not_wait_on_the_prewarm(app_env, monkeypatch, _clean):
    """A CQ that takes 5 s to mint must not hold boot or /health."""
    monkeypatch.setattr(cq, "_cq_identity", lambda a=None: ("ghostpour", "s1"))
    minted: list = []
    _mock_cq(monkeypatch, minted, delay=5.0)

    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app) as c:
        r = c.get("/health")
        assert r.status_code == 200
        task = getattr(app.state, "cq_token_prewarm", None)
        assert task is not None, "startup must schedule the prewarm"
        # Boot finished and /health answered while the 5 s mint is still
        # running: nothing waited on it. (Asserted on the task, not a stopwatch,
        # because boot time on a loaded machine is not ours to bound here.)
        assert not task.done(), "the prewarm finished first, so this proves nothing"
        assert minted == ["ghostpour"], minted


def test_shutdown_cancels_a_prewarm_still_running(app_env, monkeypatch, _clean):
    """A deploy that stops the app while CQ is slow cancels the prewarm in
    the app's own shutdown, not later when the loop is torn down.

    Driven through the lifespan by hand and read right after shutdown, on a
    loop that is still running: TestClient (and asyncio.run) cancel every
    leftover task while closing the loop, so a check made after that goes
    green whether or not shutdown did anything. That is how the first
    version of this test passed with the cancel deleted."""
    monkeypatch.setattr(cq, "_cq_identity", lambda a=None: ("ghostpour", "s1"))
    minted: list = []
    _mock_cq(monkeypatch, minted, delay=5.0)

    from app.main import app

    async def go():
        async with app.router.lifespan_context(app):
            task = app.state.cq_token_prewarm
            assert not task.done(), "the prewarm finished first, so this proves nothing"
        await asyncio.sleep(0)            # let a requested cancel land
        state = task.cancelled()
        task.cancel()                     # tidy up either way
        await asyncio.gather(task, return_exceptions=True)
        return state

    assert asyncio.run(go()), "shutdown left the prewarm task running"


def test_cancelling_the_prewarm_spares_a_mint_a_request_is_waiting_on(monkeypatch, _clean):
    """QA on #1302: removing the shield in prewarm_tokens left every test
    green. A live request shares the prewarm's mint through the single
    flight, so shutdown (or anything else) cancelling the prewarm must not
    cancel that mint out from under the request."""
    monkeypatch.setattr(cq, "_cq_identity", lambda a=None: ("ghostpour", "s1"))
    monkeypatch.setattr("app.routers.config.load_apps", lambda: {"apps": {}})
    minted: list = []
    _mock_cq(monkeypatch, minted, delay=0.3)

    async def go():
        prewarm = asyncio.ensure_future(cq.prewarm_tokens())
        await asyncio.sleep(0.05)                       # its mint is in flight
        waiting = cq._start_mint("ghostpour", "s1")     # a request joins it
        prewarm.cancel()
        await asyncio.gather(prewarm, return_exceptions=True)
        await asyncio.wait({waiting}, timeout=2)
        return waiting

    waiting = asyncio.run(go())
    assert minted == ["ghostpour"], minted
    assert not waiting.cancelled(), "cancelling the prewarm cancelled the shared mint"
    assert "ghostpour" in cq._tokens


def test_a_timeout_logs_its_type_not_an_empty_error(monkeypatch, _clean, caplog):
    """An httpx timeout stringifies to "", so `cq_token_error error=` said
    nothing. The record now carries the exception type."""
    import logging

    async def handler(request):
        raise httpx.ReadTimeout("")
    monkeypatch.setattr(cq, "_client", httpx.AsyncClient(
        base_url="http://cq.test", transport=httpx.MockTransport(handler)))
    with caplog.at_level(logging.WARNING, logger=cq.logger.name):
        asyncio.run(cq._mint_token("ghostpour", "s1"))
    recs = [r for r in caplog.records if r.getMessage() == "cq_token_error"]
    assert recs, [r.getMessage() for r in caplog.records]
    assert recs[0].error_type == "ReadTimeout", vars(recs[0])
