"""/admin/digest: what changed in the last 24 h (or since the last visit)
against the window of the same length before it (2026-12-08).

Each line has a row inside the window, a row in the prior window and a row
outside both, so a wrong boundary changes a number."""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services.admin_digest import window
from tests.conftest import _insert_user

ADMIN = {"X-Admin-Key": "test-admin-key"}
SS_PLUS = "com.weirtech.shouldersurf.sub.plus.monthly"
TR_SUB = "com.weirtech.techrehearsal.sub.monthly"


def test_window_defaults_to_a_day_and_clamps():
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    assert window(now, None) == (now - timedelta(hours=24), now - timedelta(hours=48))
    assert window(now, now - timedelta(days=90))[0] == now - timedelta(days=30)
    assert window(now, now - timedelta(minutes=5))[0] == now - timedelta(hours=1)


def _seed(db_path):
    for uid in ("a", "b", "c", "x"):
        _insert_user(db_path, user_id=uid, tier="plus")
    now = datetime.now(timezone.utc)
    cur, prior, old = (now - timedelta(hours=2)).isoformat(), (now - timedelta(hours=30)).isoformat(), \
        (now - timedelta(days=5)).isoformat()
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE users SET exclude_from_stats = 1 WHERE id = 'x'")

    def ev(uid, event, product, ts, subtype=None, env="Production"):
        conn.execute(
            "INSERT INTO subscription_events (id, user_id, event_type, subtype, product_id, environment,"
            " source, effective_at, recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), uid, event, subtype, product, env, "assn", ts, ts))
    ev("a", "subscribed", SS_PLUS, cur)
    ev("b", "subscribed", TR_SUB, cur)
    ev("b", "subscribed", TR_SUB, cur)            # same account twice: one subscriber
    ev("c", "subscribed", SS_PLUS, prior)
    ev("c", "subscribed", SS_PLUS, cur, env="Sandbox")
    ev("a", "subscribed", SS_PLUS, old)
    ev("c", "renewal_status_changed", SS_PLUS, cur, subtype="AUTO_RENEW_DISABLED")
    ev("c", "renewal_status_changed", SS_PLUS, cur, subtype="AUTO_RENEW_ENABLED")
    ev("a", "refunded", SS_PLUS, prior)

    def call(uid, app, cost, ts, status="success"):
        conn.execute(
            "INSERT INTO usage_log (id, user_id, provider, model, input_tokens, output_tokens,"
            " estimated_cost_usd, request_timestamp, response_time_ms, status, app_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), uid, "anthropic", "m", 1, 1, cost, ts, 10, status, app))
    for i in range(20):                            # 20 calls now, 4 errors: 20%
        call("a", "shouldersurf", 0.10, cur, "error" if i < 4 else "success")
    call("a", "shouldersurf", 0.0, cur, "client_disconnect")   # out of both sides of the rate
    call("a", "shouldersurf", 0.0, cur, "envelope_retry")      # #1313: a retried call, not a turn
    call("a", "shouldersurf", 0.0, cur, "envelope_retry_failed")   # #1313: an error
    for i in range(20):                            # 20 calls before, 1 error: 5%
        call("a", "shouldersurf", 0.01, prior, "error" if i < 1 else "success")
    call("b", "techrehearsal", 3.00, cur)          # spike: none before
    call("x", "n400", 50.00, cur, "error")         # excluded account: no spike, not in the rate
    call("a", "shouldersurf", 99.0, old)           # outside both windows

    def tel(version, device, ts, app="shouldersurf"):
        conn.execute("INSERT INTO telemetry_events (id, event_type, device_id, app_version, received_at, app_id)"
                     " VALUES (?,?,?,?,?,?)", (str(uuid.uuid4()), "app_start", device, version, ts, app))
    tel("1.20", "d1", old)
    tel("1.20", "d2", cur)
    tel("1.21", "d1", cur)
    tel("1.21", "d2", cur)
    tel("3.0", "d9", cur, "n400")                  # another app's new build
    conn.commit()
    conn.close()


@pytest.fixture
def seeded(client, tmp_db_path):
    _seed(tmp_db_path)
    return client


def _items(client, q=""):
    r = client.get("/webhooks/admin/digest" + q, headers=ADMIN)
    assert r.status_code == 200, r.text
    return {i["kind"]: i for i in r.json()["items"]}, r.json()


def test_each_line_counts_its_window(seeded):
    items, body = _items(seeded)
    assert body["hours"] == 24.0 and not body["quiet"]
    assert (items["subscribers"]["value"], items["subscribers"]["prior"]) == (2, 1)
    assert items["subscribers"]["text"] == "2 new subscribers, up from 1."
    assert items["cancellations"]["value"] == 1
    assert items["cancellations"]["text"] == "1 subscriber turned off auto-renew, up from 0."
    assert (items["refunds"]["value"], items["refunds"]["prior"]) == (0, 1)
    assert items["refunds"]["tone"] == "neutral"
    # 5 errors (4 plus the retry that failed) over the 22 rows that stand
    # for a turn (21 SS, 1 TR); the abandon and the envelope_retry row are
    # in neither side, as #1313's rule says, and the stats-excluded
    # account's failed N-400 call is left out, as Overview and cost do.
    assert (items["error_rate"]["value"], items["error_rate"]["prior"]) == (0.2273, 0.05)
    assert items["error_rate"]["text"] == "Error rate rose to 22.7% from 5.0% over 22 calls."
    # TR $3.00 from none is the biggest spike; SS $2.00 from $0.20 is one too.
    spikes = [i for i in body["items"] if i["kind"] == "cost_spike"]
    assert [i["app"] for i in spikes] == ["techrehearsal", "shouldersurf"]
    assert "n400" not in [i["app"] for i in spikes], "the excluded account's cost is left out"
    assert spikes[0]["text"] == "Tech Rehearsal AI cost $3.00, with none the window before."
    assert spikes[1]["text"] == "Shoulder Surf AI cost $2.00, 10.0 times the $0.20 before."
    assert items["app_versions"]["value"] == ["1.21", "3.0"]
    assert items["app_versions"]["text"] == "New app versions seen: 1.21 on 2 devices, 3.0 on 1 device."


def test_no_sentence_uses_a_dash(seeded):
    items, _ = _items(seeded)
    for i in items.values():
        assert "—" not in i["text"] and "–" not in i["text"] and " - " not in i["text"]


def test_the_app_filter_narrows_subscriptions_and_usage(seeded):
    items, _ = _items(seeded, "?app=shouldersurf")
    assert items["subscribers"]["value"] == 1      # only a's SS plan; b's is Tech Rehearsal
    assert items["cost_spike"]["app"] == "shouldersurf"   # TR's spike is another app
    assert items["app_versions"]["value"] == ["1.21"], "telemetry carries app_id, so N-400's build is left out"
    assert items["app_versions"]["text"] == "New app version seen: 1.21 on 2 devices."


def test_since_sets_the_window_and_a_bad_since_is_refused(seeded):
    since = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    _, body = _items(seeded, "?since=" + since.replace("+", "%2B"))
    assert body["hours"] == 3.0
    r = seeded.get("/webhooks/admin/digest?since=yesterday", headers=ADMIN)
    assert r.status_code == 422


def test_admin_key_required(client):
    assert client.get("/webhooks/admin/digest", headers={"X-Admin-Key": "nope"}).status_code in (401, 403)


# --- the page ---------------------------------------------------------------

import json  # noqa: E402

from tests.test_admin_load_path import _extract, _node  # noqa: E402


def test_page_escapes_each_sentence_and_names_the_tone():
    js = _extract("esc") + _extract("_digestHtml") + "console.log(JSON.stringify([" + \
        "_digestHtml(" + json.dumps({"items": [
            {"tone": "bad", "text": "<img src=x> AI cost $3.00."},
            {"tone": "neutral", "text": "New app version seen: 1.21."}]}) + "), _digestHtml({items: []})]));"
    full, quiet = _node(js)
    assert "<img" not in full and "&lt;img" in full
    assert '<li class="bad"><span class="sr-only">worse: </span>' in full
    assert '<li class="neutral">New app' in full
    assert "Quiet: nothing moved" in quiet


def test_last_visit_storage_is_guarded():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "app" / "static" / "admin.html").read_text()
    block = html.split("(function readLastVisit() {", 1)[1].split("})();", 1)[0]
    assert block.strip().startswith("try {") and "catch (e)" in block
    assert "try { localStorage.setItem('gp-admin-digest-mode'" in _extract("setDigestMode")
