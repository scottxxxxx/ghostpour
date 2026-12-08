"""R6 on #1338: with the REAL registry (no factor patch), Apple-only numbers
equal gross x APPLE_NET_FACTOR exactly as before, and a store with no factor
is excluded and named, never netted at Apple's rate."""
import random

from app.services import subscriptions as subs
from tests.test_net_by_store_views import _event, _run
from tests.conftest import _insert_user

APPLE = 0.85  # the old APPLE_NET_FACTOR


def _apple_only(db, n=41):
    rnd = random.Random(7)
    tiers = ["plus", "pro", "plus", "pro", "ultra"]
    for i in range(n):
        uid = f"u{i}"
        _insert_user(db, uid)
        _event(db, uid, rnd.choice(tiers), f"2026-0{1 + i % 9}-0{1 + i % 9}T10:00:00+00:00")


def test_apple_only_summary_monthly_trend_unchanged(client, tmp_db_path):
    _apple_only(tmp_db_path)
    s = _run(tmp_db_path, subs.summary)
    assert s["current_mrr_net_usd"] == round(s["current_mrr_gross_usd"] * APPLE, 2)
    assert s["current_mrr_net_excludes_stores"] == []
    for m in _run(tmp_db_path, subs.monthly_aggregates):
        assert m["net_usd"] == round(m["gross_usd"] * APPLE, 2), m
        assert m["net_excludes_stores"] == []
    for d in _run(tmp_db_path, subs.mrr_trend):
        assert d["mrr_net_usd"] == round(d["mrr_gross_usd"] * APPLE, 2), d
        assert d["mrr_net_excludes_stores"] == []


def test_unconfigured_stores_are_named_not_guessed(client, tmp_db_path):
    for uid in ("a", "g", "z"):
        _insert_user(tmp_db_path, uid)
    _event(tmp_db_path, "a", "plus", "2026-01-01T10:00:00+00:00")
    _event(tmp_db_path, "g", "pro", "2026-01-01T11:00:00+00:00", "google_play")
    _event(tmp_db_path, "z", "plus", "2026-01-01T12:00:00+00:00", "amazon")
    s = _run(tmp_db_path, subs.summary)
    apple_gross = s["current_mrr_gross_usd"] - 14.99 - 9.99
    assert s["current_mrr_net_usd"] == round(apple_gross * APPLE, 2)
    assert s["current_mrr_net_excludes_stores"] == ["amazon", "google_play"]
    d = _run(tmp_db_path, subs.mrr_trend)[-1]
    assert d["mrr_net_excludes_stores"] == ["amazon", "google_play"]


def test_a_user_who_moves_store_is_netted_at_the_new_store(client, tmp_db_path):
    _insert_user(tmp_db_path, "m")
    _event(tmp_db_path, "m", "plus", "2026-01-01T10:00:00+00:00")
    _event(tmp_db_path, "m", "plus", "2026-02-01T10:00:00+00:00", "google_play")
    s = _run(tmp_db_path, subs.summary)
    assert s["current_mrr_net_usd"] == 0.0 and s["current_mrr_net_excludes_stores"] == ["google_play"]
