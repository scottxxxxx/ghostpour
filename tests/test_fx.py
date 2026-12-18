"""USD values for charges in other currencies (app/services/fx.py).

Scott, 2026-12-18, after a Polish Pro charge showed as 69.99 next to USD:
"we should track that and convert it automatically in our dashboard"."""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import aiosqlite
import pytest

from app.services import fx
from tests.test_admin_portfolio import _app, _get, seeded  # noqa: F401  (fixture)


def _rates(calls, table):
    async def fetch(day):
        calls.append(day)
        return dict(table) if table is not None else None
    return fetch


def _run(db_path, wanted, now=None):
    async def go():
        async with aiosqlite.connect(db_path) as db:
            return await fx.usd_rates(db, wanted, now)
    return asyncio.run(go())


def test_a_past_day_is_fetched_once_and_kept(client, tmp_db_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fx, "_fetch_day", _rates(calls, {"USD": 1.0, "PLN": 0.25}))
    got = _run(tmp_db_path, [("PLN", "2026-11-17T09:18:00Z"), ("usd", "2026-11-17"), ("NGN", "2026-11-17")])
    assert got[("PLN", "2026-11-17")] == 0.25 and got[("USD", "2026-11-17")] == 1.0
    assert got[("NGN", "2026-11-17")] is None, "a currency the source does not publish is None, never guessed"
    again = _run(tmp_db_path, [("PLN", "2026-11-17"), ("NGN", "2026-11-17")])
    assert again[("PLN", "2026-11-17")] == 0.25 and again[("NGN", "2026-11-17")] is None
    assert calls == ["2026-11-17"], "the second read came from fx_rates, NGN included"


def test_a_failed_fetch_is_none_and_not_cached(client, tmp_db_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fx, "_fetch_day", _rates(calls, None))
    assert _run(tmp_db_path, [("PLN", "2026-11-17")])[("PLN", "2026-11-17")] is None
    monkeypatch.setattr(fx, "_fetch_day", _rates(calls, {"USD": 1.0, "PLN": 0.25}))
    assert _run(tmp_db_path, [("PLN", "2026-11-17")])[("PLN", "2026-11-17")] == 0.25, "retried next time"


def test_today_is_not_written_to_the_table(client, tmp_db_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fx, "_fetch_day", _rates(calls, {"USD": 1.0, "PLN": 0.25}))
    now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
    _run(tmp_db_path, [("PLN", "2026-12-18")], now)
    _run(tmp_db_path, [("PLN", "2026-12-18")], now)
    conn = sqlite3.connect(tmp_db_path)
    n = conn.execute("SELECT COUNT(*) FROM fx_rates WHERE day = '2026-12-18'").fetchone()[0]
    conn.close()
    assert n == 0, "the day's rate is published in the afternoon, so today is held in memory only"
    assert calls == ["2026-12-18"], "and memory serves the second read"


def test_to_usd_rounds_and_passes_none_through():
    rates = {("PLN", "2026-11-17"): 0.25, ("NGN", "2026-11-17"): None}
    assert fx.to_usd(rates, "pln", "2026-11-17T09:18", 69.99) == 17.5
    assert fx.to_usd(rates, "NGN", "2026-11-17", 1000) is None
    assert fx.to_usd(rates, "PLN", "2026-11-17", None) is None


def test_portfolio_values_other_currencies_and_the_margin_is_exact(seeded, tmp_db_path, monkeypatch):
    monkeypatch.setattr(fx, "_fetch_day", _rates([], {"USD": 1.0, "PLN": 0.25, "EUR": 1.1}))
    conn = sqlite3.connect(tmp_db_path)
    ts = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO subscription_events (id, user_id, event_type, product_id, transaction_id,"
        " environment, source, effective_at, recorded_at, price_paid, currency)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("e-fx", "p-ss", "renewed", "com.shouldersurf.sub.plus.monthly", "t-fx", "Production",
         "assn", ts, ts, 39.0, "PLN"))
    conn.commit()
    conn.close()
    body = _get(seeded)
    ss, tr = _app(body, "shouldersurf"), _app(body, "techrehearsal")
    assert ss["money_in"]["subscriptions"] == {"USD": 9.99, "PLN": 39.0}, "as charged, kept"
    assert ss["fx"] == {"converted": {"PLN": {"amount": 39.0, "usd": 9.75}}, "unconverted": {}}
    assert ss["money_in_usd"] == 24.73, "14.98 USD plus 39 PLN at 0.25"
    assert ss["margin_usd"] == 23.98 and ss["margin_floor_usd"] is None, "every charge valued: exact margin"
    assert tr["money_in_usd"] == 16.49 and tr["margin_usd"] is not None, "EUR 14.99 at 1.1"
    assert sum(d["money_in_usd"] for d in ss["daily"]) == pytest.approx(24.73), "the daily line has it too"
    row = next(r for r in body["matrix"]["rows"] if r["app"] == "shouldersurf")
    assert row["money_in_usd"] == 24.73 and row["margin_usd"] == 23.98
    assert row["cells"]["apple"]["unconverted"] == {}
    assert body["totals"]["unconverted"] == {} and body["totals"]["money_in_usd"] == pytest.approx(24.73 + 16.49 + 29.99 + 2.0)
