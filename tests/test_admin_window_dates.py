"""An N-day dashboard window covers exactly N dates: today and the N - 1
before it (QA round 1, D3).

Every windowed admin query started at `date('now', '-N days')`, which is
midnight UTC N full days before today. "Today" therefore showed yesterday
and today (the Today cards said 20 requests, the Today period 84), and
"Last 7 days" drew eight daily bars. The rows below sit one minute on each
side of the window's first midnight, so a window one day too wide or one
day too narrow both fail.
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.routers.webhooks import _since_days, _window_start
from tests.conftest import _insert_user

ADMIN = {"X-Admin-Key": "test-admin-key"}


def test_helpers_name_today_and_the_dates_before_it():
    assert _since_days(1) == "-0 days"
    assert _since_days(7) == "-6 days"
    assert _since_days(0) == "-0 days", "a zero window is still today"
    now = datetime(2026, 12, 8, 15, 30, tzinfo=timezone.utc)
    assert _window_start(now, 1) == datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert _window_start(now, 7) == datetime(2026, 12, 2, tzinfo=timezone.utc)


def _row(conn, ts: datetime, user="win-user"):
    conn.execute(
        "INSERT INTO usage_log (id, user_id, provider, model, input_tokens, output_tokens,"
        " estimated_cost_usd, request_timestamp, response_time_ms, status, call_type)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (str(uuid.uuid4()), user, "anthropic", "m", 10, 10, 0.01, ts.isoformat(), 100,
         "success", "query"))


@pytest.fixture
def boundary_rows(client, tmp_db_path):
    _insert_user(tmp_db_path, user_id="win-user", tier="free")
    now = datetime.now(timezone.utc)
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    conn = sqlite3.connect(tmp_db_path)
    # Today: 1 row (no later than now, so it holds just after midnight too).
    _row(conn, max(today0, now - timedelta(seconds=30)))
    # Yesterday, one minute before today's midnight: outside "Today".
    _row(conn, today0 - timedelta(minutes=1))
    # First minute of the 7-date window (6 dates back): inside "Last 7 days".
    _row(conn, today0 - timedelta(days=6) + timedelta(minutes=1))
    # Last minute of the date before it: outside "Last 7 days".
    _row(conn, today0 - timedelta(days=6) - timedelta(minutes=1))
    conn.commit()
    conn.close()
    return now


def _total(client, days):
    r = client.get(f"/webhooks/admin/dashboard?days={days}", headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()["usage"]["total_requests"]


def test_today_is_today_only(client, boundary_rows):
    assert _total(client, 1) == 1


def test_last_seven_days_is_seven_dates(client, boundary_rows):
    # today, yesterday, and the first minute of the 7th date back
    assert _total(client, 7) == 3


def test_daily_series_has_one_bucket_per_date(client, boundary_rows):
    r = client.get("/webhooks/admin/latency-trends?days=7&bucket=day", headers=ADMIN)
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["buckets"]) == 7, [b.get("t") or b for b in body["buckets"]][:10]
    start = _window_start(boundary_rows, 7)
    assert body["window"]["from"].startswith(start.date().isoformat())


# QA round 3: Email stats/events and Help and learning used rolling
# `datetime('now', '-N days')` windows, N full days back from now, which
# reach into an (N+1)th date. They now start at the same first midnight.

def _boundary_times():
    now = datetime.now(timezone.utc)
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return (max(today0, now - timedelta(seconds=30)), today0 - timedelta(minutes=1))


def test_email_stats_and_events_cover_n_dates(client, tmp_db_path):
    inside, outside = _boundary_times()
    conn = sqlite3.connect(tmp_db_path)
    for ts in (inside, outside):
        conn.execute("INSERT INTO email_events (id, event_type, recipient, payload, received_at)"
                     " VALUES (?,?,?,?,?)", (str(uuid.uuid4()), "delivered", "a@test.com", "{}",
                                             ts.isoformat()))
    conn.commit()
    conn.close()
    ev = client.get("/webhooks/admin/email/events?days=1", headers=ADMIN)
    assert ev.status_code == 200, ev.text
    assert ev.json()["total"] == 1
    st = client.get("/webhooks/admin/email/stats?days=1", headers=ADMIN)
    assert st.status_code == 200, st.text
    assert '"delivered": 1' in st.text.replace("'", '"') or st.json().get("by_type", {}).get("delivered") == 1, st.text


_HELP = ('{"duration_ms": 1000, "entry": "settings", "searched": false, "asked": false,'
         ' "whats_new_opened": false, "articles": [], "searches": []}')


def test_help_tour_counts_n_dates(client, tmp_db_path):
    inside, outside = _boundary_times()
    conn = sqlite3.connect(tmp_db_path)
    for ts in (inside, outside):
        conn.execute("INSERT INTO help_tour_events (id, event_type, device_id, received_at, payload)"
                     " VALUES (?,?,?,?,?)", (str(uuid.uuid4()), "help_viewed", "dev-1",
                                             ts.isoformat(), _HELP))
    conn.commit()
    conn.close()
    r = client.get("/webhooks/admin/telemetry/help-tour?days=1", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["help"]["views"] == 1
