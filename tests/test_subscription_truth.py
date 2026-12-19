"""Money is recognised only where Apple reported a non-zero charge (Scott,
2026-09-10). Apple's notification history for Production showed every
transaction was a FREE_TRIAL or an offer code at price 0 while the tab read
$34.97 MRR and "Paid now 3". Two defects behind it: GP recorded price_usd
as LIST price on every event, and GP ignored DID_CHANGE_RENEWAL_STATUS, so a
cancelled trial looked identical to a running one.

These test the truth fields end to end at GP's hop: a decoded Apple payload
in, the stored row and the dashboard's classification out. Apple itself is
faked at `decode_notification`, the single decode point, and at
`get_subscription_state` for the refresh.
"""
from __future__ import annotations

import asyncio
import sqlite3
import uuid

import aiosqlite
import pytest

from app.services import subscriptions as subs
from app.services.subscriptions import classify_status, money_fields_from_apple
from tests.conftest import _insert_user

ADMIN = {"X-Admin-Key": "test-admin-key"}
PLUS = "com.weirtech.shouldersurf.sub.plus.monthly"
BUNDLE = "com.test.app"


# --- the unit rules -------------------------------------------------------------

def test_apple_price_is_milliunits_and_missing_stays_missing():
    m = money_fields_from_apple(
        {"price": 9990, "currency": "USD", "offerType": 1, "offerDiscountType": "FREE_TRIAL"},
        {"autoRenewStatus": 0})
    assert m == {"price_paid": 9.99, "currency": "USD", "offer_type": 1,
                 "offer_discount_type": "FREE_TRIAL", "auto_renew_status": 0}
    assert money_fields_from_apple({}, {}) == {
        "price_paid": None, "currency": None, "offer_type": None,
        "offer_discount_type": None, "auto_renew_status": None}, \
        "None means Apple did not say; it must never default to free or to paid"


@pytest.mark.parametrize("row,expected", [
    ({"status": 1, "auto_renew_status": 1, "price_paid": 0, "offer_discount_type": "FREE_TRIAL"}, "trialing"),
    ({"status": 1, "auto_renew_status": 0, "price_paid": 0, "offer_discount_type": "FREE_TRIAL"}, "trial_cancelled"),
    ({"status": 1, "auto_renew_status": 1, "price_paid": 9.99, "currency": "USD"}, "paying"),
    ({"status": 1, "auto_renew_status": 0, "price_paid": 9.99}, "paying_cancelled"),
    ({"status": 1, "auto_renew_status": 1, "price_paid": 0, "offer_type": 3}, "on_offer"),
    ({"status": 2, "auto_renew_status": 0, "price_paid": 0, "offer_discount_type": "FREE_TRIAL"}, "trial_lapsed"),
    ({"status": 2, "price_paid": 0, "offer_type": 3}, "offer_lapsed"),
    # Prod 2026-09-29 (jsww6scskz): trial ended, the charge failed, Apple is
    # retrying, so auto-renew still reads on. Not lapsed, and not paying.
    ({"status": 3, "auto_renew_status": 1, "price_paid": 0, "offer_discount_type": "FREE_TRIAL"}, "billing_retry"),
    ({"status": 1, "auto_renew_status": 1, "price_paid": None}, "active_unpriced"),
    # Prod 2026-09-10: Apple attaches a FREE_TRIAL discount to a redeemed
    # offer code (offerType 3). It is an offer, not a trial; Scott sent it.
    ({"status": 1, "auto_renew_status": 0, "price_paid": 0, "offer_type": 3, "offer_discount_type": "FREE_TRIAL"}, "offer_cancelled"),
    ({"status": 2, "auto_renew_status": 0, "price_paid": 0, "offer_type": 3, "offer_discount_type": "FREE_TRIAL"}, "offer_lapsed"),
])
def test_classification_reads_only_what_apple_said(row, expected):
    assert classify_status(row) == expected


def test_a_free_trial_on_a_paid_tier_is_never_paying():
    """The whole point. Tier says plus; Apple says price 0. Not revenue."""
    assert classify_status({"status": 1, "auto_renew_status": 1, "price_paid": 0.0,
                            "offer_discount_type": "FREE_TRIAL", "tier": "plus"}) != "paying"


# --- the notification hop ---------------------------------------------------------

def _seed_user(db_path, otid):
    uid = "truth-" + uuid.uuid4().hex[:8]
    _insert_user(db_path, uid, tier="free")
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE users SET original_transaction_id=? WHERE id=?", (otid, uid))
    conn.commit(); conn.close()
    return uid


def _notification(ntype, subtype, otid, *, price=0, currency="USD", offer_type=1,
                  discount="FREE_TRIAL", auto_renew=1, expires_ms=4102444800000):
    return {
        "notificationType": ntype, "subtype": subtype,
        "data": {
            "bundleId": BUNDLE, "environment": "Production",
            "signedTransactionInfo": {
                "originalTransactionId": otid, "transactionId": otid, "productId": PLUS,
                "environment": "Production", "expiresDate": expires_ms,
                "price": price, "currency": currency, "offerType": offer_type,
                "offerDiscountType": discount,
            },
            "signedRenewalInfo": {"autoRenewStatus": auto_renew, "originalTransactionId": otid},
        },
    }


def _post(client, monkeypatch, notification):
    import app.routers.apple_webhooks as W
    monkeypatch.setattr(W, "decode_notification", lambda payload, bid: notification)
    return client.post("/v1/apple-notifications", json={"signedPayload": "x.y.z"})


def _rows(db_path, sql, *args):
    conn = sqlite3.connect(db_path); conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def test_a_free_trial_subscribed_records_price_zero_not_list_price(client, tmp_db_path, monkeypatch):
    otid = "otid-" + uuid.uuid4().hex[:6]
    uid = _seed_user(tmp_db_path, otid)
    r = _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid))
    assert r.status_code == 200, r.text
    ev = _rows(tmp_db_path, "SELECT * FROM subscription_events WHERE user_id=?", uid)
    assert len(ev) == 1
    assert ev[0]["price_paid"] == 0.0, "Apple said 0; GP used to write 9.99 here"
    assert ev[0]["price_usd"] == 9.99, "list-price bookkeeping stays what it was"
    assert ev[0]["offer_discount_type"] == "FREE_TRIAL"
    assert ev[0]["auto_renew_status"] == 1
    st = _rows(tmp_db_path, "SELECT * FROM subscription_status WHERE original_transaction_id=?", otid)
    assert len(st) == 1 and st[0]["paid_ever"] == 0 and st[0]["tier"] == "plus"
    assert classify_status(st[0]) == "trialing"


def test_a_renewal_status_change_is_recorded_and_flips_the_status_row(client, tmp_db_path, monkeypatch):
    """Apple sent five of these to Production and GP had recorded none, so a
    cancelled trial was indistinguishable from a running one."""
    otid = "otid-" + uuid.uuid4().hex[:6]
    uid = _seed_user(tmp_db_path, otid)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid))
    r = _post(client, monkeypatch, _notification("DID_CHANGE_RENEWAL_STATUS", "AUTO_RENEW_DISABLED", otid, auto_renew=0))
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "renewal_status"
    ev = _rows(tmp_db_path, "SELECT event_type, auto_renew_status, from_tier, to_tier FROM subscription_events WHERE user_id=? ORDER BY effective_at", uid)
    assert ev[-1]["event_type"] == "renewal_status_changed"
    assert ev[-1]["auto_renew_status"] == 0
    assert ev[-1]["from_tier"] == ev[-1]["to_tier"] == "plus", "no tier change on a cancellation"
    st = _rows(tmp_db_path, "SELECT * FROM subscription_status WHERE original_transaction_id=?", otid)[0]
    assert st["auto_renew_status"] == 0
    assert classify_status(st) == "trial_cancelled"
    assert _rows(tmp_db_path, "SELECT tier FROM users WHERE id=?", uid)[0]["tier"] == "plus", \
        "access continues until the period ends"


def test_the_subtype_decides_when_the_renewal_payload_is_thin(client, tmp_db_path, monkeypatch):
    otid = "otid-" + uuid.uuid4().hex[:6]
    _seed_user(tmp_db_path, otid)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid))
    n = _notification("DID_CHANGE_RENEWAL_STATUS", "AUTO_RENEW_DISABLED", otid)
    n["data"]["signedRenewalInfo"] = {}
    _post(client, monkeypatch, n)
    st = _rows(tmp_db_path, "SELECT auto_renew_status FROM subscription_status WHERE original_transaction_id=?", otid)[0]
    assert st["auto_renew_status"] == 0


# --- the headline ------------------------------------------------------------------

def _truth(client):
    r = client.get("/webhooks/admin/subscriptions", headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()["truth"]


def test_trials_and_offers_recognise_no_mrr(client, tmp_db_path, monkeypatch):
    """Prod's exact shape on 2026-09-10: six free trials (one cancelled here),
    an offer code, and a list-price run-rate that used to read as revenue."""
    a, b, c = ("otid-" + uuid.uuid4().hex[:6] for _ in range(3))
    for o in (a, b, c):
        _seed_user(tmp_db_path, o)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", a))
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", b))
    _post(client, monkeypatch, _notification("DID_CHANGE_RENEWAL_STATUS", "AUTO_RENEW_DISABLED", b, auto_renew=0))
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", c, offer_type=3, discount=None))
    t = _truth(client)
    assert t["paying_now"] == 0
    assert t["mrr_recognized_usd"] == 0.0
    assert t["received_to_date"] == {}
    assert t["trialing_auto_renew_on"] == 1
    assert t["trialing_cancelled"] == 1
    assert t["on_offer"] == 1
    states = {s["original_transaction_id"]: s["state"] for s in t["subscribers"]}
    assert states[a] == "trialing" and states[b] == "trial_cancelled" and states[c] == "on_offer"


def test_a_real_renewal_is_the_first_thing_that_counts(client, tmp_db_path, monkeypatch):
    otid = "otid-" + uuid.uuid4().hex[:6]
    _seed_user(tmp_db_path, otid)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid))
    assert _truth(client)["paying_now"] == 0
    r = _post(client, monkeypatch, _notification("DID_RENEW", None, otid, price=9990, offer_type=None, discount=None))
    assert r.status_code == 200, r.text
    t = _truth(client)
    assert t["paying_now"] == 1
    assert t["mrr_recognized_usd"] == 9.99
    assert t["received_to_date"] == {"USD": 9.99}
    st = [s for s in t["subscribers"] if s["original_transaction_id"] == otid][0]
    assert st["state"] == "paying" and st["paid_ever"] is True and st["price_paid"] == 9.99


def test_sandbox_money_never_reaches_the_headline(client, tmp_db_path, monkeypatch):
    otid = "otid-" + uuid.uuid4().hex[:6]
    _seed_user(tmp_db_path, otid)
    n = _notification("DID_RENEW", None, otid, price=9990, offer_type=None, discount=None)
    n["data"]["environment"] = "Sandbox"; n["data"]["signedTransactionInfo"]["environment"] = "Sandbox"
    _post(client, monkeypatch, n)
    t = _truth(client)
    assert t["paying_now"] == 0 and t["mrr_recognized_usd"] == 0.0 and t["received_to_date"] == {}
    assert any(s["original_transaction_id"] == otid and s["environment"] == "Sandbox" for s in t["subscribers"]), \
        "shown in the table, never in the money"


# --- the refresh from Apple ---------------------------------------------------------

def test_refresh_backfills_events_recorded_before_gp_captured_money(client, tmp_db_path, monkeypatch):
    """Every Production event before 2026-09-10 has price_paid NULL and
    price_usd 9.99. Apple's status call vouches for each transaction id, and
    only NULLs are filled: a value ASSN wrote is never overwritten."""
    from app.services import app_store_server_api as assa
    otid = "otid-" + uuid.uuid4().hex[:6]
    uid = _seed_user(tmp_db_path, otid)
    conn = sqlite3.connect(tmp_db_path)
    conn.execute("""INSERT INTO subscription_events (id, user_id, event_type, to_tier, product_id,
                    original_transaction_id, transaction_id, environment, source, price_usd, effective_at, recorded_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (uuid.uuid4().hex, uid, "subscribed", "plus", PLUS, otid, otid, "Production", "assn", 9.99,
                  "2026-09-02T19:18:00+00:00", "2026-09-02T19:18:00+00:00"))
    conn.commit(); conn.close()

    async def fake_state(o):
        assert o == otid
        return {"entitled": False, "status": 2, "tier": "plus", "product_id": PLUS,
                "expires_at": "2026-09-09T19:17:59+00:00", "environment": "Production",
                "original_transaction_id": o, "transaction_id": o, "price_paid": 0.0, "currency": "USD",
                "offer_type": 1, "offer_discount_type": "FREE_TRIAL", "auto_renew_status": 0,
                "transactions": [{"transaction_id": o, "price_paid": 0.0, "currency": "USD",
                                  "offer_type": 1, "offer_discount_type": "FREE_TRIAL"}]}
    monkeypatch.setattr(assa, "is_configured", lambda: True)
    monkeypatch.setattr(assa, "get_subscription_state", fake_state)
    r = client.post("/webhooks/admin/subscriptions/refresh-status", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["checked"] == 1 and r.json()["updated"] == 1 and r.json()["backfilled_events"] == 1
    ev = _rows(tmp_db_path, "SELECT price_paid, currency, offer_discount_type, price_usd FROM subscription_events WHERE user_id=?", uid)[0]
    assert ev["price_paid"] == 0.0 and ev["currency"] == "USD" and ev["offer_discount_type"] == "FREE_TRIAL"
    assert ev["price_usd"] == 9.99, "bookkeeping untouched"
    t = _truth(client)
    st = [s for s in t["subscribers"] if s["original_transaction_id"] == otid][0]
    assert st["state"] == "trial_lapsed" and st["source"] == "apple_status"


def test_refresh_reports_a_subscription_apple_does_not_know(client, tmp_db_path, monkeypatch):
    from app.services import app_store_server_api as assa
    otid = "otid-" + uuid.uuid4().hex[:6]
    _seed_user(tmp_db_path, otid)
    async def none_state(o):
        return None
    monkeypatch.setattr(assa, "is_configured", lambda: True)
    monkeypatch.setattr(assa, "get_subscription_state", none_state)
    r = client.post("/webhooks/admin/subscriptions/refresh-status", headers=ADMIN)
    assert r.json()["missing_at_apple"] == [otid]
    assert r.json()["updated"] == 0


def test_a_sandbox_subscription_apple_cannot_see_is_not_reported_missing(client, tmp_db_path, monkeypatch):
    """Prod's refresh listed nine TestFlight ids as 'missing at Apple'. The
    Production endpoint cannot see Sandbox transactions; that is not a
    subscription Apple has lost."""
    from app.services import app_store_server_api as assa
    otid = "otid-" + uuid.uuid4().hex[:6]
    uid = _seed_user(tmp_db_path, otid)
    conn = sqlite3.connect(tmp_db_path)
    conn.execute("""INSERT INTO subscription_events (id, user_id, event_type, to_tier, original_transaction_id,
                    environment, source, effective_at, recorded_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                 (uuid.uuid4().hex, uid, "subscribed", "plus", otid, "Sandbox", "assn",
                  "2026-09-01T00:00:00+00:00", "2026-09-01T00:00:00+00:00"))
    conn.commit(); conn.close()
    async def none_state(o):
        return None
    monkeypatch.setattr(assa, "is_configured", lambda: True)
    monkeypatch.setattr(assa, "get_subscription_state", none_state)
    r = client.post("/webhooks/admin/subscriptions/refresh-status", headers=ADMIN)
    assert r.json()["missing_at_apple"] == []
    assert r.json()["sandbox_skipped"] == 1


# --- who the row belongs to (Scott, 2026-09-27) ----------------------------------

def test_an_anonymous_buyer_is_labelled_and_linked_devices_count_once(client, tmp_db_path, monkeypatch):
    """An anonymous buyer has no email, so the Subscribers table used to show
    a bare id. The row now says it is anonymous, and a restore that linked a
    second device shows as one person on two devices; an Apple buyer beside
    it stays unlabelled and unlinked."""
    anon_otid, apple_otid = ("otid-" + uuid.uuid4().hex[:6] for _ in range(2))
    anon = _seed_user(tmp_db_path, anon_otid)
    apple = _seed_user(tmp_db_path, apple_otid)
    ipad = "truth-" + uuid.uuid4().hex[:8]
    _insert_user(tmp_db_path, ipad, tier="free")
    conn = sqlite3.connect(tmp_db_path)
    for u in (anon, ipad):  # one anonymous identity per install
        conn.execute("UPDATE users SET apple_sub=?, email=NULL WHERE id=?",
                     ("anonymous:" + uuid.uuid4().hex, u))
    conn.execute("UPDATE users SET apple_sub=? WHERE id=?", ("001234.abc", apple))
    conn.execute("""INSERT INTO account_links (from_user_id, to_user_id, reason, linked_at)
                    VALUES (?, ?, 'restore', '2026-09-27T00:00:00Z')""", (ipad, anon))
    conn.commit(); conn.close()
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", anon_otid))
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", apple_otid))
    rows = {s["original_transaction_id"]: s for s in _truth(client)["subscribers"]}
    assert rows[anon_otid]["is_anonymous"] is True
    assert rows[anon_otid]["linked_devices"] == 2
    assert rows[apple_otid]["is_anonymous"] is False
    assert rows[apple_otid]["linked_devices"] == 1


# --- a failed trial charge (Scott, 2026-09-29) ---------------------------------------

def test_a_failed_trial_charge_reads_as_payment_failed_on_free_not_plus(client, tmp_db_path, monkeypatch):
    """Prod jsww6scskz: Plus trial ended, the charge failed, Apple is in its
    billing retry (status 3) with auto-renew still on, and GP's reconcile
    put the account back on free. The row read "plus / Trial lapsed / on",
    which looks like Plus for free. It must say the plan AND the tier now,
    and that Apple is retrying a failed payment."""
    otid = "otid-" + uuid.uuid4().hex[:6]
    uid = _seed_user(tmp_db_path, otid)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid))
    conn = sqlite3.connect(tmp_db_path)
    conn.execute("UPDATE subscription_status SET status=3, auto_renew_status=1 WHERE original_transaction_id=?", (otid,))
    conn.execute("UPDATE users SET tier='free' WHERE id=?", (uid,))
    conn.commit(); conn.close()
    t = _truth(client)
    row = {s["original_transaction_id"]: s for s in t["subscribers"]}[otid]
    assert (row["tier"], row["current_tier"], row["state"], row["auto_renew"]) == ("plus", "free", "billing_retry", 1)
    assert t["billing_retry"] == 1 and t["trials_lapsed"] == 0 and t["paying_now"] == 0


# --- a trial converting to its first paid period (prod 2026-12-02) ------------------

def test_a_trial_conversion_is_a_renewal_and_clears_the_trial_offer(client, tmp_db_path, monkeypatch):
    """Prod 2026-12-02: a Plus trial the app had recorded (users.is_trial=1)
    converted to its first $9.99 month. The DID_RENEW took the upgrade path
    because of the is_trial guard and was logged as a Plus to Plus
    "upgraded", and the status row kept the trial's FREE_TRIAL beside the
    $9.99 charge, so admin showed a paying subscriber as on a free trial."""
    otid = "otid-" + uuid.uuid4().hex[:6]
    uid = _seed_user(tmp_db_path, otid)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid))
    conn = sqlite3.connect(tmp_db_path)
    conn.execute("UPDATE users SET is_trial=1 WHERE id=?", (uid,))  # as the app's receipt check leaves it
    conn.commit(); conn.close()

    r = _post(client, monkeypatch, _notification("DID_RENEW", None, otid, price=9990, offer_type=None, discount=None))
    assert r.status_code == 200, r.text
    ev = _rows(tmp_db_path, "SELECT event_type, from_tier, to_tier FROM subscription_events WHERE user_id=? ORDER BY effective_at", uid)
    assert ev[-1] == {"event_type": "renewed", "from_tier": "plus", "to_tier": "plus"}, ev
    assert _rows(tmp_db_path, "SELECT is_trial FROM users WHERE id=?", uid)[0]["is_trial"] == 0

    st = _rows(tmp_db_path, "SELECT * FROM subscription_status WHERE original_transaction_id=?", otid)[0]
    assert st["offer_discount_type"] is None and st["offer_type"] is None, st
    assert classify_status(st) == "paying"


def test_a_notification_without_a_transaction_price_keeps_the_offer(client, tmp_db_path, monkeypatch):
    """The other half: a renewal-status change carries no new charge, so the
    trial's offer must survive it or a cancelled trial stops reading as one."""
    otid = "otid-" + uuid.uuid4().hex[:6]
    _seed_user(tmp_db_path, otid)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid))
    n = _notification("DID_CHANGE_RENEWAL_STATUS", "AUTO_RENEW_DISABLED", otid, auto_renew=0)
    n["data"]["signedTransactionInfo"].pop("price"); n["data"]["signedTransactionInfo"].pop("offerDiscountType")
    n["data"]["signedTransactionInfo"].pop("offerType")
    _post(client, monkeypatch, n)
    st = _rows(tmp_db_path, "SELECT * FROM subscription_status WHERE original_transaction_id=?", otid)[0]
    assert st["offer_discount_type"] == "FREE_TRIAL"
    assert classify_status(st) == "trial_cancelled"


# --- a plan change inside the group (prod 2026-12-03) -------------------------------

PRO = "com.weirtech.shouldersurf.sub.pro.monthly"


def _paid_plus(client, monkeypatch, tmp_db_path):
    otid = "otid-" + uuid.uuid4().hex[:6]
    uid = _seed_user(tmp_db_path, otid)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid,
                                              price=9990, offer_type=None, discount=None))
    return otid, uid


def _pref(otid, subtype, product, price, txn):
    n = _notification("DID_CHANGE_RENEWAL_PREF", subtype, otid, price=price, offer_type=None, discount=None)
    n["data"]["signedTransactionInfo"].update({"productId": product, "transactionId": txn})
    return n


def test_an_upgrade_notice_moves_the_plan_and_is_recorded(client, tmp_db_path, monkeypatch):
    """Prod 2026-12-03: Apple sent DID_CHANGE_RENEWAL_PREF UPGRADE for a Plus
    to Pro move (its history says SUCCESS). GP left it unhandled, and the
    status row update it had made was rolled back because that branch never
    committed, so the plan read Plus beside an account on Pro."""
    otid, uid = _paid_plus(client, monkeypatch, tmp_db_path)
    r = _post(client, monkeypatch, _pref(otid, "UPGRADE", PRO, 14990, otid + "-up"))
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "renewal_pref"
    assert _rows(tmp_db_path, "SELECT tier FROM users WHERE id=?", uid)[0]["tier"] == "pro"
    st = _rows(tmp_db_path, "SELECT * FROM subscription_status WHERE original_transaction_id=?", otid)[0]
    assert st["tier"] == "pro" and st["product_id"] == PRO and st["price_paid"] == 14.99, st
    ev = _rows(tmp_db_path, "SELECT event_type, from_tier, to_tier FROM subscription_events WHERE user_id=? ORDER BY effective_at", uid)
    assert ev[-1] == {"event_type": "renewal_pref_changed", "from_tier": "plus", "to_tier": "pro"}, ev


def test_a_downgrade_notice_waits_for_the_renewal(client, tmp_db_path, monkeypatch):
    """Apple applies a downgrade at the next renewal, so the account keeps
    what it paid for and the notice carries the current plan's transaction."""
    otid, uid = _paid_plus(client, monkeypatch, tmp_db_path)
    _post(client, monkeypatch, _pref(otid, "UPGRADE", PRO, 14990, otid + "-up"))
    r = _post(client, monkeypatch, _pref(otid, "DOWNGRADE", PRO, 14990, otid + "-up"))
    assert r.status_code == 200, r.text
    assert _rows(tmp_db_path, "SELECT tier FROM users WHERE id=?", uid)[0]["tier"] == "pro"


def test_an_unhandled_notice_still_saves_the_status_row(client, tmp_db_path, monkeypatch):
    """The commit, on its own: a type GP takes no action on must still keep
    Apple's status row current rather than roll it back."""
    otid, uid = _paid_plus(client, monkeypatch, tmp_db_path)
    r = _post(client, monkeypatch, _notification("PRICE_INCREASE", "PENDING", otid,
                                                  price=9990, offer_type=None, discount=None, auto_renew=0))
    assert r.status_code == 200, r.text
    st = _rows(tmp_db_path, "SELECT auto_renew_status FROM subscription_status WHERE original_transaction_id=?", otid)[0]
    assert st["auto_renew_status"] == 0


def test_received_counts_each_charge_once(client, tmp_db_path, monkeypatch):
    """Prod 2026-12-06: a Pro subscriber paying 69.99 PLN cancelled, the cancel
    notice repeated the charge's price, and received_to_date read 139.98."""
    otid = "otid-" + uuid.uuid4().hex[:6]
    _seed_user(tmp_db_path, otid)
    base = dict(price=69990, currency="PLN", offer_type=None, discount=None)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid, **base))
    _post(client, monkeypatch, _notification("DID_CHANGE_RENEWAL_STATUS", "AUTO_RENEW_DISABLED", otid, auto_renew=0, **base))
    assert _truth(client)["received_to_date"] == {"PLN": 69.99}


def test_received_and_the_row_price_are_valued_in_usd(client, tmp_db_path, monkeypatch):
    """Scott 2026-12-18: the Polish Pro charge (69.99 PLN) should be tracked
    and converted automatically. The as-charged amount stays; a USD value
    sits beside it at the charge day's rate."""
    from app.services import fx

    async def rates(day):
        return {"USD": 1.0, "PLN": 0.25}
    monkeypatch.setattr(fx, "_fetch_day", rates)
    otid = "otid-" + uuid.uuid4().hex[:6]
    _seed_user(tmp_db_path, otid)
    base = dict(price=69990, currency="PLN", offer_type=None, discount=None)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid, **base))
    t = _truth(client)
    assert t["received_to_date"] == {"PLN": 69.99}, "as charged, unchanged"
    assert t["received_to_date_usd"] == 17.5 and t["received_unconverted"] == {}
    row = next(s for s in t["subscribers"] if s["original_transaction_id"] == otid)
    assert row["price_paid"] == 69.99 and row["price_paid_usd"] == 17.5


def test_a_charge_with_no_rate_is_listed_never_guessed(client, tmp_db_path, monkeypatch):
    otid = "otid-" + uuid.uuid4().hex[:6]
    _seed_user(tmp_db_path, otid)
    base = dict(price=69990, currency="PLN", offer_type=None, discount=None)
    _post(client, monkeypatch, _notification("SUBSCRIBED", "INITIAL_BUY", otid, **base))
    t = _truth(client)     # conftest: every rate fetch fails
    assert t["received_to_date_usd"] == 0 and t["received_unconverted"] == {"PLN": 69.99}
    row = next(s for s in t["subscribers"] if s["original_transaction_id"] == otid)
    assert row["price_paid_usd"] is None
