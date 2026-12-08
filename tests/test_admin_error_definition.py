"""One definition of "error" on every admin surface (2026-12-08).

Overview counted only status='error'; the Errors tab and Performance counted
every non-success row, including `client_disconnect` (a user who left a
stream). Ruled: error = status NOT IN ('success', 'client_disconnect'), so
timeouts and rate limits count; abandons are reported on their own as
`abandoned`; an error RATE is errors over the rows that reached an outcome.

The seed has one row of every status that matters, so each surface's count
is pinned by a literal and a surface using a different rule fails here.
"""

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from tests.conftest import _insert_user

ADMIN = {"X-Admin-Key": "test-admin-key"}
# 4 successes, 1 error, 1 timeout, 1 rate_limited, 2 abandons = 9 rows.
# errors = 3; abandoned = 2; rate = 3 / (9 - 2) = 0.4286.
STATUSES = (["success"] * 4 + ["error", "timeout", "rate_limited"]
            + ["client_disconnect"] * 2)


def _seed(db_path):
    _insert_user(db_path, user_id="err-u1", tier="pro")
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(db_path)
    for i, st in enumerate(STATUSES):
        conn.execute(
            """INSERT INTO usage_log (id, user_id, provider, model, input_tokens,
                   output_tokens, estimated_cost_usd, request_timestamp,
                   response_time_ms, status, call_type, app_id)
               VALUES (?, ?, 'anthropic', 'm-a', 10, 5, 0.001, ?, 1000, ?, 'query',
                       'shouldersurf')""",
            (str(uuid.uuid4()), "err-u1",
             (now - timedelta(hours=2, minutes=i)).isoformat(), st))
    conn.commit()
    conn.close()


def test_the_definition_and_the_rate():
    from app.routers import webhooks as w
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (status TEXT)")
    for st in STATUSES + ["envelope_retry"]:
        conn.execute("INSERT INTO t VALUES (?)", (st,))
    sql = {r[0] for r in conn.execute("SELECT status FROM t WHERE " + w.SQL_IS_ERROR)}
    assert sql == {"error", "timeout", "rate_limited", "envelope_retry"}
    assert w.error_rate(3, 9, 2) == 0.4286
    assert w.error_rate(0, 2, 2) is None


def test_overview_counts_timeouts_and_reports_abandons(client, tmp_db_path):
    _seed(tmp_db_path)
    r = client.get("/webhooks/admin/dashboard", params={"days": 7}, headers=ADMIN)
    assert r.status_code == 200, r.text[:300]
    u = r.json()["usage"]
    assert (u["total_requests"], u["errors"], u["abandoned"], u["error_rate"]) == (9, 3, 2, 0.4286), u
    day = [d for d in r.json()["daily_usage"] if d["requests"]][-1]
    assert (day["errors"], day["abandoned"]) == (3, 2), day


def test_errors_tab_lists_errors_and_counts_abandons_apart(client, tmp_db_path):
    _seed(tmp_db_path)
    r = client.get("/webhooks/admin/errors", params={"days": 7}, headers=ADMIN)
    body = r.json()
    assert body["total"] == 3
    assert body["by_status"] == {"error": 1, "timeout": 1, "rate_limited": 1}
    assert body["abandoned"] == 2


def test_performance_uses_the_same_definition(client, tmp_db_path):
    _seed(tmp_db_path)
    r = client.get("/webhooks/admin/latency-trends", params={"days": 2, "bucket": "day"},
                   headers=ADMIN)
    cur = r.json()["current"]
    totals = [b for b in r.json()["buckets"] if b["total"]]
    assert sum(b["errors"] for b in totals) == 3
    assert sum(b["abandoned"] for b in totals) == 2
    assert cur["error_rate"] == 0.4286, cur
