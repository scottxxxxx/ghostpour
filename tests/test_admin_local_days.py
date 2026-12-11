"""The dashboard's day follows the operator's clock (Scott, 2026-12-10).

At 7 pm Central on 12-10 the Overview said no meetings today: every window
started at midnight UTC, and UTC had already turned over to 12-11. The page
now sends X-TZ-Offset (minutes east of UTC, -360 for CST) on every admin
call, and "Today" and every daily bucket are cut at that midnight. With no
header, nothing changes: the same rows land in the same UTC days.

The clock is frozen at 02:00Z on D + 1, which is 20:00 on D in Central.
Three rows sit around both midnights:
  01:00Z D + 1  (19:00 D local)   today in Central, today in UTC
  07:00Z D      (01:00 D local)   today in Central, yesterday in UTC
  05:00Z D      (23:00 D - 1)     yesterday in both
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

import pytest

import app.routers.webhooks as wh
from tests.conftest import _insert_user

ADMIN = {"X-Admin-Key": "test-admin-key"}
CST = {**ADMIN, "X-TZ-Offset": "-360"}
NOW = datetime(2026, 11, 4, 2, 0, tzinfo=timezone.utc)
ROWS = (datetime(2026, 11, 4, 1, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 3, 7, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 3, 5, 0, tzinfo=timezone.utc))


class _Frozen(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz else NOW.replace(tzinfo=None)


@pytest.fixture
def frozen_rows(client, tmp_db_path, monkeypatch):
    monkeypatch.setattr(wh, "datetime", _Frozen)
    _insert_user(tmp_db_path, user_id="tz-user", tier="free")
    conn = sqlite3.connect(tmp_db_path)
    for ts in ROWS:
        conn.execute(
            "INSERT INTO usage_log (id, user_id, provider, model, input_tokens, output_tokens,"
            " estimated_cost_usd, request_timestamp, response_time_ms, status, call_type)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), "tz-user", "anthropic", "m", 10, 10, 0.01, ts.isoformat(),
             100, "success", "query"))
        conn.execute(
            "INSERT INTO telemetry_events (id, event_type, device_id, user_id, meeting_id,"
            " received_at) VALUES (?,?,?,?,?,?)",
            (str(uuid.uuid4()), "meeting_start", "tz-dev", "tz-user", str(uuid.uuid4()),
             ts.isoformat()))
    conn.commit()
    conn.close()
    return client


def _dash(client, headers):
    r = client.get("/webhooks/admin/dashboard?days=1", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_central_today_counts_the_evening_after_utc_midnight(frozen_rows):
    body = _dash(frozen_rows, CST)
    assert body["usage"]["total_requests"] == 2
    assert body["today"]["requests"] == 2
    assert {d["day"]: d["requests"] for d in body["daily_usage"]} == {"2026-11-03": 2}


def test_no_offset_is_still_utc(frozen_rows):
    body = _dash(frozen_rows, ADMIN)
    assert body["usage"]["total_requests"] == 1
    assert body["today"]["requests"] == 1
    assert {d["day"]: d["requests"] for d in body["daily_usage"]} == {"2026-11-04": 1}


def test_meetings_today_follow_the_operator_clock(frozen_rows):
    r = frozen_rows.get("/webhooks/admin/telemetry/rich?days=1", headers=CST)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kpis"]["meeting_starts"] == 2
    assert {d["day"]: d["meetings"] for d in body["daily"]} == {"2026-11-03": 2}
    r = frozen_rows.get("/webhooks/admin/telemetry/rich?days=1", headers=ADMIN)
    assert r.json()["kpis"]["meeting_starts"] == 1


def test_python_buckets_shift_and_the_offset_is_clamped():
    token = wh._TZ_OFFSET_MIN.set(-360)
    try:
        assert wh._bucket_key("2026-11-04T01:00:00.5+00:00", "day") == "2026-11-03"
        assert wh._bucket_key("2026-11-04T01:00:00+00:00", "hour") == "2026-11-03T19:00:00"
    finally:
        wh._TZ_OFFSET_MIN.reset(token)
    assert wh._bucket_key("2026-11-04T01:00:00+00:00", "day") == "2026-11-04"


@pytest.mark.parametrize("raw,want", [("-360", -360), ("330", 330), ("9999", 840),
                                      ("-9999", -840), ("abc", 0), (None, 0)])
def test_header_parsing(raw, want):
    import asyncio
    # The dependency sets the value in the context it ran in.
    ctx_value = None

    async def run():
        nonlocal ctx_value
        await wh._dashboard_tz(raw)
        ctx_value = wh._tz_offset()
    asyncio.run(run())
    assert ctx_value == want
