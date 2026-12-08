"""Per-store net in summary(), monthly_aggregates() and mrr_trend() (QA
follow-up on #1312): each store's gross at that store's own registry
factor, a store with no factor left out of the net and named."""
import asyncio
import sqlite3
import uuid
from datetime import datetime, timezone

import aiosqlite
import pytest

from app.services import subscriptions as subs
from tests.conftest import _insert_user


def _event(db_path, uid, tier, when, store="apple"):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO subscription_events (id, user_id, event_type, to_tier, source, "
        "environment, effective_at, recorded_at, store) VALUES (?,?,?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, uid, "subscribed", tier, "assn", "Production", when, when, store))
    conn.execute("UPDATE users SET tier = ? WHERE id = ?", (tier, uid))
    conn.commit()
    conn.close()


def _run(db_path, fn):
    async def go():
        db = await aiosqlite.connect(db_path)
        db.row_factory = aiosqlite.Row
        try:
            return await fn(db)
        finally:
            await db.close()
    return asyncio.run(go())


def _seed(db_path):
    y = datetime.now(timezone.utc).year
    for uid in ("a", "g", "z"):
        _insert_user(db_path, uid)
    _event(db_path, "a", "plus", f"{y}-01-01T10:00:00+00:00")                  # 9.99 apple
    _event(db_path, "g", "pro", f"{y}-01-01T11:00:00+00:00", "google_play")    # 14.99
    _event(db_path, "z", "plus", f"{y}-01-01T12:00:00+00:00", "amazon")        # 9.99


def _factors(monkeypatch):
    from app.services import app_registry
    monkeypatch.setattr(app_registry, "store_net_factor",
                        lambda s: {"apple": 0.85, "google_play": 0.70}.get(s))


WANT_NET = round(9.99 * 0.85 + 14.99 * 0.70, 2)     # amazon left out


def test_summary_nets_each_store_and_names_the_unknown(client, tmp_db_path, monkeypatch):
    _factors(monkeypatch)
    _seed(tmp_db_path)
    s = _run(tmp_db_path, subs.summary)
    assert s["current_mrr_gross_usd"] == round(9.99 + 14.99 + 9.99, 2)
    assert s["current_mrr_net_usd"] == WANT_NET
    assert s["current_mrr_net_excludes_stores"] == ["amazon"]


def test_monthly_aggregates_net_each_store(client, tmp_db_path, monkeypatch):
    _factors(monkeypatch)
    _seed(tmp_db_path)
    last = _run(tmp_db_path, subs.monthly_aggregates)[-1]
    assert last["gross_usd"] == round(9.99 + 14.99 + 9.99, 2)
    assert last["net_usd"] == WANT_NET
    assert last["net_excludes_stores"] == ["amazon"]


def test_mrr_trend_nets_each_store(client, tmp_db_path, monkeypatch):
    _factors(monkeypatch)
    _seed(tmp_db_path)
    last = _run(tmp_db_path, subs.mrr_trend)[-1]
    assert last["mrr_gross_usd"] == round(9.99 + 14.99 + 9.99, 2)
    assert last["mrr_net_usd"] == WANT_NET
    assert last["mrr_net_excludes_stores"] == ["amazon"]


def test_apple_only_views_are_unchanged(client, tmp_db_path):
    y = datetime.now(timezone.utc).year
    for i in range(3):
        _insert_user(tmp_db_path, f"u{i}")
        _event(tmp_db_path, f"u{i}", "plus", f"{y}-01-0{i+1}T10:00:00+00:00")
    want = round(3 * 9.99 * subs.APPLE_NET_FACTOR, 2)
    assert _run(tmp_db_path, subs.summary)["current_mrr_net_usd"] == want
    assert _run(tmp_db_path, subs.monthly_aggregates)[-1]["net_usd"] == want
    assert _run(tmp_db_path, subs.mrr_trend)[-1]["mrr_net_usd"] == want


# QA r6: each view on its own, so a drift in one cannot hide behind another's
# assertion. 41 Apple-only subscribers sum to a float like 134.89999999999998.
@pytest.mark.parametrize("view", ["summary", "monthly_aggregates", "mrr_trend"])
def test_apple_only_net_matches_the_pre_store_figure_in_each_view(client, tmp_db_path, view):
    from tests.test_r6_net_by_store_real_registry import APPLE, _apple_only
    _apple_only(tmp_db_path)
    out = _run(tmp_db_path, getattr(subs, view))
    if view == "summary":
        pairs = [(out["current_mrr_net_usd"], out["current_mrr_gross_usd"])]
    elif view == "monthly_aggregates":
        pairs = [(m["net_usd"], m["gross_usd"]) for m in out]
    else:
        pairs = [(d["mrr_net_usd"], d["mrr_gross_usd"]) for d in out]
    assert pairs and all(net == round(gross * APPLE, 2) for net, gross in pairs), pairs
