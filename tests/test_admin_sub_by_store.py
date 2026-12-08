"""Subscriptions: truth.by_store (#1312) as a table under the headline,
narrowed by the store filter (2026-12-08)."""
from __future__ import annotations

import json

from tests.test_admin_load_path import _extract, _node

_TRUTH = {"by_store": [
    {"store": "apple", "app_id": None, "subscriptions": 5, "paying_now": 3, "trialing": 1, "on_offer": 1,
     "billing_retry": 0, "lapsed": 2, "mrr_recognized_usd": 29.97, "mrr_recognized_net_usd": 25.47, "net_factor": 0.85},
    {"store": "google_play", "app_id": None, "subscriptions": 0, "paying_now": 0, "trialing": 0, "on_offer": 0,
     "billing_retry": 0, "lapsed": 0, "mrr_recognized_usd": 0, "mrr_recognized_net_usd": None, "net_factor": None},
], "app_plans_by_store": [{"store": "apple", "app_id": "n400", "active_production": 7, "total": 9},
                          {"store": "apple", "app_id": "i765", "active_production": 2, "total": 2}]}


def _render(truth, picked):
    js = r"""
let _DEFAULT_APP = 'shouldersurf';
const _APPS = [{id: 'shouldersurf', label: 'Shoulder Surf'}, {id: 'n400', label: 'N-400 <Helper>'}, {id: 'i765', label: 'I-765'}];
let _STORES = [{id: 'apple', label: 'App Store'}, {id: 'google_play', label: 'Google Play'}];
""" + "".join(_extract(n) + "\n" for n in ("esc", "appLabel", "storeLabel", "_subByStoreHtml")) + \
        f"console.log(JSON.stringify(_subByStoreHtml({json.dumps(truth)}, {json.dumps(picked)})));"
    return _node(js)


def test_every_store_shows_with_no_filter_and_net_is_na_without_commission():
    h = _render(_TRUTH, [])
    rows = h.split("<tbody>")[1].split("</tr>")[:-1]
    assert len(rows) == 4
    assert "Shoulder Surf" in rows[0] and "$29.97" in rows[0] and "$25.47" in rows[0]
    assert "Google Play" in rows[1] and "n/a" in rows[1] and "text-dim" in rows[1]
    # Apps that sell only their own plans have no by_store row and still show.
    assert "N-400 &lt;Helper&gt;" in rows[2] and ">7<" in rows[2] and "text-dim" not in rows[2]
    assert "I-765" in rows[3] and ">2<" in rows[3]


def test_the_store_filter_narrows_the_rows():
    h = _render(_TRUTH, ["google_play"])
    assert "Google Play" in h and "App Store" not in h


def test_an_older_server_without_by_store_hides_the_card():
    assert _render({}, []) == ""
