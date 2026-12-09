"""Critical incidents reach the operator's iPhone (Scott, 2026-09-29).

The spend cap took production down while the only alert was an email that
never fired. These drive the real report_incident with APNs faked at the
network edge, so the path from an incident to a push is what is tested."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiosqlite
import pytest

from app.services import alerting, operator_push


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def world(tmp_path, monkeypatch):
    cfg = tmp_path / "remote-config"
    cfg.mkdir()
    (cfg / "operator-alerts.json").write_text(json.dumps({
        "version": 1, "server_only": True, "push_user_ids": ["op-1"],
        "push_categories": ["provider_budget_exhausted"]}))
    monkeypatch.setattr("app.routers.config.CONFIG_DIR", cfg)
    monkeypatch.setattr(operator_push.apns, "configured", lambda s: True)
    sent = []

    async def fake_send(client, db, *, row, settings, payload, expiration, collapse_id):
        sent.append((row["device_token"], payload))
        return "sent"
    monkeypatch.setattr(operator_push.apns, "send_to_token", fake_send)

    async def for_user(db, uid):
        return [{"device_token": "tok-" + uid, "bundle_id": "com.ss", "environment": "production"}] if uid == "op-1" else []
    monkeypatch.setattr(operator_push.device_tokens, "for_user", for_user)
    return sent


async def _db(path):
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    return db


def test_a_new_budget_incident_pushes_to_the_operators_phone(world, client, tmp_db_path):
    async def go():
        db = await _db(tmp_db_path)
        try:
            await alerting.report_incident(db, category="provider_budget_exhausted",
                                           subject="anthropic_usage_limit", details={}, from_addr="x@y")
        finally:
            await db.close()
    _run(go())
    assert len(world) == 1
    token, payload = world[0]
    assert token == "tok-op-1"
    assert payload["aps"]["alert"]["title"] == "GhostPour: Managed LLM budget exhausted"
    assert payload["aps"]["alert"]["body"] == "anthropic_usage_limit"
    assert payload["operator_alert"] == "provider_budget_exhausted"


def test_a_category_not_listed_is_not_pushed(world, tmp_path):
    out = _run(operator_push.push_incident(None, category="user_cost_whale", label="x",
                                           subject="y", settings=SimpleNamespace()))
    assert out["skipped"] == "category_not_pushed" and world == []


def test_a_repeat_of_an_open_incident_does_not_push_again(world, client, tmp_db_path):
    async def go():
        db = await _db(tmp_db_path)
        try:
            for _ in range(3):
                await alerting.report_incident(db, category="provider_budget_exhausted",
                                               subject="anthropic_usage_limit", details={}, from_addr="x@y")
        finally:
            await db.close()
    _run(go())
    assert len(world) == 1


def test_an_incident_opened_quietly_pushes_once_when_it_becomes_worth_telling(world, client, tmp_db_path):
    """notify=False records without a push; the first notify=True on the
    same open incident pushes, and later repeats do not (no email
    recipients here, so nothing but the notified stamp can stop them)."""
    async def go():
        db = await _db(tmp_db_path)
        try:
            kw = dict(category="provider_budget_exhausted", subject="quiet_then_loud",
                      details={}, from_addr="x@y")
            await alerting.report_incident(db, notify=False, **kw)
            assert world == []
            for _ in range(3):
                await alerting.report_incident(db, notify=True, **kw)
        finally:
            await db.close()
    _run(go())
    assert len(world) == 1


def test_the_bundled_categories_include_the_test_account_latch():
    # 09-30 handoff: the automation latch (#1060) switches a test account off
    # until Scott clears it, so it has to reach his phone, not only email.
    import json as _json
    cats = _json.load(open("config/remote/operator-alerts.json"))["push_categories"]
    assert set(cats) == {"provider_budget_exhausted", "provider_auth_failed",
                         "anthropic_fallback_to_or", "cq_unreachable",
                         "config_decode_loop", "automation_hourly_cap", "new_user",
                         # N-400 went live with real anonymous users (Scott,
                         # 2026-11-09): the daily ceiling and a whale reach
                         # his phone too.
                         "anonymous_daily_cap", "user_cost_whale"}
