"""QA r6 on #1350 at 1ac6db93: a failed applied mark keeps guarding the ordering."""
import sqlite3

import pytest

from tests.test_assn_order_and_dedupe import _n, _post, _row, _user



@pytest.fixture(autouse=True)
def _clean_sets():
    import app.routers.apple_webhooks as W
    W._PENDING_RELEASE.clear(); W._PENDING_MARK.clear()
    yield
    W._PENDING_RELEASE.clear(); W._PENDING_MARK.clear()


def _state(db, key):
    c = sqlite3.connect(db)
    try:
        r = c.execute("SELECT state FROM apple_notification_log WHERE notification_uuid=?", (key,)).fetchone()
        return r[0] if r else "<none>"
    finally:
        c.close()

def test_mark_applied_failing_loses_the_ordering_guard(client, tmp_db_path, monkeypatch):
    """The upgrade commits, then marking 'applied' hits the lock. Apple got
    200 and never redelivers, so the row stays 'claimed' forever, and the
    ordering MAX no longer counts it: a late older EXPIRED takes the plan."""
    import app.routers.apple_webhooks as W
    otid = "6200000000000006"
    uid = _user(tmp_db_path, "free", otid)
    real_mark = W._mark_applied
    calls = {"n": 0}

    async def mark_locked(db, key):
        calls["n"] += 1
        if calls["n"] == 1:
            orig_execute = db.execute
            async def boom(*a, **k):
                raise sqlite3.OperationalError("database is locked")
            db.execute = boom
            try:
                return await real_mark(db, key)
            finally:
                db.execute = orig_execute
        return await real_mark(db, key)
    monkeypatch.setattr(W, "_mark_applied", mark_locked)
    r1 = _post(client, monkeypatch, _n("SUBSCRIBED", otid, subtype="RESUBSCRIBE",
                                       signed_ms=1_800_000_000_000, uuid_="s-resub"))
    assert r1.status_code == 200 and r1.json()["action"] == "upgraded"
    print("STATE after a failed mark:", _state(tmp_db_path, "s-resub"))
    r2 = _post(client, monkeypatch, _n("EXPIRED", otid, subtype="VOLUNTARY",
                                       expires_ms=1_799_000_000_000,
                                       signed_ms=1_799_000_000_000, uuid_="s-late"))
    print("LATE", r2.json())
    assert _row(tmp_db_path, uid)[0] == "plus", "late older EXPIRED took the plan"


def test_a_failed_mark_is_retried_until_the_row_reads_applied(client, tmp_db_path, monkeypatch):
    import time

    import app.routers.apple_webhooks as W
    monkeypatch.setattr(W, "_RELEASE_RETRY_DELAYS", (0.01, 0.01))
    real_write = W._write_applied
    calls = {"n": 0}

    async def flaky(db, key):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        await real_write(db, key)
    monkeypatch.setattr(W, "_write_applied", flaky)
    otid = "6300000000000006"
    _user(tmp_db_path, "free", otid)
    note = _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000, uuid_="s-mark")
    assert _post(client, monkeypatch, note).json()["action"] == "upgraded"
    assert _post(client, monkeypatch, note).json()["action"] == "duplicate"   # while pending
    deadline = time.time() + 5
    while time.time() < deadline and _state(tmp_db_path, "s-mark") != "applied":
        time.sleep(0.05)
    assert _state(tmp_db_path, "s-mark") == "applied"
    assert "s-mark" not in W._PENDING_MARK
