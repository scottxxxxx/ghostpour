"""A degraded recall is an INCIDENT, not a log line (2026-08-24: every
Free people-scoped recall had 500'd silently for eleven days)."""
import sqlite3
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.services import context_quilt as cq

SYS = "You are a meeting assistant.\n\n{{context_quilt}}"


def _chat(client, user, meta):
    return client.post("/v1/chat", json={
        "provider": "anthropic", "model": "auto", "system_prompt": SYS,
        "user_content": "What did we decide?", "context_quilt": True,
        "metadata": {"call_type": "query", "prompt_mode": "ProjectChat", **meta}},
        headers=user["headers"])


def _incidents(db_path):
    return sqlite3.connect(db_path).execute(
        "SELECT subject, resolved_at FROM alert_incidents WHERE category='cq_recall_degraded' ORDER BY id"
    ).fetchall()


@pytest.mark.anyio
async def test_recall_degrade_result_names_reason_and_scope(app_env):
    """The service-level contract the route relies on: a 5xx from CQ
    comes back as a result carrying `degraded` and `recall_scope`."""
    from app.config import get_settings
    if not get_settings().cq_base_url:
        pytest.skip("cq_base_url not configured in test env")
    req = httpx.Request("POST", "https://cq.test/v1/recall")
    resp = httpx.Response(500, request=req)
    with patch("httpx.AsyncClient.post", new=AsyncMock(side_effect=httpx.HTTPStatusError("500", request=req, response=resp))):
        out = await cq.recall("u1", "hello", metadata={"recall_scope": "people"})
    assert out["degraded"] == "error" and out["recall_scope"] == "people"
    assert out["context"] == "" and out["patch_count"] == 0
    with patch("httpx.AsyncClient.post", new=AsyncMock(side_effect=httpx.ReadTimeout("slow", request=req))):
        out = await cq.recall("u1", "hello", metadata={})
    assert out["degraded"] == "timeout" and out["recall_scope"] == "full"


def test_degraded_recall_opens_an_incident_and_a_healthy_one_resolves_it(client_with_cq, pro_user, mock_cq, tmp_db_path):
    mock_cq["recall"].return_value = {"context": "", "matched_entities": [], "patch_count": 0,
                                      "degraded": "error", "degraded_error": "500", "recall_scope": "full"}
    r = _chat(client_with_cq, pro_user, {"project_id": "p1"})
    assert r.status_code == 200, r.text            # the turn still answers
    rows = _incidents(tmp_db_path)
    assert rows == [("scope=full", None)]           # one OPEN incident for this scope
    # Same scope again: still one incident (dedup by fingerprint), still open.
    _chat(client_with_cq, pro_user, {"project_id": "p1"})
    assert _incidents(tmp_db_path) == [("scope=full", None)]
    # Healthy recall heals it.
    mock_cq["recall"].return_value = {"context": "ctx", "matched_entities": [], "patch_count": 1, "recall_scope": "full"}
    _chat(client_with_cq, pro_user, {"project_id": "p1"})
    rows = _incidents(tmp_db_path)
    assert len(rows) == 1 and rows[0][1] is not None


def test_scopes_are_separate_incidents(client_with_cq, pro_user, mock_cq, tmp_db_path):
    mock_cq["recall"].return_value = {"context": "", "matched_entities": [], "patch_count": 0,
                                      "degraded": "error", "recall_scope": "people"}
    _chat(client_with_cq, pro_user, {"project_id": "p1"})
    mock_cq["recall"].return_value = {"context": "ok", "matched_entities": [], "patch_count": 2, "recall_scope": "full"}
    _chat(client_with_cq, pro_user, {"project_id": "p1"})
    rows = _incidents(tmp_db_path)
    assert [r[0] for r in rows] == ["scope=people"] and rows[0][1] is None  # full healing does not close people


# --- the email follows the pattern, not the single event (2026-12-08) ---------
#
# Six emails in 30 days, each for one slow recall that healed on the next
# call. The incident row is still written every time; the email waits for
# 3 in a row, or 5 in 24 hours, and then at most one per scope per 6 hours.

DEGRADED = {"context": "", "matched_entities": [], "patch_count": 0,
            "degraded": "timeout", "recall_scope": "full"}
HEALTHY = {"context": "ctx", "matched_entities": [], "patch_count": 1, "recall_scope": "full"}


@pytest.fixture
def alert_emails(client_with_cq, tmp_db_path):
    """One subscribed recipient and a patched sender; yields the mock."""
    import uuid
    from app.services.email_send import SendResult
    con = sqlite3.connect(tmp_db_path)
    con.execute(
        "INSERT INTO alert_recipients (id, email, display_name, active, categories, created_at, updated_at) "
        "VALUES (?, 'ops@example.test', NULL, 1, NULL, '2026-12-08T00:00:00+00:00', '2026-12-08T00:00:00+00:00')",
        (str(uuid.uuid4()),))
    con.commit()
    con.close()
    with patch("app.services.alerting.send_email",
               new=AsyncMock(return_value=SendResult(sent=True, resend_id="t", status_code=200))) as m:
        yield m


def _recall(client, user, mock_cq, result):
    mock_cq["recall"].return_value = dict(result)
    assert _chat(client, user, {"project_id": "p1"}).status_code == 200


def test_one_slow_recall_is_recorded_but_not_emailed(client_with_cq, pro_user, mock_cq, tmp_db_path, alert_emails):
    _recall(client_with_cq, pro_user, mock_cq, DEGRADED)
    assert _incidents(tmp_db_path) == [("scope=full", None)]     # still on the dashboard
    assert alert_emails.await_count == 0
    _recall(client_with_cq, pro_user, mock_cq, HEALTHY)
    _recall(client_with_cq, pro_user, mock_cq, DEGRADED)         # the 12-06 shape: two in a day, healed between
    assert alert_emails.await_count == 0


def test_three_in_a_row_emails_once(client_with_cq, pro_user, mock_cq, tmp_db_path, alert_emails):
    _recall(client_with_cq, pro_user, mock_cq, DEGRADED)
    _recall(client_with_cq, pro_user, mock_cq, DEGRADED)
    assert alert_emails.await_count == 0
    _recall(client_with_cq, pro_user, mock_cq, DEGRADED)
    assert alert_emails.await_count == 1
    assert "3 recalls in a row degraded" in alert_emails.await_args.kwargs["html"]
    _recall(client_with_cq, pro_user, mock_cq, DEGRADED)         # still down: same incident, no second email
    assert alert_emails.await_count == 1
    assert len(_incidents(tmp_db_path)) == 1


def test_five_in_a_day_emails_even_when_each_one_heals(client_with_cq, pro_user, mock_cq, tmp_db_path, alert_emails):
    for _ in range(4):
        _recall(client_with_cq, pro_user, mock_cq, DEGRADED)
        _recall(client_with_cq, pro_user, mock_cq, HEALTHY)
    assert alert_emails.await_count == 0
    _recall(client_with_cq, pro_user, mock_cq, DEGRADED)
    assert alert_emails.await_count == 1
    assert "5 recalls degraded in 24 hours" in alert_emails.await_args.kwargs["html"]
    _recall(client_with_cq, pro_user, mock_cq, HEALTHY)
    _recall(client_with_cq, pro_user, mock_cq, DEGRADED)         # sixth, a fresh incident inside the cooldown
    assert alert_emails.await_count == 1


def test_a_slow_lane_outage_still_emails_after_the_incident_auto_resolved(
        client_with_cq, pro_user, mock_cq, tmp_db_path, alert_emails):
    """The streak is counted from the observations, not from the incident's
    own counter: a lane with a recall every 40 minutes has its incident
    auto-resolved (30 quiet minutes) between failures, and a counter that
    reset with it would never reach 3."""
    for _ in range(2):
        _recall(client_with_cq, pro_user, mock_cq, DEGRADED)
        con = sqlite3.connect(tmp_db_path)
        con.execute("UPDATE alert_incidents SET resolved_at = '2026-12-08T00:00:00+00:00' WHERE resolved_at IS NULL")
        con.commit()
        con.close()
    assert alert_emails.await_count == 0
    _recall(client_with_cq, pro_user, mock_cq, DEGRADED)
    assert alert_emails.await_count == 1
