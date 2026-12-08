"""QA (qa-backend, round 4): what an account delete leaves behind."""
import sqlite3
from pathlib import Path

from tests.test_share_audio import HDRS, _bundle

SS = {"X-App-ID": "shouldersurf"}


def _q(path, sql, *a):
    c = sqlite3.connect(path)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def _share(client, user, extra):
    r = client.post("/v1/shares", content=_bundle(),
                    headers={**user["headers"], **HDRS, **extra})
    assert r.status_code == 200, r.text
    return r.json()["url"].rsplit("/", 1)[1]


def test_full_delete_removes_share_audio_sidecars(client, pro_user, tmp_db_path):
    token = _share(client, pro_user, SS)
    assert client.get(f"/s/{token}/audio/0").status_code == 200
    archive = _q(tmp_db_path, "SELECT storage_path FROM meeting_shares WHERE token=?", token)[0][0]
    side = Path(archive + ".audio0.m4a")
    assert side.exists()
    r = client.post("/v1/account/delete", json={}, headers={**pro_user["headers"], **SS})
    assert r.status_code == 200, r.text
    assert not Path(archive).exists()
    assert not side.exists(), "the deleted account's meeting audio is still on disk"


def test_last_app_delete_takes_shares_made_under_another_app_tag(client, pro_user, tmp_db_path):
    """A share stored under a different app_id than the deleting app (no
    X-App-ID, or a legacy NULL row) survives a scoped delete, even when that
    delete removes the account itself, and the public page keeps serving."""
    token = _share(client, pro_user, {})
    tag = _q(tmp_db_path, "SELECT app_id FROM meeting_shares WHERE token=?", token)[0][0]
    print("share app_id without X-App-ID:", tag)
    r = client.post("/v1/account/delete", json={}, headers={**pro_user["headers"], **SS})
    assert r.status_code == 200, r.text
    assert _q(tmp_db_path, "SELECT COUNT(*) FROM users WHERE id=?", pro_user["user_id"])[0][0] == 0
    page = client.get(f"/s/{token}")
    assert page.status_code == 410, f"share page still {page.status_code} after the account is gone"


def test_last_app_delete_sweeps_null_app_rows(client, pro_user, tmp_db_path):
    uid = pro_user["user_id"]
    c = sqlite3.connect(tmp_db_path)
    c.execute("""INSERT INTO usage_log (id, user_id, provider, model, input_tokens, output_tokens,
                 estimated_cost_usd, request_timestamp, response_time_ms, status, app_id)
                 VALUES ('legacy-1', ?, 'anthropic', 'm', 1, 1, 0, '2026-01-01T00:00:00+00:00', 1,
                 'success', NULL)""", (uid,))
    c.commit()
    c.close()
    r = client.post("/v1/account/delete", json={}, headers={**pro_user["headers"], **SS})
    assert r.status_code == 200
    assert _q(tmp_db_path, "SELECT COUNT(*) FROM users WHERE id=?", uid)[0][0] == 0
    left = _q(tmp_db_path, "SELECT COUNT(*) FROM usage_log WHERE user_id=?", uid)[0][0]
    assert left == 0, f"{left} usage_log rows of a deleted account survive"
