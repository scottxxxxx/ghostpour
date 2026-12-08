"""The admin dashboard's store dimension (App Store today, Google Play and
Amazon Appstore next).

The store filter is derived from the app registry the same way the app filter
is, and every read treats a row with no store (no column yet, or NULL) as
Apple's, so this works before and after the store layer adds the column.

Both table shapes are exercised: the column absent (main today) and present
(added here with the store layer's exact DDL, NOT NULL DEFAULT 'apple').
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

import pytest

from app.services.admin_stores import (
    parse_store_filter, registry_stores, store_label, stores_for_app,
)
from tests.conftest import _insert_user

ADMIN = {"X-Admin-Key": "test-admin-key"}
NOW = datetime.now(timezone.utc).isoformat()


# --- registry -----------------------------------------------------------------

def test_apple_needs_a_bundle_id_and_extra_stores_come_from_the_registry():
    # The registry's rule (#1294): Apple only with a bundle_id, sorted.
    assert stores_for_app({}) == []
    assert stores_for_app({"bundle_id": "com.x"}) == ["apple"]
    assert stores_for_app({"stores": {"google_play": {"products": {}}}}) == ["google_play"]
    assert stores_for_app({"bundle_id": "com.x", "stores": {"google_play": {}, "amazon": {}}}) == [
        "amazon", "apple", "google_play"]
    reg = {"apps": {"a": {"bundle_id": "a"}, "b": {"bundle_id": "b", "stores": {"google_play": {}}},
                    "c": {"bundle_id": "c", "stores": {"amazon": {}, "google_play": {}}}}}
    out = registry_stores(reg)
    assert [s["id"] for s in out] == ["apple", "amazon", "google_play"]
    assert out[0]["apps"] == ["a", "b", "c"]
    assert next(s for s in out if s["id"] == "google_play")["apps"] == ["b", "c"]
    # An id nobody labelled still shows, as itself.
    assert store_label("galaxy_store") == "galaxy_store"
    assert store_label("google_play") == "Google Play"


def test_store_filter_parses_like_the_app_filter():
    assert parse_store_filter(None) == ()
    assert parse_store_filter("") == ()
    assert parse_store_filter(" Apple, google_play,apple ") == ("apple", "google_play")


def test_admin_apps_carries_stores_additively(client):
    r = client.get("/webhooks/admin/apps", headers=ADMIN)
    assert r.status_code == 200
    body = r.json()
    # The fields the shipped page already reads are unchanged.
    assert body["default_app"]
    assert all({"id", "label"} <= set(a) for a in body["apps"])
    assert body["stores"][0]["id"] == "apple"
    assert body["stores"][0]["label"] == "App Store"
    real = [a for a in body["apps"] if a["id"] != "unknown"]
    assert real and all(a["stores"][0] == "apple" for a in real)


# --- reads ----------------------------------------------------------------------

def _seed(db_path: str, with_column: bool):
    conn = sqlite3.connect(db_path)
    if with_column:
        for t in ("subscription_events", "subscription_status", "purchases"):
            try:
                conn.execute(f"ALTER TABLE {t} ADD COLUMN store TEXT NOT NULL DEFAULT 'apple'")
            except sqlite3.OperationalError:
                pass  # the store layer already added it
    conn.commit()
    conn.close()
    uid = "store-test-user"
    _insert_user(db_path, user_id=uid, tier="plus")
    conn = sqlite3.connect(db_path)
    rows = [("apple", "ot-apple", 4.99)]
    if with_column:
        rows.append(("google_play", "ot-gp", 7.00))
    for store, otid, price in rows:
        cols = "original_transaction_id,user_id,product_id,tier,environment,status,auto_renew_status,price_paid,currency,expires_at,paid_ever,checked_at,source"
        vals = [otid, uid, "p", "plus", "Production", 1, 1, price, "USD", "2099-01-01", 1, NOW, "test"]
        if with_column:
            cols += ",store"
            vals.append(store)
        conn.execute(f"INSERT INTO subscription_status ({cols}) VALUES ({','.join('?' * len(vals))})", vals)
        ecols = "id,user_id,event_type,product_id,original_transaction_id,transaction_id,environment,source,effective_at,recorded_at,price_paid,currency"
        evals = [str(uuid.uuid4()), uid, "renewed", "p", otid, otid + "-1", "Production", "assn", NOW, NOW, price, "USD"]
        if with_column:
            ecols += ",store"
            evals.append(store)
        conn.execute(f"INSERT INTO subscription_events ({ecols}) VALUES ({','.join('?' * len(evals))})", evals)
        pcols = "transaction_id,original_transaction_id,user_id,product_id,grants,status,environment,purchased_at,recorded_at,source,price_paid,currency"
        pvals = ["u-" + otid, "u-" + otid, uid, "unlock.x", "[]", "granted", "Production", NOW, NOW, "test", price, "USD"]
        if with_column:
            pcols += ",store"
            pvals.append(store)
        conn.execute(f"INSERT INTO purchases ({pcols}) VALUES ({','.join('?' * len(pvals))})", pvals)
    conn.commit()
    conn.close()


def _get(client, path, store=None):
    q = f"{'&' if '?' in path else '?'}store={store}" if store is not None else ""
    r = client.get(f"/webhooks/admin/{path}{q}", headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("with_column", [False, True], ids=["no-store-column", "store-column"])
def test_store_filter_narrows_subscriptions_events_and_unlocks(client, tmp_db_path, with_column):
    _seed(tmp_db_path, with_column)
    every = _get(client, "subscriptions")
    apple = _get(client, "subscriptions", "apple")
    gp = _get(client, "subscriptions", "google_play")

    # The echo says what was applied and what it reached (rule 4).
    assert every["store_filter"] == [] and apple["store_filter"] == ["apple"]
    assert apple["store_scoped"] == ["truth"]

    n_all = 2 if with_column else 1
    assert every["truth"]["paying_now"] == n_all
    assert apple["truth"]["paying_now"] == 1
    assert apple["truth"]["received_to_date"] == {"USD": 4.99}
    assert gp["truth"]["paying_now"] == (1 if with_column else 0), \
        "with no store column every row is Apple's, so another store sees none"
    assert {s["store"] for s in every["truth"]["subscribers"]} == (
        {"apple", "google_play"} if with_column else {"apple"})

    ev_all = _get(client, "subscriptions/events")["events"]
    ev_gp = _get(client, "subscriptions/events", "google_play")
    assert len(ev_all) == n_all and ev_gp["store_filter"] == ["google_play"]
    assert len(ev_gp["events"]) == (1 if with_column else 0)

    un_apple = _get(client, "subscriptions/unlocks?days=30", "apple")
    un_gp = _get(client, "subscriptions/unlocks?days=30", "google_play")
    assert un_apple["revenue_production"] == {"USD": 4.99}
    assert un_gp["revenue_production"] == ({"USD": 7.0} if with_column else {})


def test_no_store_param_is_byte_for_byte_the_old_answer(client, tmp_db_path):
    # The page that is live today sends no store param; its answer must not
    # move. Same request with an empty filter is the same body.
    _seed(tmp_db_path, False)
    a = _get(client, "subscriptions")
    b = _get(client, "subscriptions", "")
    a.pop("store_filter"), b.pop("store_filter")
    a["truth"].pop("last_checked_at"), b["truth"].pop("last_checked_at")
    assert a == b


# --- the page -------------------------------------------------------------------

import shutil  # noqa: E402

from tests.test_admin_load_path import _extract, _node  # noqa: E402

needs_node = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is needed to evaluate the page's JS")

_PAGE_STUB = r"""
let _APPS = [], _STORES = [], _DEFAULT_APP = 'shouldersurf', _activeTab = 'subscriptions';
const els = {};
function el(id) {
  const e = {id, value: '', checked: false, options: [], textContent: ''};
  Object.defineProperty(e, 'innerHTML', {set(v) {
    this._h = v;
    this.options = [...v.matchAll(/<option value="([^"]*)">([^<]*)</g)].map(m => ({value: m[1], label: m[2]}));
  }, get() { return this._h; }});
  return e;
}
const document = {getElementById: id => els[id] || (els[id] = el(id)), querySelectorAll: () => []};
function applyAppFilter() {}
function _checkedApps() { return []; }
function _showTab() {}
let location = {hash: ''};
"""


def _page(js_tail):
    fns = ["esc", "loadAppFilter", "storeQuery", "storeLabel", "_viewHash", "_restoreViewState"]
    return _node(_PAGE_STUB + "\n".join(_extract(f) for f in fns) + js_tail)


@needs_node
def test_store_select_is_built_from_the_registry_and_rides_every_url():
    out = _page("""
    loadAppFilter([], 'shouldersurf', [{id: 'apple', label: 'App Store'}, {id: 'google_play', label: 'Google Play'}]);
    const opts = els.store.options.map(o => o.value);
    const none = storeQuery();
    els.store.value = 'google_play';
    console.log(JSON.stringify({opts, none, q: storeQuery(), hash: _viewHash(), label: storeLabel('google_play')}));
    """)
    assert out["opts"] == ["", "apple", "google_play"]
    assert out["none"] == ""
    assert out["q"] == "&store=google_play"
    assert "&store=google_play" in out["hash"]
    assert out["label"] == "Google Play"


@needs_node
def test_an_older_server_with_no_store_list_still_offers_apple():
    out = _page("""
    loadAppFilter([], 'shouldersurf', undefined);
    console.log(JSON.stringify(els.store.options.map(o => o.value)));
    """)
    assert out == ["", "apple"]


@needs_node
def test_a_shared_link_restores_a_known_store_and_ignores_an_unknown_one():
    out = _page("""
    loadAppFilter([], 'shouldersurf', [{id: 'apple', label: 'App Store'}]);
    location.hash = '#tab=subscriptions&store=apple';
    _restoreViewState();
    const known = els.store.value;
    els.store.value = '';
    location.hash = '#tab=subscriptions&store=nosuchstore';
    _restoreViewState();
    console.log(JSON.stringify({known, unknown: els.store.value}));
    """)
    assert out == {"known": "apple", "unknown": ""}


def test_subscription_fetches_carry_the_store_filter():
    src = open("app/static/admin.html").read()
    for path in ("/webhooks/admin/subscriptions${storeQuery()",
                 "/webhooks/admin/subscriptions/events?limit=200${storeQuery()}",
                 "/webhooks/admin/subscriptions/unlocks?days=365${storeQuery()}"):
        assert path in src, f"{path} does not follow the store filter"
