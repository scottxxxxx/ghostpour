"""/admin/portfolio: money in against AI cost, per app (2026-12-08).

Every number is checked against rows this file wrote, and every way a row
can be left out (sandbox, refunded, before the window, another store, a
stats-excluded caller's cost, a product nobody configured) has a row that
would change a figure if the filter were dropped.
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services.admin_portfolio import product_app_map, window_start
from tests.conftest import _insert_user

ADMIN = {"X-Admin-Key": "test-admin-key"}
SS_PLUS = "com.weirtech.shouldersurf.sub.plus.monthly"     # tiers.yml: the default app's plan
TR_SUB = "com.weirtech.techrehearsal.sub.monthly"          # apps.yml techrehearsal entitlement_products
SS_UNLOCK = "com.weirtech.shouldersurf.unlock.byok"        # unlocks.yml


def test_window_is_n_dates_and_products_map_from_the_configs():
    now = datetime(2026, 12, 8, 10, tzinfo=timezone.utc)
    assert window_start(now, 1) == datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert window_start(now, 30) == datetime(2026, 11, 9, tzinfo=timezone.utc)
    reg = {"apps": {"a": {}, "b": {"entitlement_products": {"b.sub": "paid"}}}}
    m = product_app_map(reg, "a", {"a.plus"}, {"a.unlock"})
    assert m == {"a.plus": "a", "a.unlock": "a", "b.sub": "b"}


def _seed(db_path: str) -> None:
    for uid in ("p-ss", "p-tr", "p-excl"):
        _insert_user(db_path, user_id=uid, tier="plus")
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    t_in = max(today, now - timedelta(minutes=5)).isoformat()
    t_old = (today - timedelta(days=40)).isoformat()
    t_prior = (today - timedelta(days=10)).isoformat()   # inside the prior 7, outside the current 7
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE users SET exclude_from_stats = 1 WHERE id = 'p-excl'")

    def call(uid, app, cost, ts):
        conn.execute(
            "INSERT INTO usage_log (id, user_id, provider, model, input_tokens, output_tokens,"
            " estimated_cost_usd, request_timestamp, response_time_ms, status, app_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), uid, "anthropic", "m", 1, 1, cost, ts, 10, "success", app))
    call("p-ss", "shouldersurf", 0.50, t_in)
    call("p-ss", "shouldersurf", 0.25, t_in)
    call("p-tr", "techrehearsal", 1.00, t_in)
    call("p-excl", "shouldersurf", 9.00, t_in)        # excluded account: not in cost
    call("p-ss", "shouldersurf", 7.00, t_old)         # before the window
    call("p-ss", "shouldersurf", 0.40, t_prior)       # the prior window

    def charge(uid, product, price, cur, env="Production", ts=t_in, txn=None):
        txn = txn or str(uuid.uuid4())
        conn.execute(
            "INSERT INTO subscription_events (id, user_id, event_type, product_id, transaction_id,"
            " environment, source, effective_at, recorded_at, price_paid, currency)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), uid, "renewed", product, txn, env, "assn", ts, ts, price, cur))
        return txn
    txn = charge("p-ss", SS_PLUS, 9.99, "USD")
    charge("p-ss", SS_PLUS, 9.99, "USD", txn=txn)     # a second notice for the SAME charge
    charge("p-tr", TR_SUB, 14.99, "EUR")
    charge("p-ss", SS_PLUS, 9.99, "USD", env="Sandbox")
    charge("p-ss", SS_PLUS, 9.99, "USD", ts=t_old)
    charge("p-ss", "com.nobody.configured", 2.00, "USD")

    def unlock(product, price, revoked=None):
        conn.execute(
            "INSERT INTO purchases (transaction_id, user_id, product_id, status, environment,"
            " purchased_at, recorded_at, source, price_paid, currency, revoked_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), "p-ss", product, "granted", "Production", t_in, t_in, "t",
             price, "USD", revoked))
    unlock(SS_UNLOCK, 4.99)
    unlock(SS_UNLOCK, 4.99, revoked=t_in)
    conn.execute(
        "INSERT INTO app_purchases (transaction_id, app_id, bundle_id, product_id, purchased_at,"
        " price_milli, currency, environment, recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
        ("ap-1", "n400", "b", "n400.app", t_in, 29990, "USD", "Production", t_in))
    conn.commit()
    conn.close()


@pytest.fixture
def seeded(client, tmp_db_path):
    _seed(tmp_db_path)
    return client


def _get(client, q=""):
    r = client.get("/webhooks/admin/portfolio?days=7" + q, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def _app(body, app_id):
    return next(a for a in body["apps"] if a["app"] == app_id)


def test_each_app_has_its_money_and_its_cost(seeded):
    body = _get(seeded)
    ss, tr, n4 = _app(body, "shouldersurf"), _app(body, "techrehearsal"), _app(body, "n400")
    assert ss["ai_cost_usd"] == 0.75 and ss["calls"] == 2 and ss["callers"] == 1
    assert ss["ai_cost_prior_usd"] == 0.4
    assert ss["money_in"]["subscriptions"] == {"USD": 9.99}     # one charge, not two
    assert ss["money_in"]["unlocks"] == {"USD": 4.99}           # the refunded one is out
    assert ss["money_in_usd"] == 14.98 and ss["margin_usd"] == 14.23
    assert tr["money_in"]["total"] == {"EUR": 14.99}
    assert tr["margin_usd"] is None, "no currency conversion, so no margin across currencies"
    assert n4["money_in"]["app_purchases"] == {"USD": 29.99} and n4["ai_cost_usd"] == 0
    assert body["unattributed"] == [{"product_id": "com.nobody.configured", "money_in": {"USD": 2.0}}]
    assert body["money_includes_stats_excluded"] is True
    days = [d["day"] for d in ss["daily"]]
    assert len(days) == 7 and days[-1] == datetime.now(timezone.utc).date().isoformat()
    assert sum(d["money_in_usd"] for d in ss["daily"]) == pytest.approx(14.98)


def test_the_app_filter_narrows_every_figure(seeded):
    body = _get(seeded, "&app=techrehearsal")
    assert [a["app"] for a in body["apps"]] == ["techrehearsal"]
    assert body["totals"] == {"ai_cost_usd": 1.0, "money_in": {"EUR": 14.99}}


def test_another_store_sees_none_of_apples_money(seeded):
    body = _get(seeded, "&store=google_play")
    assert body["store_filter"] == ["google_play"]
    assert body["totals"]["money_in"] == {}
    # Cost is not bought in a store, so it stays.
    assert _app(body, "shouldersurf")["ai_cost_usd"] == 0.75


# --- the page -------------------------------------------------------------------

import shutil  # noqa: E402

from tests.test_admin_load_path import _extract, _node  # noqa: E402


@pytest.mark.skipif(shutil.which("node") is None, reason="node evaluates the page's JS")
def test_cards_share_one_scale_escape_labels_and_never_guess_a_margin():
    js = r"""
const els = {};
const document = {getElementById: id => els[id] || (els[id] = {innerHTML: '', textContent: ''})};
function storeLabel(id) { return id; }
""" + "".join(_extract(n) + "\n" for n in ("esc", "_pfMoney", "_pfOther", "_pfSpark", "renderPortfolio")) + r"""
const day = (d, i, c) => ({day: d, money_in_usd: i, cost_usd: c});
renderPortfolio({days: 7, store_filter: [], unattributed: [{product_id: 'x<b>', money_in: {USD: 2}}], apps: [
  {app: 'big', label: '<img src=x onerror=alert(1)>', calls: 5, callers: 2, ai_cost_usd: 10, ai_cost_prior_usd: 5,
   money_in_usd: 100, margin_usd: 90, money_in: {total: {USD: 100}}, daily: [day('d1', 50, 5), day('d2', 50, 5)]},
  {app: 'eur', label: 'Euro', calls: 1, callers: 1, ai_cost_usd: 1, ai_cost_prior_usd: 0,
   money_in_usd: 0, margin_usd: null, money_in: {total: {EUR: 9}}, daily: []},
  {app: 'idle', label: 'Idle', calls: 0, callers: 0, ai_cost_usd: 0, ai_cost_prior_usd: 0,
   money_in_usd: 0, margin_usd: 0, money_in: {total: {}}, daily: []},
]});
const h = els['pf-grid'].innerHTML;
console.log(JSON.stringify({h, foot: els['pf-foot'].innerHTML,
  widths: [...h.matchAll(/class="(in|cost)[^"]*" style="width:([\d.]+)%"/g)].map(m => m[1] + m[2])}));
"""
    out = _node(js)
    h = out["h"]
    assert "<img" not in h and "&lt;img" in h
    assert out["widths"] == ["in100.0", "cost10.0", "in0", "cost1.0"], "one scale across every card"
    assert "margin n/a" in h and "EUR 9, not converted" in h
    assert 'data-app="idle"' not in h and "Idle" in out["foot"]
    assert "x&lt;b&gt;" in out["foot"] and "cost up 100% on the prior 7 days" in h
