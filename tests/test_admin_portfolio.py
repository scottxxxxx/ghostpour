"""/admin/portfolio: money in against AI cost, per app (2026-12-08).

Every number is checked against rows this file wrote, and every way a row
can be left out (sandbox, refunded, before the window, another store, a
stats-excluded caller's cost, a product nobody configured) has a row that
would change a figure if the filter were dropped.
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services.admin_portfolio import attribute_products, product_app_map, window_start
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


def test_a_product_the_configs_do_not_name_goes_to_its_bundle_prefix():
    reg = {"apps": {
        "ss": {"bundle_id": "com.shouldersurf.ShoulderSurf"},
        "tr": {"bundle_id": "com.weirtech.techrehearsal", "entitlement_products": {"x.sub": "paid"}},
        "n4": {"bundle_id": "com.weirtech.n400helper"},
        "web": {}}}
    m = attribute_products(reg, "ss", {"com.weirtech.n400helper.plan"}, set())
    assert m.get("com.shouldersurf.sub.plus.monthly") == "ss", "a vendor prefix only one app uses"
    assert m.get("COM.ShoulderSurf.sub.x") == "ss", "bundle ids are not case sensitive"
    assert m.get("com.weirtech.techrehearsal.sub.monthly") == "tr", "the full bundle id"
    assert m.get("com.weirtech.n400helper.plan") == "ss", "the configs win over the prefix"
    assert m.get("com.weirtech.other.sub") is None, "com.weirtech is shared, so it places nothing"
    assert m.get("com.shouldersurfer.sub") is None, "a prefix matches whole labels only"
    assert m.get("x.sub") == "tr" and m.get("") is None and m.get("nothing") is None


def test_an_unconfigured_shouldersurf_product_is_shouldersurfs_money(seeded, tmp_db_path):
    conn = sqlite3.connect(tmp_db_path)
    ts = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO subscription_events (id, user_id, event_type, product_id, transaction_id,"
        " environment, source, effective_at, recorded_at, price_paid, currency)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("e-pfx", "p-ss", "renewed", "com.shouldersurf.sub.plus.monthly", "t-pfx", "Production",
         "assn", ts, ts, 39.0, "PLN"))
    # A later notice reusing the transaction under another product id (the
    # seed's shape): one charge, and the product is the earliest row's.
    later = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    conn.execute(
        "INSERT INTO subscription_events (id, user_id, event_type, product_id, transaction_id,"
        " environment, source, effective_at, recorded_at, price_paid, currency)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("e-pfx2", "p-ss", "renewal_status_changed", TR_SUB, "t-pfx", "Production",
         "assn", later, later, 39.0, "PLN"))
    conn.commit()
    conn.close()
    body = _get(seeded)
    ss = _app(body, "shouldersurf")
    assert ss["money_in"]["subscriptions"] == {"USD": 9.99, "PLN": 39.0}
    assert "PLN" not in _app(body, "techrehearsal")["money_in"]["total"], "the charge counts once"
    assert ss["margin_usd"] is None, "PLN had no rate (fetch fails in tests), so no margin"
    assert ss["margin_floor_usd"] == 14.23, "USD money minus AI cost is still a floor"
    row = next(r for r in body["matrix"]["rows"] if r["app"] == "shouldersurf")
    assert row["margin_usd"] is None and row["margin_floor_usd"] == 14.23
    assert [u["product_id"] for u in body["unattributed"]] == ["com.nobody.configured"]
    cell = next(r for r in body["matrix"]["rows"] if r["app"] == "shouldersurf")["cells"]["apple"]
    assert cell["money_in"].get("PLN") == 39.0, "the matrix uses the same attribution"
    tr_cell = next(r for r in body["matrix"]["rows"] if r["app"] == "techrehearsal")["cells"]["apple"]
    assert "PLN" not in tr_cell["money_in"], "and counts the charge once"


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
    assert tr["margin_usd"] is None, "EUR had no rate (fetch fails in tests), so no margin"
    assert tr["fx"]["unconverted"] == {"EUR": 14.99}
    assert ss["margin_floor_usd"] is None, "every SS charge is valued, so its margin is exact"
    assert tr["margin_floor_usd"] is None, "nothing valued in USD, no floor"
    assert ss["money_recorded"] and tr["money_recorded"] and n4["money_recorded"]
    assert body["ai_cost_scope"] == "all_stores"
    assert n4["money_in"]["app_purchases"] == {"USD": 29.99} and n4["ai_cost_usd"] == 0
    assert body["unattributed"] == [{"product_id": "com.nobody.configured", "money_in": {"USD": 2.0},
                                     "money_in_usd": 2.0, "fx": {"converted": {}, "unconverted": {}}}]
    assert body["totals"]["money_in"] == {"USD": 46.97, "EUR": 14.99}, \
        "the whole business holds the money no app claims, and keeps EUR apart"
    assert body["totals"]["money_in_usd"] == 46.97 and body["totals"]["unconverted"] == {"EUR": 14.99}
    assert body["money_includes_stats_excluded"] is True
    days = [d["day"] for d in ss["daily"]]
    assert len(days) == 7 and days[-1] == datetime.now(timezone.utc).date().isoformat()
    assert sum(d["money_in_usd"] for d in ss["daily"]) == pytest.approx(14.98)


def test_the_app_filter_narrows_every_figure(seeded):
    body = _get(seeded, "&app=techrehearsal")
    assert [a["app"] for a in body["apps"]] == ["techrehearsal"]
    assert body["totals"] == {"ai_cost_usd": 1.0, "money_in": {"EUR": 14.99},
                              "money_in_usd": 0.0, "unconverted": {"EUR": 14.99}}
    assert body["unattributed"] == [], "money no app claims is not the filtered app's"


def test_another_store_sees_none_of_apples_money(seeded):
    body = _get(seeded, "&store=google_play")
    assert body["store_filter"] == ["google_play"]
    assert body["totals"]["money_in"] == {}
    # Cost is not bought in a store, so it stays.
    assert _app(body, "shouldersurf")["ai_cost_usd"] == 0.75


def test_matrix_is_apps_by_stores_with_payers_and_not_recorded(seeded):
    m = _get(seeded)["matrix"]
    assert m["stores"][0] == "apple" and m["ai_cost_scope"] == "per_app"
    rows = {r["app"]: r for r in m["rows"]}
    ss = rows["shouldersurf"]["cells"]["apple"]
    assert ss["money_in"] == {"USD": 14.98} and ss["payers"] == 1 and ss["recorded"]
    assert rows["shouldersurf"]["margin_usd"] == 14.23 and rows["shouldersurf"]["ai_cost_usd"] == 0.75
    assert rows["techrehearsal"]["cells"]["apple"]["money_in"] == {"EUR": 14.99}
    assert rows["techrehearsal"]["margin_usd"] is None, "no margin across currencies"
    assert rows["n400"]["cells"]["apple"]["payers"] == 1 and rows["n400"]["money_in_usd"] == 29.99
    i7 = rows["i765"]
    assert not i7["money_recorded"] and i7["margin_usd"] is None
    assert all(not c["recorded"] for c in i7["cells"].values())
    assert "unknown" not in rows


def test_matrix_ignores_the_store_filter_but_follows_the_app_filter(seeded):
    m = _get(seeded, "&store=google_play")["matrix"]
    assert {r["app"]: r for r in m["rows"]}["shouldersurf"]["cells"]["apple"]["money_in"] == {"USD": 14.98}
    m = _get(seeded, "&app=n400")["matrix"]
    assert [r["app"] for r in m["rows"]] == ["n400"]


# --- the page -------------------------------------------------------------------

import shutil  # noqa: E402

from tests.test_admin_load_path import _extract, _node  # noqa: E402


@pytest.mark.skipif(shutil.which("node") is None, reason="node evaluates the page's JS")
def _render(payload):
    js = r"""
const els = {};
const document = {getElementById: id => els[id] || (els[id] = {innerHTML: '', textContent: ''})};
function storeLabel(id) { return id === 'apple' ? 'Apple' : id; }
""" + "".join(_extract(n) + "\n" for n in ("esc", "_pfMoney", "_pfTrend", "_pfOther", "_pfConv", "_pfMergeConv", "_pfSpark", "_pfCurList", "_pfMargin", "_pfBars", "_pfMatrixHtml", "renderPortfolio")) + r"""
renderPortfolio(""" + json.dumps(payload) + r""");
const h = els['pf-grid'].innerHTML;
console.log(JSON.stringify({h, sub: els['pf-sub'].textContent, foot: els['pf-foot'].innerHTML, mx: (els['pf-matrix'] || {}).innerHTML || ''}));
"""
    return _node(js)


def _day(d, i, c):
    return {"day": d, "money_in_usd": i, "cost_usd": c}


_CARDS = {"days": 7, "store_filter": [], "unattributed": [{"product_id": "x<b>", "money_in": {"USD": 2}, "money_in_usd": 2,
                                                                 "fx": {"converted": {}, "unconverted": {}}}], "apps": [
    {"app": "big", "label": "<img src=x onerror=alert(1)>", "calls": 5, "callers": 2, "ai_cost_usd": 10,
     "ai_cost_prior_usd": 5, "money_in_usd": 100, "margin_usd": 90, "money_recorded": True,
     "money_in": {"total": {"USD": 100}}, "daily": [_day("2026-12-01", 50, 5), _day("2026-12-02", 50, 5)]},
    {"app": "eur", "label": "Euro", "calls": 1, "callers": 1, "ai_cost_usd": 1, "ai_cost_prior_usd": 0,
     "money_in_usd": 0, "margin_usd": None, "money_recorded": True, "money_in": {"total": {"EUR": 9}},
     "fx": {"converted": {}, "unconverted": {"EUR": 9}},
     "daily": [_day("2026-12-01", 0, 1), _day("2026-12-02", 0, 0)]},
    {"app": "tr", "label": "Rehearsal", "calls": 4, "callers": 1, "ai_cost_usd": 3, "ai_cost_prior_usd": 0,
     "money_in_usd": 0, "margin_usd": None, "money_recorded": False, "money_in": {"total": {}},
     "daily": [_day("2026-12-01", 0, 1), _day("2026-12-02", 0, 2)]},
    {"app": "idle", "label": "Idle", "calls": 0, "callers": 0, "ai_cost_usd": 0, "ai_cost_prior_usd": 0,
     "money_in_usd": 0, "margin_usd": None, "money_recorded": False, "money_in": {"total": {}}, "daily": []},
    {"app": "unknown", "label": "Unknown", "calls": 2, "callers": 1, "ai_cost_usd": 0.5, "ai_cost_prior_usd": 0,
     "money_in_usd": 0, "margin_usd": None, "money_recorded": False, "money_in": {"total": {}},
     "daily": [_day("2026-12-01", 0, 0.5), _day("2026-12-02", 0, 0)]},
]}


def test_cards_share_one_scale_escape_labels_and_never_guess_a_margin():
    out = _render(_CARDS)
    h = out["h"]
    cards = h.split("<article")[1:]
    assert "<img" not in h and "&lt;img" in h
    widths = [re.findall(r'class="(in|cost)[^"]*" style="width:([\d.]+)%"', c) for c in cards]
    assert widths[1:] == [[("in", "100.0"), ("cost", "10.0")], [("in", "0"), ("cost", "1.0")], [("cost", "3.0")]], \
        "one scale across every card; no money bar for an app with none recorded"
    assert "margin n/a" in cards[2] and "EUR 9, not converted" in cards[2]
    assert 'data-app="idle"' not in h and "Idle" in out["foot"]
    assert "x&lt;b&gt;" in out["foot"] and "cost up 100% on the prior 7 days" in h


def test_no_money_source_reads_as_not_recorded_never_a_loss():
    tr = _render(_CARDS)["h"].split('data-app="tr"')[1].split("</article>")[0]
    assert "money not recorded" in tr and "not recorded" in tr
    assert "neg" not in tr and "-$" not in tr and "margin<b>" not in tr
    assert 'class="pf-card pf-dim"' in _render(_CARDS)["h"]


def test_whole_business_row_sums_cards_and_unknown_sits_in_the_footnote():
    out = _render(_CARDS)
    h = out["h"]
    total = h.split("<article")[1]
    assert "pf-total" in total and "Whole business" in total
    # in 100 (the only USD money); cost 10 + 1 + 3 + 0.5 unknown; EUR present, so no margin
    assert "$102" in total and "$14.50" in total and "EUR 9" in total
    assert "margin at least<b>$87.50</b><small>EUR not converted</small>" in total, \
        "EUR keeps the margin from being exact, so the USD floor shows"
    assert "No app: $2.00 of this" in total, "money with no app is a line in the whole business"
    assert "2 of 3 apps with money recorded" in total
    assert 'data-app="unknown"' not in h, "no lone unknown card"
    assert "Calls with no app id" in out["foot"] and "$0.50" in out["foot"]


def test_sparklines_share_a_scale_and_carry_axis_cues():
    h = _render(_CARDS)["h"]
    # every app card states the same top: the largest daily value of any app
    tops = re.findall(r'data-app="[^"]+".*?scale (\$[\d.,]+)', h, re.S)
    assert tops and set(tops) == {"$50.00"}
    assert "Dec 1" in h and "Dec 2" in h, "first and last day under each line"


def test_a_store_filter_labels_ai_cost_as_every_store():
    out = _render(dict(_CARDS, store_filter=["apple"]))
    assert "AI cost*" in out["h"] and "AI cost covers every store" in out["foot"]
    assert "Apple money only" in out["sub"]
    assert "AI cost*" not in _render(_CARDS)["h"]


def test_an_app_with_no_money_ever_recorded_has_no_margin(seeded, tmp_db_path):
    # i765 has calls but no charge was ever written for it: "money not
    # recorded", not a loss of its whole AI cost.
    conn = sqlite3.connect(tmp_db_path)
    conn.execute(
        "INSERT INTO usage_log (id, user_id, provider, model, input_tokens, output_tokens,"
        " estimated_cost_usd, request_timestamp, response_time_ms, status, app_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (str(uuid.uuid4()), "p-ss", "anthropic", "m", 1, 1, 2.0,
         datetime.now(timezone.utc).isoformat(), 10, "success", "i765"))
    conn.commit()
    conn.close()
    i7 = _app(_get(seeded), "i765")
    assert i7["ai_cost_usd"] == 2.0 and i7["money_recorded"] is False
    assert i7["margin_usd"] is None


def test_matrix_page_says_not_recorded_and_keeps_cost_per_app():
    m = {"stores": ["apple", "google_play"], "ai_cost_scope": "per_app", "rows": [
        {"app": "ss", "label": "<b>SS</b>", "ai_cost_usd": 0.75, "money_in_usd": 14.98, "margin_usd": 14.23,
         "money_recorded": True, "payers": 1, "cells": {
             "apple": {"money_in": {"USD": 14.98}, "money_in_usd": 14.98, "payers": 1, "recorded": True},
             "google_play": {"money_in": {}, "money_in_usd": 0, "payers": 0, "recorded": False}}},
        {"app": "tr", "label": "TR", "ai_cost_usd": 3, "money_in_usd": 0, "margin_usd": None,
         "money_recorded": False, "payers": 0, "cells": {
             "apple": {"money_in": {}, "money_in_usd": 0, "payers": 0, "recorded": False},
             "google_play": {"money_in": {}, "money_in_usd": 0, "payers": 0, "recorded": False}}}]}
    js = r"""
let _STORES = [{id: 'apple', label: 'App Store'}, {id: 'google_play', label: 'Google Play'}];
""" + "".join(_extract(n) + "\n" for n in ("esc", "storeLabel", "_pfMoney", "_pfOther", "_pfMatrixHtml")) + \
        "console.log(JSON.stringify(_pfMatrixHtml(" + json.dumps(m) + ")));"
    h = _node(js)
    ss, tr = h.split("<tbody>")[1].split("</tr>")[:2]
    assert "&lt;b&gt;SS" in ss and "$14.98" in ss and "1 payer<" in ss
    assert ss.count("not recorded") == 1 and "$14.23" in ss
    assert tr.count("not recorded") == 2 and "n/a" in tr and "-$" not in tr and 'class="pf-dim"' in tr
    assert "Google Play" in h and ">AI cost<" in h


def test_whole_business_margin_counts_no_app_money_but_never_mixes_currencies():
    big = _CARDS["apps"][0]
    usd = _render({"days": 7, "store_filter": [], "apps": [big],
                   "unattributed": [{"product_id": "p", "money_in": {"USD": 2}, "money_in_usd": 2, "fx": {"converted": {}, "unconverted": {}}}]})["h"].split("<article")[1]
    assert "$102" in usd and "$92" in usd and "margin n/a" not in usd
    pln = _render({"days": 7, "store_filter": [], "apps": [big],
                   "unattributed": [{"product_id": "p", "money_in": {"PLN": 39}, "money_in_usd": 0,
                                     "fx": {"converted": {}, "unconverted": {"PLN": 39}}}]})
    total = pln["h"].split("<article")[1]
    assert "$100" in total and "$139" not in total and "margin at least<b>$90.00</b>" in total
    assert "pf-floor pos" in total and "PLN not converted" in total
    assert "plus PLN 39, not converted" in total and "No app: PLN 39 of this" in total
    assert pln["foot"].count("<div>") == 2, "each note on its own line"


def test_footnote_wraps_a_long_product_id():
    css = open("app/static/admin.html").read()
    rule = re.search(r"\.pf-quiet > div \{([^}]*)\}", css)
    assert rule and "overflow-wrap: anywhere" in rule.group(1)


def test_margin_floor_only_without_usd_reads_na_and_the_matrix_says_at_least():
    m = _render({"days": 7, "store_filter": [], "unattributed": [], "apps": [
        {"app": "e", "label": "E", "calls": 1, "callers": 1, "ai_cost_usd": 5, "ai_cost_prior_usd": 0,
         "money_in_usd": 0, "margin_usd": None, "margin_floor_usd": None, "money_recorded": True,
         "money_in": {"total": {"EUR": 9}}, "fx": {"converted": {}, "unconverted": {"EUR": 9}}, "daily": []},
        {"app": "m", "label": "M", "calls": 1, "callers": 1, "ai_cost_usd": 8, "ai_cost_prior_usd": 0,
         "money_in_usd": 3, "margin_usd": None, "margin_floor_usd": -5, "money_recorded": True,
         "money_in": {"total": {"USD": 3, "PLN": 4, "EUR": 1}},
         "fx": {"converted": {}, "unconverted": {"PLN": 4, "EUR": 1}}, "daily": []}],
        "matrix": {"stores": ["apple"], "rows": [
            {"app": "m", "label": "M", "ai_cost_usd": 8, "money_in_usd": 3, "margin_usd": None,
             "margin_floor_usd": -5, "money_recorded": True, "payers": 1,
             "cells": {"apple": {"money_in": {"USD": 3, "PLN": 4}, "money_in_usd": 3, "unconverted": {"PLN": 4},
                                 "payers": 1, "recorded": True}}},
            {"app": "e", "label": "E", "ai_cost_usd": 5, "money_in_usd": 0, "margin_usd": None,
             "margin_floor_usd": None, "money_recorded": True, "payers": 1,
             "cells": {"apple": {"money_in": {"EUR": 9}, "money_in_usd": 0, "unconverted": {"EUR": 9},
                                 "payers": 1, "recorded": True}}}]}})
    cards = m["h"].split("<article")
    e = next(c for c in cards if 'data-app="e"' in c)
    mm = next(c for c in cards if 'data-app="m"' in c)
    assert "margin n/a" in e, "no USD money at all: no floor"
    assert "pf-floor neg" in mm and "-$5.00" in mm and "EUR and PLN not converted" in mm
    assert "at least -$5.00" in m["mx"] and ">n/a<" in m["mx"]
    assert 'class="table-wrap sticky-col pf-mx-scroll" role="region"' in m["mx"] and 'tabindex="0"' in m["mx"]


def test_a_vendor_any_other_app_is_known_by_places_nothing():
    reg = {"apps": {
        "n4": {"bundle_id": "com.weirtech.n400helper"},
        "i7": {"entitlement_products": {"com.weirtech.i765helper.sub": "paid"}},
        "solo": {"bundle_id": "com.solo"}}}
    m = attribute_products(reg, "n4", set(), set())
    assert m.get("com.weirtech.i765helper.unlock") is None, \
        "i765 has no bundle id but its products are com.weirtech, so the vendor is shared"
    assert m.get("com.weirtech.n400helper.plan") == "n4", "the full bundle id still places"
    assert m.get("com.solo.anything") is None, "a two-label bundle id is no catch-all"
    m = attribute_products({"apps": {"n4": {"bundle_id": "com.weirtech.n400helper"}, "ss": {}}},
                           "ss", {"com.weirtech.shouldersurf.plus"}, set())
    assert m.get("com.weirtech.other.x") is None, "the default app's tier products vote too"


def test_product_apps_in_and_index_agree_with_get():
    m = attribute_products({"apps": {"ss": {"bundle_id": "com.shouldersurf.ShoulderSurf"}}}, "ss", set(), set())
    pid = "com.shouldersurf.sub.plus.monthly"
    assert pid in m and m[pid] == "ss" == m.get(pid)
    assert "com.nobody.x" not in m and m.get("com.nobody.x") is None
    with pytest.raises(KeyError):
        m["com.nobody.x"]



def test_converted_money_reads_as_dollars_with_the_charge_beside_it():
    """2026-12-18: PLN valued at its charge day's rate is IN the USD figure
    and the margin, and the card names the as-charged amount next to it."""
    app = {"app": "ss", "label": "SS", "calls": 1, "callers": 1, "ai_cost_usd": 1, "ai_cost_prior_usd": 0,
           "money_in_usd": 27.49, "margin_usd": 26.49, "margin_floor_usd": None, "money_recorded": True,
           "money_in": {"total": {"USD": 9.99, "PLN": 69.99}},
           "fx": {"converted": {"PLN": {"amount": 69.99, "usd": 17.5}}, "unconverted": {}},
           "daily": [_day("2026-12-01", 27.49, 1), _day("2026-12-02", 0, 0)]}
    h = _render({"days": 7, "store_filter": [], "unattributed": [], "apps": [app]})["h"]
    card = h.split('data-app="ss"')[1]
    total = h.split("<article")[1]
    assert "margin<b>$26.49</b>" in card and "$27.49" in card
    assert "includes PLN 69.99 (about $17.50)" in card and "not converted" not in card
    assert "includes PLN 69.99 (about $17.50)" in total and "margin<b>$26.49</b>" in total
