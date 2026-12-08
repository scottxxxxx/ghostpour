"""The rundown dossier is bounded by one wall clock (QA r6, MED).

httpx's timeout is per operation, so the token mint (its own 5 s client
default) sat outside cq_dossier_timeout_ms: with CQ stalled the rundown turn
held about 10 s before even starting its recall fallback. The mint and the
GET now share one budget, as #1283 did for recall. The fake CQ honours each
request's own read timeout, which is what a real stalled server looks like.
"""
import asyncio
import time

import httpx
import pytest

from app.services import context_quilt as cq

BUDGET_MS = 800


class FakeCQ:
    def __init__(self, slow=()):
        self.slow = set(slow)
        self.hits: list[str] = []

    async def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.hits.append(path)
        key = path.split("/")[2] if path.count("/") >= 2 else path
        if key in self.slow:
            t = (req.extensions.get("timeout") or {}).get("read") or 5.0
            await asyncio.sleep(t)
            raise httpx.ReadTimeout("slow", request=req)
        if path == "/v1/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if path.startswith("/v1/quilt/"):
            return httpx.Response(200, json={"meetings": [{"id": "m1"}], "facts": [],
                                             "action_items": []})
        return httpx.Response(200, json={})


@pytest.fixture
def fake_cq(monkeypatch):
    def make(slow=()):
        fake = FakeCQ(slow)
        from app.config import get_settings
        s = get_settings()
        monkeypatch.setattr(s, "cq_base_url", "http://cq.test")
        monkeypatch.setattr(s, "cq_dossier_timeout_ms", BUDGET_MS)
        monkeypatch.setattr(cq, "_cq_identity", lambda app_id=None: ("ss", "s3cret"))
        monkeypatch.setattr(cq, "_client", httpx.AsyncClient(
            base_url="http://cq.test", timeout=httpx.Timeout(5.0),
            transport=httpx.MockTransport(fake.handler)))
        for d in ("_tokens", "_auth_failures", "_mint_inflight", "_token_lifetimes"):
            if isinstance(getattr(cq, d, None), dict):
                monkeypatch.setattr(cq, d, {})
        return fake
    return make


def _timed(coro):
    t = time.monotonic()
    out = asyncio.run(coro)
    return out, time.monotonic() - t


def test_a_stalled_token_mint_is_inside_the_dossier_budget(fake_cq):
    fake = fake_cq(slow={"auth"})
    out, dt = _timed(cq.quilt_dossier("u", "p1", app_id="shouldersurf"))
    assert out is None                      # caller falls back to recall
    assert "/v1/auth/token" in fake.hits    # the stall really was the mint
    assert dt < BUDGET_MS / 1000 + 0.5, f"held {dt:.2f}s against a {BUDGET_MS} ms budget"


def test_a_stalled_mint_and_quilt_together_hold_one_budget_not_two(fake_cq):
    """QA's shape: both stall. Before, about mint 5 s + quilt budget."""
    fake_cq(slow={"auth", "quilt"})
    out, dt = _timed(cq.quilt_dossier("u", "p1", app_id="shouldersurf"))
    assert out is None and dt < BUDGET_MS / 1000 + 0.5, dt


def test_a_stalled_quilt_alone_is_bounded(fake_cq):
    fake_cq(slow={"quilt"})
    out, dt = _timed(cq.quilt_dossier("u", "p1", app_id="shouldersurf"))
    assert out is None and dt < BUDGET_MS / 1000 + 0.5, dt


def test_a_healthy_cq_still_returns_the_dossier(fake_cq):
    fake = fake_cq()
    out, dt = _timed(cq.quilt_dossier("u", "p1", app_id="shouldersurf"))
    assert out == {"meetings": [{"id": "m1"}], "facts": [], "action_items": []}
    assert any(h.startswith("/v1/quilt/") for h in fake.hits)
