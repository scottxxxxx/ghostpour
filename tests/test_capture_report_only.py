"""Report-only capture: the transcript is stored, CQ is never called.

SS, 2026-12-01 (Scott approved in SS's chat). An anonymous account that
bought a Shoulder Surf plan got no meeting report: the client never
captures for an account that never chose memory, and a report reads the
`meeting_transcripts` row that only a capture writes. A paid feature that
does not work until you sign in is the 5.1.1(v) shape Apple rejected 1.18
for.

Two independent triggers. The anonymous JWT is the server's half and holds
whatever the client sends; `metadata.memory` is the client's half. Before
this, nothing on the server stopped an anonymous capture from reaching CQ:
the tier gate decided, and an anonymous Pro account resolved to "capture".
"""
import sqlite3

import pytest

from tests.conftest import _insert_user, _jwt_token

MEETING = "m-report-only-1"
TRANSCRIPT = "Dana: the deposit goes out Friday."
REPORT_ONLY = {"status": "report_only", "forwarded_to_cq": False, "stored": True}


def _user(db_path, user_id, tier, anonymous):
    _insert_user(db_path, user_id=user_id, tier=tier, monthly_limit=5.10)
    if anonymous:
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE users SET apple_sub = ?, email = NULL, display_name = NULL WHERE id = ?",
                     (f"anonymous:{user_id}", user_id))
        conn.commit(); conn.close()
    return {"Authorization": f"Bearer {_jwt_token(user_id)}"}


def _post(client, headers, metadata=None, meeting_id=MEETING, **extra):
    body = {"transcript": TRANSCRIPT, **extra}
    if meeting_id:
        body["meeting_id"] = meeting_id
    if metadata is not None:
        body["metadata"] = metadata
    return client.post("/v1/capture-transcript", json=body, headers=headers)


def _rows(db_path, user_id):
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT meeting_id, transcript FROM meeting_transcripts WHERE user_id = ?",
                        (user_id,)).fetchall()
    conn.close()
    return rows


# --- the server's half: an anonymous JWT never reaches CQ ----------------

@pytest.mark.parametrize("tier", ["plus", "pro", "free"])
@pytest.mark.parametrize("metadata", [None, {}, {"memory": True}, {"memory": False}],
                         ids=["no-metadata", "empty", "memory-true", "memory-false"])
def test_an_anonymous_account_is_never_forwarded(client_with_cq, mock_cq, tmp_db_path, tier, metadata):
    """Pro is the row that failed before: its tier gate says capture."""
    uid = f"anon-{tier}"
    resp = _post(client_with_cq, _user(tmp_db_path, uid, tier, anonymous=True), metadata)
    assert resp.status_code == 200
    assert resp.json() == {**REPORT_ONLY, "reason": "anonymous_account"}
    assert mock_cq["capture"].await_count == 0
    assert _rows(tmp_db_path, uid) == [(MEETING, TRANSCRIPT)]


def test_the_same_request_from_a_signed_in_pro_account_is_forwarded(client_with_cq, mock_cq, tmp_db_path):
    """The control. Without it every test above passes on a route that
    forwards nothing for anyone."""
    resp = _post(client_with_cq, _user(tmp_db_path, "apple-pro", "pro", anonymous=False))
    assert resp.json() == {"status": "queued"}
    assert "forwarded_to_cq" not in resp.json()
    assert mock_cq["capture"].await_count == 1
    assert _rows(tmp_db_path, "apple-pro") == [(MEETING, TRANSCRIPT)]


# --- the client's half: metadata.memory ----------------------------------

@pytest.mark.parametrize("value", [False, None, "false", 0, "true", 1],
                         ids=["false", "null", "str-false", "zero", "str-true", "one"])
def test_only_a_json_true_keeps_memory_on(client_with_cq, mock_cq, tmp_db_path, value):
    resp = _post(client_with_cq, _user(tmp_db_path, "apple-pro", "pro", anonymous=False),
                 {"memory": value})
    assert resp.json() == {**REPORT_ONLY, "reason": "memory_off_by_client"}
    assert mock_cq["capture"].await_count == 0
    assert _rows(tmp_db_path, "apple-pro") == [(MEETING, TRANSCRIPT)]


def test_memory_true_from_a_signed_in_account_changes_nothing(client_with_cq, mock_cq, tmp_db_path):
    resp = _post(client_with_cq, _user(tmp_db_path, "apple-pro", "pro", anonymous=False),
                 {"memory": True})
    assert resp.json() == {"status": "queued"}
    assert mock_cq["capture"].await_count == 1


def test_the_key_is_read_at_the_top_level_too(client_with_cq, mock_cq, tmp_db_path):
    """get_meta falls back to a top-level field, as it does for user_label."""
    resp = _post(client_with_cq, _user(tmp_db_path, "apple-pro", "pro", anonymous=False), memory=False)
    assert resp.json()["forwarded_to_cq"] is False
    assert mock_cq["capture"].await_count == 0


# --- what the path must not do --------------------------------------------

def test_report_only_does_not_spend_the_free_memory_quota(client_with_cq, mock_cq, tmp_db_path):
    headers = _user(tmp_db_path, "apple-free", "free", anonymous=False)
    _post(client_with_cq, headers, {"memory": False})
    conn = sqlite3.connect(tmp_db_path)
    used = conn.execute("SELECT memory_used_this_period FROM users WHERE id = 'apple-free'").fetchone()[0]
    conn.close()
    assert not used
    # And the quota is still there for a real capture afterwards.
    assert _post(client_with_cq, headers, meeting_id="m-2").json() == {"status": "queued"}
    assert mock_cq["capture"].await_count == 1


def test_without_a_meeting_id_nothing_is_stored_and_the_echo_says_so(client_with_cq, mock_cq, tmp_db_path):
    resp = _post(client_with_cq, _user(tmp_db_path, "anon-plus", "plus", anonymous=True), meeting_id=None)
    assert resp.json() == {"status": "report_only", "forwarded_to_cq": False,
                           "stored": False, "reason": "anonymous_account"}
    assert _rows(tmp_db_path, "anon-plus") == []


def test_a_word_correction_from_an_anonymous_account_replaces_the_row_and_stops(
        client_with_cq, mock_cq, tmp_db_path):
    headers = _user(tmp_db_path, "anon-plus", "plus", anonymous=True)
    _post(client_with_cq, headers)
    resp = client_with_cq.post(
        "/v1/capture-transcript", json={"transcript": "corrected", "meeting_id": MEETING},
        headers={**headers, "X-CZ-Recovery": "word-correction"})
    assert resp.json() == {**REPORT_ONLY, "reason": "anonymous_account"}
    assert mock_cq["capture"].await_count == 0
    assert _rows(tmp_db_path, "anon-plus") == [(MEETING, "corrected")]
