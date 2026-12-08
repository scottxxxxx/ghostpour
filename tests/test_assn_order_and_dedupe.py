"""Apple notifications apply once each and never after a newer one (QA D8,
2026-12-08). From qa-backend's adversarial suite, red on origin/main
30fb0e08: a late EXPIRED undid a RESUBSCRIBE, and a redelivered DID_RENEW
reset usage twice.
"""
import sqlite3
import uuid

from tests.conftest import _insert_user

PLUS = "com.weirtech.shouldersurf.sub.plus.monthly"


def _n(ntype, otid, *, subtype="", expires_ms=4102444800000, signed_ms=None, uuid_=None):
    txn = {"originalTransactionId": otid, "transactionId": otid + "1", "productId": PLUS,
           "environment": "Production", "expiresDate": expires_ms, "price": 9990,
           "currency": "USD"}
    n = {"notificationType": ntype, "subtype": subtype,
         "data": {"bundleId": "com.test.app", "environment": "Production",
                  "signedTransactionInfo": txn,
                  "signedRenewalInfo": {"autoRenewStatus": 1, "originalTransactionId": otid}}}
    if signed_ms is not None:
        n["signedDate"] = signed_ms
    if uuid_:
        n["notificationUUID"] = uuid_
    return n


def _post(client, monkeypatch, notification):
    import app.routers.apple_webhooks as W
    monkeypatch.setattr(W, "decode_notification", lambda payload, bid: notification)
    return client.post("/v1/apple-notifications", json={"signedPayload": "x.y.z"})


def _user(db, tier, otid):
    uid = str(uuid.uuid4())
    _insert_user(db, uid, tier=tier, monthly_limit=5.0, monthly_used=2.0)
    c = sqlite3.connect(db)
    c.execute("UPDATE users SET original_transaction_id=? WHERE id=?", (otid, uid))
    c.commit()
    c.close()
    return uid


def _row(db, uid):
    c = sqlite3.connect(db)
    try:
        return c.execute("SELECT tier, monthly_used_usd FROM users WHERE id=?", (uid,)).fetchone()
    finally:
        c.close()


def _set_used(db, uid, v):
    c = sqlite3.connect(db)
    c.execute("UPDATE users SET monthly_used_usd=? WHERE id=?", (v, uid))
    c.commit()
    c.close()


def test_a_late_expired_after_a_resubscribe_is_ignored(client, tmp_db_path, monkeypatch):
    otid = "3000000000000003"
    uid = _user(tmp_db_path, "free", otid)
    r1 = _post(client, monkeypatch, _n("SUBSCRIBED", otid, subtype="RESUBSCRIBE",
                                       signed_ms=1_800_000_000_000, uuid_="u-resub"))
    assert r1.json()["action"] == "upgraded"
    r2 = _post(client, monkeypatch, _n("EXPIRED", otid, subtype="VOLUNTARY",
                                       expires_ms=1_799_000_000_000,
                                       signed_ms=1_799_000_000_000, uuid_="u-late"))
    assert r2.json() == {"status": "received", "action": "ignored",
                         "reason": "older_than_applied"}
    assert _row(tmp_db_path, uid)[0] == "plus"


def test_a_newer_expired_still_downgrades(client, tmp_db_path, monkeypatch):
    """Control: in order, the plan ends as before."""
    otid = "3100000000000003"
    uid = _user(tmp_db_path, "free", otid)
    _post(client, monkeypatch, _n("SUBSCRIBED", otid, signed_ms=1_800_000_000_000, uuid_="a"))
    r = _post(client, monkeypatch, _n("EXPIRED", otid, signed_ms=1_801_000_000_000, uuid_="b"))
    assert r.json()["action"] == "downgraded"
    assert _row(tmp_db_path, uid)[0] == "free"


def test_ordering_is_per_subscription(client, tmp_db_path, monkeypatch):
    """A newer notification for ANOTHER subscription does not make this one stale."""
    uid = _user(tmp_db_path, "plus", "3200000000000003")
    _user(tmp_db_path, "plus", "3300000000000003")
    _post(client, monkeypatch, _n("DID_RENEW", "3300000000000003", signed_ms=1_900_000_000_000, uuid_="x"))
    r = _post(client, monkeypatch, _n("EXPIRED", "3200000000000003", signed_ms=1_800_000_000_000, uuid_="y"))
    assert r.json()["action"] == "downgraded"
    assert _row(tmp_db_path, uid)[0] == "free"


def test_a_redelivered_did_renew_does_not_reset_usage_twice(client, tmp_db_path, monkeypatch):
    otid = "4000000000000004"
    uid = _user(tmp_db_path, "plus", otid)
    n = _n("DID_RENEW", otid, uuid_="fixed-uuid-1", signed_ms=1_800_000_000_000)
    assert _post(client, monkeypatch, n).json()["action"] == "renewed"
    assert _row(tmp_db_path, uid)[1] == 0.0
    _set_used(tmp_db_path, uid, 3.0)
    assert _post(client, monkeypatch, n).json()["action"] == "duplicate"
    assert _row(tmp_db_path, uid)[1] == 3.0


def test_a_failed_delivery_is_processed_on_apples_retry(client, tmp_db_path, monkeypatch):
    """The claim is released when processing fails, so the retry applies."""
    import app.routers.apple_webhooks as W
    otid = "4100000000000004"
    uid = _user(tmp_db_path, "plus", otid)
    n = _n("DID_RENEW", otid, uuid_="retry-uuid", signed_ms=1_800_000_000_000)
    real = W._renew_same_tier

    async def boom(*a, **k):
        raise RuntimeError("db hiccup")
    monkeypatch.setattr(W, "_renew_same_tier", boom)
    from fastapi.testclient import TestClient
    with TestClient(client.app, raise_server_exceptions=False) as c2:
        monkeypatch.setattr(W, "decode_notification", lambda payload, bid: n)
        assert c2.post("/v1/apple-notifications", json={"signedPayload": "x.y.z"}).status_code == 500
    monkeypatch.setattr(W, "_renew_same_tier", real)
    assert _post(client, monkeypatch, n).json()["action"] == "renewed"
    assert _row(tmp_db_path, uid)[1] == 0.0


def test_notifications_without_uuid_or_date_are_processed_as_before(client, tmp_db_path, monkeypatch):
    otid = "4200000000000004"
    uid = _user(tmp_db_path, "plus", otid)
    n = _n("DID_RENEW", otid)
    _post(client, monkeypatch, n)
    _set_used(tmp_db_path, uid, 3.0)
    assert _post(client, monkeypatch, n).json()["action"] == "renewed"
    assert _row(tmp_db_path, uid)[1] == 0.0


def test_a_failed_renewal_retried_after_a_later_status_change_is_still_applied(
        client, tmp_db_path, monkeypatch):
    """qa-backend round 2 on #1287 (their test_r2_d8_edges.py): DID_RENEW
    (signed T1) fails once, the user turns auto-renew off (signed T2 > T1),
    Apple retries the DID_RENEW. It is a real renewal and resets usage: a
    status-only notice never makes an older one stale."""
    import app.routers.apple_webhooks as W
    from fastapi.testclient import TestClient
    otid = "8800000000000001"
    uid = _user(tmp_db_path, "plus", otid)
    _set_used(tmp_db_path, uid, 3.0)
    real = W._renew_same_tier
    calls = {"n": 0}

    async def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db locked")
        return await real(*a, **k)
    monkeypatch.setattr(W, "_renew_same_tier", flaky)
    renew = _n("DID_RENEW", otid, signed_ms=1_800_000_000_000, uuid_="renew-1")
    with TestClient(client.app, raise_server_exceptions=False) as c2:
        monkeypatch.setattr(W, "decode_notification", lambda payload, bid: renew)
        assert c2.post("/v1/apple-notifications", json={"signedPayload": "x.y.z"}).status_code >= 500
    assert _row(tmp_db_path, uid)[1] == 3.0
    r2 = _post(client, monkeypatch, _n("DID_CHANGE_RENEWAL_STATUS", otid,
                                       subtype="AUTO_RENEW_DISABLED",
                                       signed_ms=1_800_000_100_000, uuid_="status-1"))
    assert r2.status_code == 200, r2.text
    r3 = _post(client, monkeypatch, renew)
    assert r3.json()["action"] == "renewed", r3.json()
    assert _row(tmp_db_path, uid)[1] == 0.0


def test_a_renewal_preference_change_does_not_block_an_older_subscribe(
        client, tmp_db_path, monkeypatch):
    otid = "8800000000000003"
    uid = _user(tmp_db_path, "free", otid)
    _post(client, monkeypatch, _n("DID_CHANGE_RENEWAL_PREF", otid, subtype="DOWNGRADE",
                                  signed_ms=1_800_000_100_000, uuid_="pref-1"))
    r = _post(client, monkeypatch, _n("SUBSCRIBED", otid, subtype="INITIAL_BUY",
                                      signed_ms=1_800_000_000_000, uuid_="sub-1"))
    assert r.json()["action"] == "upgraded", r.json()
    assert _row(tmp_db_path, uid)[0] == "plus"


def _flaky_renew(monkeypatch):
    import app.routers.apple_webhooks as W
    real = W._renew_same_tier
    calls = {"n": 0}

    async def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db locked")
        return await real(*a, **k)
    monkeypatch.setattr(W, "_renew_same_tier", flaky)


def _post_expecting_5xx(client, monkeypatch, n):
    import app.routers.apple_webhooks as W
    from fastapi.testclient import TestClient
    with TestClient(client.app, raise_server_exceptions=False) as c2:
        monkeypatch.setattr(W, "decode_notification", lambda payload, bid: n)
        assert c2.post("/v1/apple-notifications", json={"signedPayload": "x.y.z"}).status_code >= 500


def test_a_plus_renewal_retried_after_a_pro_upgrade_keeps_pro(client, tmp_db_path, monkeypatch):
    """qa-backend round 2 (test_r2_d8_edges.py), the 2026-12-03 shape: a Plus
    DID_RENEW fails once, the subscriber upgrades to Pro (applied now since
    #1277), Apple retries the Plus DID_RENEW. It must not put them back on Plus."""
    otid = "8800000000000004"
    uid = _user(tmp_db_path, "plus", otid)
    _flaky_renew(monkeypatch)
    renew = _n("DID_RENEW", otid, signed_ms=1_800_000_000_000, uuid_="renew-p")
    _post_expecting_5xx(client, monkeypatch, renew)
    up = _n("DID_CHANGE_RENEWAL_PREF", otid, subtype="UPGRADE",
            signed_ms=1_800_000_100_000, uuid_="pref-up")
    up["data"]["signedTransactionInfo"]["productId"] = "com.weirtech.shouldersurf.sub.pro.monthly"
    _post(client, monkeypatch, up)
    assert _row(tmp_db_path, uid)[0] == "pro"
    r = _post(client, monkeypatch, renew)
    assert r.json()["action"] == "ignored", r.json()
    assert _row(tmp_db_path, uid)[0] == "pro"


def test_a_downgrade_preference_does_not_block_an_older_renewal(client, tmp_db_path, monkeypatch):
    """A DOWNGRADE waits for the next renewal, so the retried renewal applies."""
    otid = "8800000000000005"
    uid = _user(tmp_db_path, "pro", otid)
    _set_used(tmp_db_path, uid, 3.0)
    _flaky_renew(monkeypatch)
    renew = _n("DID_RENEW", otid, signed_ms=1_800_000_000_000, uuid_="renew-d")
    renew["data"]["signedTransactionInfo"]["productId"] = "com.weirtech.shouldersurf.sub.pro.monthly"
    _post_expecting_5xx(client, monkeypatch, renew)
    _post(client, monkeypatch, _n("DID_CHANGE_RENEWAL_PREF", otid, subtype="DOWNGRADE",
                                  signed_ms=1_800_000_100_000, uuid_="pref-down"))
    r = _post(client, monkeypatch, renew)
    assert r.json()["action"] == "renewed", r.json()
    assert _row(tmp_db_path, uid) == ("pro", 0.0)
