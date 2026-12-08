"""Tech Rehearsal's own plan (TR 1.0, Scott 2026-11-30).

Three things, each asserted on STORED STATE and on what the client decodes:

- TR may mint an anonymous account, which gets nothing until a plan binds.
- A TR purchase is recorded from the transaction Apple signed, in
  app_entitlements, and never moves the ShoulderSurf tier on the shared row.
- The budget gate reads that row. The X-TR-Entitlement header is ignored.
"""

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from tests.conftest import _insert_user, _jwt_token, chat_request

TR = {"X-App-ID": "techrehearsal"}
SS = {"X-App-ID": "shouldersurf"}
MONTHLY = "com.weirtech.techrehearsal.sub.monthly"
ANNUAL = "com.weirtech.techrehearsal.sub.annual"
OTID = "2000001299990001"
VERIFY = "app.services.apple_auth.AppleAuthVerifier.verify_identity_token"
ROUTE = "app.services.anthropic_or_fallback.route_with_fallback"


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _future(days=7) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=days)


def _q(db_path, sql, params=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _exec(db_path, sql, params=()):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _anon(client, install=None, headers=TR):
    r = client.post("/auth/anonymous", json={"install_id": install or str(uuid.uuid4())},
                    headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    return body["user"]["id"], {"Authorization": f"Bearer {body['access_token']}", **headers}, body


def _signed_in(db_path, user_id="tr-user", tier="free", used=0.0, limit=0.35):
    _insert_user(db_path, user_id=user_id, tier=tier, monthly_limit=limit, monthly_used=used)
    return user_id, {"Authorization": f"Bearer {_jwt_token(user_id)}", **TR}


def _sign(monkeypatch, product=MONTHLY, otid=OTID, expires=None, trial=False, txn=None):
    from app.services import receipt_verification as _rv
    payload = {"bundleId": "com.weirtech.techrehearsal", "originalTransactionId": otid,
               "transactionId": txn or otid, "environment": "Sandbox", "productId": product,
               "expiresDate": _ms(expires or _future())}
    if trial:
        payload.update({"offerType": 1, "offerDiscountType": "FREE_TRIAL"})
    monkeypatch.setattr(_rv, "verify_signed_transaction", lambda jws, bundle_ids: payload)


def _buy(client, hdr, product=MONTHLY, otid=OTID, signed=True):
    body = {"product_id": product, "transaction_id": otid}
    if signed:
        body["signed_transaction"] = "a.b.c"
    return client.post("/v1/verify-receipt", headers=hdr, json=body)


def _chat(client, hdr, **kw):
    return client.post("/v1/chat", headers=hdr, json=chat_request(user_content="hello", **kw))


# --- the anonymous door --------------------------------------------------------------

def test_tr_mints_an_anonymous_account_that_is_not_the_ss_one(client, tmp_db_path):
    install = str(uuid.uuid4())
    tr_id, _, body = _anon(client, install)
    ss_id, _, _ = _anon(client, install, headers=SS)
    assert tr_id != ss_id
    assert body["user"]["is_anonymous"] is True and body["user"]["tier"] == "free"
    again, _, _ = _anon(client, install)
    assert again == tr_id


def test_an_anonymous_tr_account_with_no_plan_is_refused_before_any_model_call(client):
    _, hdr, _ = _anon(client)

    async def must_not_run(*a, **k):
        raise AssertionError("a model was called for an anonymous TR account with no plan")
    with patch(ROUTE, must_not_run):
        r = _chat(client, {**hdr, "X-TR-Entitlement": "paid"})
    assert r.status_code == 200, r.text
    fs = r.json()["feature_state"]
    assert fs["code"] == "techrehearsal_plan_required" and fs["app"] == "techrehearsal"
    assert fs["budget_exhausted"] is True and fs["entitlement"] == "none"
    assert fs["cta"]["text"]["en"].startswith("Start your free week")
    assert r.json()["text"] == ""


# --- the purchase --------------------------------------------------------------------

def test_a_signed_tr_purchase_makes_an_anonymous_account_paid_and_leaves_the_ss_tier(
        client, tmp_db_path, monkeypatch):
    uid, hdr, _ = _anon(client)
    expires = _future(7)
    _sign(monkeypatch, expires=expires, trial=True)
    r = _buy(client, hdr)
    assert r.status_code == 200, r.text
    echo = r.json()
    assert echo["app"] == "techrehearsal" and echo["entitlement"] == "paid"
    assert echo["status"] == "active" and echo["is_trial"] is True
    assert echo["product_id"] == MONTHLY and echo["original_transaction_id"] == OTID
    assert echo["expires_at"] == expires.replace(microsecond=(expires.microsecond // 1000) * 1000).isoformat()

    row = _q(tmp_db_path, "SELECT * FROM app_entitlements")
    assert len(row) == 1 and row[0]["user_id"] == uid and row[0]["app_id"] == "techrehearsal"
    user = _q(tmp_db_path, "SELECT tier, original_transaction_id FROM users WHERE id = ?", (uid,))[0]
    assert user == {"tier": "free", "original_transaction_id": None}
    assert client.get("/v1/entitlement", headers=hdr).json() == echo

    r = _chat(client, hdr)
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "Test response from mock provider."


def test_apples_product_wins_over_the_clients_claim(client, tmp_db_path, monkeypatch):
    _, hdr, _ = _anon(client)
    _sign(monkeypatch, product=ANNUAL)
    assert _buy(client, hdr, product=MONTHLY).json()["product_id"] == ANNUAL


def test_an_unsigned_tr_purchase_grants_nothing(client, tmp_db_path):
    _, hdr, _ = _anon(client)
    r = _buy(client, hdr, signed=False)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "signed_transaction_required"
    assert _q(tmp_db_path, "SELECT * FROM app_entitlements") == []
    assert client.get("/v1/entitlement", headers=hdr).json()["entitlement"] == "none"


def test_a_tr_product_posted_as_another_app_is_refused(client, tmp_db_path, monkeypatch):
    _insert_user(tmp_db_path, user_id="ss-user")
    _sign(monkeypatch)
    r = _buy(client, {"Authorization": f"Bearer {_jwt_token('ss-user')}", **SS})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "wrong_app"
    assert _q(tmp_db_path, "SELECT * FROM app_entitlements") == []
    assert _q(tmp_db_path, "SELECT tier FROM users WHERE id = 'ss-user'") == [{"tier": "free"}]


def test_a_tr_purchase_leaves_a_ss_pro_plan_exactly_as_it_was(client, tmp_db_path, monkeypatch):
    uid, hdr = _signed_in(tmp_db_path, tier="pro", limit=5.10, used=1.5)
    before = _q(tmp_db_path, "SELECT tier, monthly_cost_limit_usd, monthly_used_usd, "
                             "original_transaction_id, is_trial FROM users WHERE id = ?", (uid,))
    _sign(monkeypatch, trial=True)
    assert _buy(client, hdr).json()["entitlement"] == "paid"
    assert _q(tmp_db_path, "SELECT tier, monthly_cost_limit_usd, monthly_used_usd, "
                           "original_transaction_id, is_trial FROM users WHERE id = ?", (uid,)) == before


def test_the_entitlement_read_back_is_only_for_an_app_with_its_own_plan(client, tmp_db_path):
    _insert_user(tmp_db_path, user_id="ss-user")
    r = client.get("/v1/entitlement", headers={"Authorization": f"Bearer {_jwt_token('ss-user')}", **SS})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_app_plan"
    _, hdr = _signed_in(tmp_db_path)
    body = client.get("/v1/entitlement", headers=hdr).json()
    assert body["entitlement"] == "free" and body["status"] == "none" and body["expires_at"] is None


# --- the budget gate reads the row, never the header -----------------------------------

def _spent(monkeypatch, usd):
    from app.services import tr_budget

    async def spend(db, user_id, app_id="techrehearsal"):
        return usd
    monkeypatch.setattr(tr_budget, "tr_month_spend_usd", spend)


def test_the_header_no_longer_buys_the_paid_cap(client, tmp_db_path, monkeypatch):
    _, hdr = _signed_in(tmp_db_path)
    _spent(monkeypatch, 6.0)  # over free's $5, under paid's $25
    r = _chat(client, {**hdr, "X-TR-Entitlement": "paid"})
    fs = r.json()["feature_state"]
    assert fs["budget_exhausted"] is True and fs["entitlement"] == "free"
    assert "code" not in fs


def test_a_paid_row_gets_the_paid_cap_and_a_lapsed_one_does_not(client, tmp_db_path, monkeypatch):
    uid, hdr = _signed_in(tmp_db_path)
    _sign(monkeypatch)
    _buy(client, hdr)
    _spent(monkeypatch, 6.0)
    assert _chat(client, hdr).json()["text"] == "Test response from mock provider."

    # Inside the grace window the plan still counts; a day and more past
    # Apple's expiry it does not.
    _exec(tmp_db_path, "UPDATE app_entitlements SET expires_at = ?",
          ((datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),))
    assert _chat(client, hdr).json()["text"] == "Test response from mock provider."
    _exec(tmp_db_path, "UPDATE app_entitlements SET expires_at = ?",
          ((datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(),))
    assert _chat(client, hdr).json()["feature_state"]["entitlement"] == "free"
    assert client.get("/v1/entitlement", headers=hdr).json()["status"] == "expired"


def test_a_spent_ss_allowance_does_not_stop_a_tr_call(client, tmp_db_path):
    """TR meters itself. The SS allowance on the shared row is not TR's gate."""
    _, hdr = _signed_in(tmp_db_path, used=9.0, limit=0.35)
    assert _chat(client, hdr).json()["text"] == "Test response from mock provider."
    ss_hdr = {**hdr, **SS}
    assert _chat(client, ss_hdr).json()["feature_state"]["cta"] is not None


def test_a_tr_sync_never_downgrades_the_ss_plan(client, tmp_db_path):
    uid, hdr = _signed_in(tmp_db_path, tier="pro", limit=5.10)
    r = client.post("/v1/sync-subscription", headers=hdr, json={"active_product_id": None})
    assert r.status_code == 200 and r.json()["warning"] == "app_has_its_own_plan"
    assert _q(tmp_db_path, "SELECT tier FROM users WHERE id = ?", (uid,)) == [{"tier": "pro"}]


# --- Apple's notifications -------------------------------------------------------------

def _notify(client, monkeypatch, ntype, otid=OTID, token=None, expires=None, product=MONTHLY,
            extra=None):
    import app.routers.apple_webhooks as W
    info = {"originalTransactionId": otid, "transactionId": otid + "9", "productId": product,
            "appAccountToken": token, "purchaseDate": 1760000000000, "environment": "Sandbox"}
    if expires is not None:
        info["expiresDate"] = _ms(expires)
    info.update(extra or {})
    n = {"notificationType": ntype, "subtype": "", "data": {
        "bundleId": "com.test.app", "environment": "Sandbox", "signedTransactionInfo": info}}
    monkeypatch.setattr(W, "decode_notification", lambda payload, bid: n)
    r = client.post("/v1/apple-notifications", json={"signedPayload": "x.y.z"})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_notification_before_the_receipt_makes_the_row_from_the_account_token(
        client, tmp_db_path, monkeypatch):
    uid, hdr = _signed_in(tmp_db_path, tier="pro", limit=5.10)
    res = _notify(client, monkeypatch, "SUBSCRIBED", token=uid.upper(), expires=_future(7),
                  extra={"offerType": 1, "offerDiscountType": "FREE_TRIAL"})
    assert res["action"] == "entitlement_active"
    body = client.get("/v1/entitlement", headers=hdr).json()
    assert body["entitlement"] == "paid" and body["is_trial"] is True
    assert _q(tmp_db_path, "SELECT tier FROM users WHERE id = ?", (uid,)) == [{"tier": "pro"}]


@pytest.mark.parametrize("ntype,status", [("EXPIRED", "expired"), ("GRACE_PERIOD_EXPIRED", "expired"),
                                          ("REFUND", "refunded"), ("REVOKE", "revoked")])
def test_an_ending_notification_ends_the_tr_plan_and_only_that(
        client, tmp_db_path, monkeypatch, ntype, status):
    uid, hdr = _signed_in(tmp_db_path, tier="pro", limit=5.10)
    expires = _future(7)
    _sign(monkeypatch, expires=expires)
    _buy(client, hdr)
    res = _notify(client, monkeypatch, ntype, expires=expires)
    assert res["action"] == "entitlement_" + status
    body = client.get("/v1/entitlement", headers=hdr).json()
    assert body["entitlement"] == "free" and body["status"] == status
    assert _q(tmp_db_path, "SELECT tier FROM users WHERE id = ?", (uid,)) == [{"tier": "pro"}]


def test_a_renewal_extends_the_plan_and_a_late_expired_cannot_end_it(client, tmp_db_path, monkeypatch):
    _, hdr = _signed_in(tmp_db_path)
    first = _future(1)
    _sign(monkeypatch, expires=first)
    _buy(client, hdr)
    renewed = _future(31)
    assert _notify(client, monkeypatch, "DID_RENEW", expires=renewed)["action"] == "entitlement_active"
    res = _notify(client, monkeypatch, "EXPIRED", expires=first)
    assert res == {"status": "received", "action": "ignored", "reason": "later_expiry_on_file"}
    body = client.get("/v1/entitlement", headers=hdr).json()
    assert body["entitlement"] == "paid" and body["status"] == "active"
    assert body["expires_at"][:19] == renewed.isoformat()[:19]


def test_a_refunded_plan_is_not_revived_by_a_late_renewal(client, tmp_db_path, monkeypatch):
    _, hdr = _signed_in(tmp_db_path)
    _sign(monkeypatch)
    _buy(client, hdr)
    _notify(client, monkeypatch, "REFUND", expires=_future(7))
    assert _notify(client, monkeypatch, "DID_RENEW", expires=_future(31))["reason"] == "plan_refunded"
    assert client.get("/v1/entitlement", headers=hdr).json()["status"] == "refunded"


def test_a_notification_that_names_no_account_is_skipped(client, tmp_db_path, monkeypatch):
    res = _notify(client, monkeypatch, "SUBSCRIBED", token=str(uuid.uuid4()), expires=_future(7))
    assert res["reason"] == "user_not_found"
    assert _q(tmp_db_path, "SELECT * FROM app_entitlements") == []


# --- sign in after buying, restore, delete ---------------------------------------------

def _apple_signin(client, sub, anonymous_token):
    with patch(VERIFY, return_value={"sub": sub, "email": f"{sub}@privaterelay.appleid.com"}):
        r = client.post("/auth/apple", headers=TR,
                        json={"identity_token": "mock", "anonymous_token": anonymous_token})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_new_apple_id_keeps_the_plan_on_the_same_account(client, tmp_db_path, monkeypatch):
    uid, hdr, body = _anon(client)
    _sign(monkeypatch)
    _buy(client, hdr)
    res = _apple_signin(client, "apple-new", body["access_token"])
    assert res["merge"] == "converted" and res["user"]["id"] == uid
    assert res["plan_conflict"] is None
    new_hdr = {"Authorization": f"Bearer {res['access_token']}", **TR}
    assert client.get("/v1/entitlement", headers=new_hdr).json()["entitlement"] == "paid"


def test_an_existing_apple_account_takes_the_anonymous_tr_plan(client, tmp_db_path, monkeypatch):
    _insert_user(tmp_db_path, user_id="apple-user", tier="plus", monthly_limit=2.40)
    _exec(tmp_db_path, "UPDATE users SET apple_sub = 'apple-existing' WHERE id = 'apple-user'")
    anon_id, hdr, body = _anon(client)
    _sign(monkeypatch)
    _buy(client, hdr)
    res = _apple_signin(client, "apple-existing", body["access_token"])
    assert res["merge"] == "merged" and res["user"]["id"] == "apple-user"
    assert res["plan_conflict"] is False
    assert _q(tmp_db_path, "SELECT user_id FROM app_entitlements") == [{"user_id": "apple-user"}]
    assert _q(tmp_db_path, "SELECT tier FROM users WHERE id = 'apple-user'") == [{"tier": "plus"}]
    assert _q(tmp_db_path, "SELECT is_active FROM users WHERE id = ?", (anon_id,)) == [{"is_active": 0}]
    r = client.post("/auth/anonymous", headers=TR, json={"install_id": str(uuid.uuid4())})
    assert r.status_code == 200  # a different install is a different account


def test_when_both_hold_a_tr_plan_each_keeps_its_own(client, tmp_db_path, monkeypatch):
    _insert_user(tmp_db_path, user_id="apple-user")
    _exec(tmp_db_path, "UPDATE users SET apple_sub = 'apple-existing' WHERE id = 'apple-user'")
    apple_hdr = {"Authorization": f"Bearer {_jwt_token('apple-user')}", **TR}
    _sign(monkeypatch, otid="2000001299990002")
    _buy(client, apple_hdr, otid="2000001299990002")
    anon_id, hdr, body = _anon(client)
    _sign(monkeypatch)
    _buy(client, hdr)
    res = _apple_signin(client, "apple-existing", body["access_token"])
    assert res["merge"] == "merged" and res["plan_conflict"] is True
    rows = {r["original_transaction_id"]: r["user_id"]
            for r in _q(tmp_db_path, "SELECT * FROM app_entitlements")}
    assert rows == {"2000001299990002": "apple-user", OTID: anon_id}


def test_a_restore_on_a_second_account_moves_the_plan_to_it(client, tmp_db_path, monkeypatch):
    first, hdr1, _ = _anon(client)
    second, hdr2, _ = _anon(client)
    _sign(monkeypatch)
    _buy(client, hdr1)
    assert _buy(client, hdr2).json()["entitlement"] == "paid"
    assert _q(tmp_db_path, "SELECT user_id FROM app_entitlements") == [{"user_id": second}]
    assert client.get("/v1/entitlement", headers=hdr1).json()["entitlement"] == "none"


def test_deleting_the_tr_account_removes_its_plan_row(client, tmp_db_path, monkeypatch):
    uid, hdr, _ = _anon(client)
    _sign(monkeypatch)
    _buy(client, hdr)
    r = client.post("/v1/account/delete", headers=hdr, json={})
    assert r.status_code == 200 and r.json()["status"] == "deleted"
    assert _q(tmp_db_path, "SELECT * FROM app_entitlements") == []
    assert not _q(tmp_db_path, "SELECT id FROM users WHERE id = ? AND is_active = 1", (uid,))


# --- the interview reference is paid only, by the row ----------------------------------

def test_the_interview_reference_reads_the_row_not_the_header(client, tmp_db_path, monkeypatch):
    _, hdr = _signed_in(tmp_db_path)
    r = _chat(client, {**hdr, "X-TR-Entitlement": "paid"},
              metadata={"call_type": "tr_interview_reference", "scenario": "interview"})
    assert r.json()["feature_state"]["code"] == "techrehearsal_plan_required"
