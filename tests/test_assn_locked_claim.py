"""An Apple notification whose processing fails on a locked database is
applied on Apple's redelivery (QA r6, MED-HIGH).

Before: the claim was committed first, processing hit "database is locked",
the release hit the same lock, was only logged, and Apple's redelivery was
answered "duplicate", so a paid SUBSCRIBED never upgraded anyone. Now a
failed release is remembered and retried in the background, and until it
lands a redelivery is processed rather than deduped.
"""
import asyncio
import sqlite3
import threading
import time

import pytest

from tests.test_assn_order_and_dedupe import _n, _post, _row, _user


@pytest.fixture(autouse=True)
def _clean_pending(monkeypatch):
    import app.routers.apple_webhooks as W
    W._PENDING_RELEASE.clear(); W._PENDING_MARK.clear()
    yield
    W._PENDING_RELEASE.clear(); W._PENDING_MARK.clear()


def _hold_write_lock(db_path, seconds):
    ready = threading.Event()

    def run():
        c = sqlite3.connect(db_path, timeout=30, isolation_level=None)
        c.execute("BEGIN IMMEDIATE")
        ready.set()
        time.sleep(seconds)
        c.execute("ROLLBACK")
        c.close()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    ready.wait(10)
    return t


def _claims(db_path, key):
    c = sqlite3.connect(db_path)
    try:
        return c.execute("SELECT COUNT(*) FROM apple_notification_log WHERE notification_uuid=?",
                         (key,)).fetchone()[0]
    finally:
        c.close()


def test_a_real_lock_past_the_busy_timeout_is_applied_on_apples_retry(
        client, tmp_db_path, monkeypatch):
    """QA's repro, verbatim in shape: a real second writer holds the lock past
    the 5 s busy timeout, so processing AND the release both fail."""
    import app.routers.apple_webhooks as W
    otid = "4100000000000004"
    uid = _user(tmp_db_path, "free", otid)
    real = W._upgrade_to_tier
    holder = {}

    async def locked(db, *a, **k):
        holder["t"] = _hold_write_lock(tmp_db_path, 6.5)
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(W, "_upgrade_to_tier", locked)
    note = _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000, uuid_="u-locked")
    r1 = _post(client, monkeypatch, note)
    assert r1.status_code == 500          # non-2xx, so Apple redelivers
    holder["t"].join(15)

    monkeypatch.setattr(W, "_upgrade_to_tier", real)
    r2 = _post(client, monkeypatch, note)
    assert r2.status_code == 200, r2.text
    assert r2.json().get("action") != "duplicate", r2.json()
    assert _row(tmp_db_path, uid)[0] == "plus", (r2.json(), "paid, never upgraded")

    r3 = _post(client, monkeypatch, note)  # once applied, a genuine duplicate is deduped
    assert r3.json().get("action") == "duplicate", r3.json()


def test_a_failed_release_is_retried_in_the_background_until_it_lands(
        client, tmp_db_path, monkeypatch):
    import app.routers.apple_webhooks as W
    monkeypatch.setattr(W, "_RELEASE_RETRY_DELAYS", (0.01, 0.01, 0.01))
    real_delete = W._delete_claim
    fails = {"n": 2}   # the request's release and the first background try fail

    async def flaky_delete(db, key):
        if fails["n"] > 0:
            fails["n"] -= 1
            raise sqlite3.OperationalError("database is locked")
        await real_delete(db, key)
    monkeypatch.setattr(W, "_delete_claim", flaky_delete)

    async def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(W, "_upgrade_to_tier", boom)
    otid = "4300000000000004"
    _user(tmp_db_path, "free", otid)
    r1 = _post(client, monkeypatch, _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000,
                                       uuid_="u-bg"))
    assert r1.status_code == 500
    deadline = time.time() + 5
    while time.time() < deadline and (_claims(tmp_db_path, "u-bg") or "u-bg" in W._PENDING_RELEASE):
        time.sleep(0.05)
    assert _claims(tmp_db_path, "u-bg") == 0, "the background retry never released the claim"
    assert "u-bg" not in W._PENDING_RELEASE
    assert fails["n"] == 0


def test_a_redelivery_before_the_release_lands_is_processed_not_deduped(
        client, tmp_db_path, monkeypatch):
    """The background retry has not succeeded yet (lock still held): the
    claim row is still there, and the redelivery must still apply."""
    import app.routers.apple_webhooks as W
    monkeypatch.setattr(W, "_RELEASE_RETRY_DELAYS", (3600.0,))   # never fires in this test

    async def locked_delete(db, key):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(W, "_delete_claim", locked_delete)
    real = W._upgrade_to_tier

    async def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(W, "_upgrade_to_tier", boom)
    otid = "4400000000000004"
    uid = _user(tmp_db_path, "free", otid)
    note = _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000, uuid_="u-early")
    assert _post(client, monkeypatch, note).status_code == 500
    assert _claims(tmp_db_path, "u-early") == 1      # the stale claim really is there

    monkeypatch.setattr(W, "_upgrade_to_tier", real)
    r2 = _post(client, monkeypatch, note)
    assert r2.status_code == 200 and r2.json().get("action") != "duplicate", r2.json()
    assert _row(tmp_db_path, uid)[0] == "plus"
    assert "u-early" not in W._PENDING_RELEASE       # applied, so dedupe is back on
    r3 = _post(client, monkeypatch, note)
    assert r3.json().get("action") == "duplicate", r3.json()


def test_a_genuine_duplicate_is_still_deduped(client, tmp_db_path, monkeypatch):
    otid = "4500000000000004"
    uid = _user(tmp_db_path, "free", otid)
    note = _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000, uuid_="u-dup")
    assert _post(client, monkeypatch, note).status_code == 200
    assert _row(tmp_db_path, uid)[0] == "plus"
    r2 = _post(client, monkeypatch, note)
    assert r2.json().get("action") == "duplicate", r2.json()


def test_a_background_release_mid_delete_cannot_erase_a_redelivery_that_applied(
        client, tmp_db_path, monkeypatch):
    """The race the real-lock test hit about one run in four: the background
    release had already passed its "still pending?" check and was blocked on
    the lock when the redelivery applied the notification; the late delete
    then removed the applied claim, and a third delivery was processed again."""
    import app.routers.apple_webhooks as W
    monkeypatch.setattr(W, "_RELEASE_RETRY_DELAYS", (0.01,))
    real_delete = W._delete_claim
    calls = {"n": 0}

    async def slow_then_real(db, key):
        calls["n"] += 1
        if calls["n"] == 1:                       # the request's own release: locked
            raise sqlite3.OperationalError("database is locked")
        await asyncio.sleep(0.6)                  # the background delete, mid-flight
        await real_delete(db, key)
    monkeypatch.setattr(W, "_delete_claim", slow_then_real)
    real = W._upgrade_to_tier

    async def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(W, "_upgrade_to_tier", boom)
    otid = "4600000000000004"
    uid = _user(tmp_db_path, "free", otid)
    note = _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000, uuid_="u-race")
    assert _post(client, monkeypatch, note).status_code == 500
    time.sleep(0.2)                               # background delete is now in flight
    monkeypatch.setattr(W, "_upgrade_to_tier", real)
    r2 = _post(client, monkeypatch, note)
    assert r2.status_code == 200 and r2.json().get("action") != "duplicate", r2.json()
    assert _row(tmp_db_path, uid)[0] == "plus"
    time.sleep(1.0)                               # let any late delete land
    assert _claims(tmp_db_path, "u-race") == 1, "the applied claim was erased"
    r3 = _post(client, monkeypatch, note)
    assert r3.json().get("action") == "duplicate", r3.json()


def test_a_failed_commit_is_not_committed_by_the_release(client, tmp_db_path, monkeypatch):
    """QA r6 on #1350 (c), their test_c: the renewal's UPDATE ran and its
    COMMIT failed. The release must not commit it on the same connection,
    or Apple's redelivery renews again and resets usage twice."""
    import app.routers.apple_webhooks as W
    otid = "5300000000000005"
    uid = _user(tmp_db_path, "plus", otid)       # monthly_used 2.0
    real_renew = W._renew_same_tier
    state = {"n": 0}

    async def renew_commit_fails(db, user_id, exp):
        state["n"] += 1
        if state["n"] == 1:
            await db.execute("UPDATE users SET monthly_used_usd = 0, searches_used = 0 WHERE id = ?",
                             (user_id,))
            raise sqlite3.OperationalError("database is locked")   # the commit
        return await real_renew(db, user_id, exp)
    monkeypatch.setattr(W, "_renew_same_tier", renew_commit_fails)
    note = _n("DID_RENEW", otid, signed_ms=1_800_000_000_000, uuid_="u-c")
    r1 = _post(client, monkeypatch, note)
    assert r1.status_code == 500
    assert _row(tmp_db_path, uid)[1] == 2.0, "a 500 left the renewal committed"
    r2 = _post(client, monkeypatch, note)        # Apple's redelivery applies it once
    assert r2.json().get("action") == "renewed", r2.json()
    assert _row(tmp_db_path, uid)[1] == 0.0


# --- the claim row's state (QA r6 on #1350, b) --------------------------------

def _claim_state(db_path, key):
    c = sqlite3.connect(db_path)
    try:
        row = c.execute("SELECT state, received_at FROM apple_notification_log "
                        "WHERE notification_uuid=?", (key,)).fetchone()
        return row
    finally:
        c.close()


def _age_claim(db_path, key, seconds):
    from datetime import datetime, timedelta, timezone
    c = sqlite3.connect(db_path)
    c.execute("UPDATE apple_notification_log SET received_at=? WHERE notification_uuid=?",
              ((datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(), key))
    c.commit()
    c.close()


def _stuck_claim(client, tmp_db_path, monkeypatch, otid, key, tier="free"):
    """A delivery whose processing AND release fail, then a restart wipes
    process memory: the 'claimed' row is all that is left."""
    import app.routers.apple_webhooks as W
    monkeypatch.setattr(W, "_RELEASE_RETRY_DELAYS", (3600.0,))
    real_delete, real_up = W._delete_claim, W._upgrade_to_tier

    async def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(W, "_delete_claim", locked)
    monkeypatch.setattr(W, "_upgrade_to_tier", locked)
    uid = _user(tmp_db_path, tier, otid)
    note = _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000, uuid_=key)
    assert _post(client, monkeypatch, note).status_code == 500
    W._PENDING_RELEASE.clear()                                   # the restart
    monkeypatch.setattr(W, "_delete_claim", real_delete)
    monkeypatch.setattr(W, "_upgrade_to_tier", real_up)
    assert _claim_state(tmp_db_path, key)[0] == "claimed"
    return uid, note


def test_a_restart_before_the_release_lands_does_not_lose_the_notification(
        client, tmp_db_path, monkeypatch):
    """QA's test_b. Apple's redelivery comes about an hour later; aged here."""
    uid, note = _stuck_claim(client, tmp_db_path, monkeypatch, "5200000000000005", "u-b")
    _age_claim(tmp_db_path, "u-b", 3600)
    r2 = _post(client, monkeypatch, note)
    assert r2.status_code == 200 and _row(tmp_db_path, uid)[0] == "plus", r2.json()
    assert _claim_state(tmp_db_path, "u-b")[0] == "applied"
    assert _post(client, monkeypatch, note).json().get("action") == "duplicate"


def test_a_young_unapplied_claim_is_in_progress_and_answers_503(client, tmp_db_path, monkeypatch):
    """Another request may be processing it right now: never apply it twice,
    never answer duplicate (a 2xx would stop Apple retrying)."""
    uid, note = _stuck_claim(client, tmp_db_path, monkeypatch, "5210000000000005", "u-young")
    r2 = _post(client, monkeypatch, note)
    assert r2.status_code == 503, r2.text
    assert _row(tmp_db_path, uid)[0] == "free"
    assert _claim_state(tmp_db_path, "u-young")[0] == "claimed"   # not released by the 503


def test_a_stuck_claim_does_not_count_in_the_ordering(client, tmp_db_path, monkeypatch):
    """A claimed-but-never-applied newer notification must not make an older,
    real one look stale."""
    import app.routers.apple_webhooks as W
    otid = "5220000000000005"
    uid = _user(tmp_db_path, "free", otid)
    c = sqlite3.connect(tmp_db_path)
    from datetime import datetime, timezone
    c.execute("INSERT INTO apple_notification_log (notification_uuid, original_transaction_id, "
              "notification_type, signed_date_ms, received_at, moves_plan, state) "
              "VALUES ('u-stuck', ?, 'EXPIRED', 1800000500000, ?, 1, 'claimed')",
              (otid, datetime.now(timezone.utc).isoformat()))
    c.commit(); c.close()
    r = _post(client, monkeypatch, _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000, uuid_="u-real"))
    assert r.json().get("action") == "upgraded", r.json()
    assert _row(tmp_db_path, uid)[0] == "plus"


def test_an_applied_notification_is_marked_and_old_rows_still_dedupe(client, tmp_db_path, monkeypatch):
    otid = "5230000000000005"
    _user(tmp_db_path, "free", otid)
    note = _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000, uuid_="u-mark")
    assert _post(client, monkeypatch, note).json().get("action") == "upgraded"
    assert _claim_state(tmp_db_path, "u-mark")[0] == "applied"
    # A row from before the column (state NULL) is an applied one.
    c = sqlite3.connect(tmp_db_path)
    c.execute("UPDATE apple_notification_log SET state = NULL WHERE notification_uuid='u-mark'")
    c.commit(); c.close()
    assert _post(client, monkeypatch, note).json().get("action") == "duplicate"
