"""US dollar values for store charges in other currencies (admin dashboard).

Stores charge in the buyer's currency: a Polish Pro subscriber paid 69.99
PLN (2026-11-17), and the dashboard used to show that next to USD
unconverted, so margins left it out. Scott, 2026-12-18: "we should track
that and convert it automatically in our dashboard".

What this is:
- The charge's own currency and amount are still stored and still shown.
  This only adds a USD value beside them, never replaces them.
- Rate: the European Central Bank reference rate for the CHARGE's day, from
  Frankfurter (api.frankfurter.dev, free, no key). A weekend or holiday
  gets the last published rate before it, which is what Frankfurter returns.
- It is an estimate of what the charge was worth that day, not what the
  store paid out: Apple and Google convert on their own schedule and take
  commission after. The dashboard labels it "about".
- Cached in `fx_rates`, one row per (day, currency). A past day is fetched
  once ever. Today is held in memory for an hour, because the day's rate is
  published in the afternoon (CET).
- A currency the ECB does not publish (NGN, PEN) or a fetch that fails
  comes back as None, and the caller shows that amount unconverted. Never
  a guessed rate.

Only a date and the base currency leave the server: no user, product or
amount is sent.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Iterable

import aiosqlite
import httpx

FX_URL = "https://api.frankfurter.dev/v1/{day}?base=USD"
TIMEOUT_SECONDS = 5.0
# Marker row: the day was fetched, so a currency missing for it is one the
# source does not publish, not one still to fetch.
FETCHED = "*"
_TODAY_TTL = 3600.0
_today_cache: dict[str, tuple[float, dict[str, float]]] = {}


async def _fetch_day(day: str) -> dict[str, float] | None:
    """{currency: USD per one unit} for a day, or None when the fetch fails."""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            r = await client.get(FX_URL.format(day=day))
        if r.status_code != 200:
            return None
        rates = (r.json() or {}).get("rates") or {}
    except (httpx.HTTPError, ValueError):
        return None
    out = {"USD": 1.0}
    for cur, per_usd in rates.items():
        try:
            per_usd = float(per_usd)
        except (TypeError, ValueError):
            continue
        if per_usd > 0:
            out[str(cur).upper()] = 1.0 / per_usd
    return out


async def _rates_for_day(db: aiosqlite.Connection, day: str, today: str) -> dict[str, float] | None:
    if day >= today:
        hit = _today_cache.get(day)
        if hit and time.monotonic() - hit[0] < _TODAY_TTL:
            return hit[1]
        got = await _fetch_day(day)
        if got is not None:
            _today_cache[day] = (time.monotonic(), got)
        return got
    async with db.execute("SELECT currency, usd_per_unit FROM fx_rates WHERE day = ?", (day,)) as cur:
        rows = await cur.fetchall()
    if rows:
        return {r[0]: r[1] for r in rows if r[0] != FETCHED}
    got = await _fetch_day(day)
    if got is None:
        return None
    now = datetime.now(timezone.utc).isoformat()
    await db.executemany(
        "INSERT OR IGNORE INTO fx_rates (day, currency, usd_per_unit, fetched_at) VALUES (?, ?, ?, ?)",
        [(day, c, v, now) for c, v in got.items()] + [(day, FETCHED, 0.0, now)])
    await db.commit()
    return got


async def usd_rates(db: aiosqlite.Connection, wanted: Iterable[tuple[str | None, str | None]],
                    now: datetime | None = None) -> dict[tuple[str, str], float | None]:
    """{(CURRENCY, YYYY-MM-DD): USD per unit, or None} for each (currency, timestamp) asked.

    USD needs no rate. A missing currency or date is None."""
    today = (now or datetime.now(timezone.utc)).date().isoformat()
    keys = {((c or "").upper(), (ts or "")[:10]) for c, ts in wanted}
    out: dict[tuple[str, str], float | None] = {}
    days: set[str] = set()
    for cur, day in keys:
        if cur == "USD":
            out[(cur, day)] = 1.0
        elif not cur or len(day) != 10:
            out[(cur, day)] = None
        else:
            days.add(day)
    if days:
        sem = asyncio.Semaphore(4)

        async def one(d: str):
            async with sem:
                return d, await _rates_for_day(db, d, today)
        by_day = dict(await asyncio.gather(*(one(d) for d in sorted(days))))
        for cur, day in keys:
            if (cur, day) not in out:
                rates = by_day.get(day)
                out[(cur, day)] = rates.get(cur) if rates else None
    return out


def to_usd(rates: dict, currency: str | None, ts: str | None, amount: float | None) -> float | None:
    """USD value of one charge, or None when there is no rate for it."""
    if amount is None:
        return None
    rate = rates.get(((currency or "").upper(), (ts or "")[:10]))
    return None if rate is None else round(amount * rate, 2)
