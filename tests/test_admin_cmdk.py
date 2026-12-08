"""Command palette (Cmd+K / Ctrl+K), 2026-12-08: what it offers for a query,
and the ARIA it is built on."""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests.test_admin_load_path import _extract, _node

HTML = (Path(__file__).resolve().parents[1] / "app" / "static" / "admin.html").read_text()

_CTX = {"tabs": [{"id": "overview", "label": "Overview"}, {"id": "latency", "label": "Performance"},
                 {"id": "users", "label": "Users"}],
        "apps": [{"id": "shouldersurf", "label": "ShoulderSurf"}, {"id": "n400", "label": "N-400 Helper"},
                 {"id": "unknown", "label": "Unknown"}],
        "stores": [{"id": "apple", "label": "App Store"}, {"id": "google_play", "label": "Google Play"}]}


def _items(q, ctx):
    out = _node(_extract("_paletteItems") +
                f"console.log(JSON.stringify(_paletteItems({json.dumps(q)}, {json.dumps(ctx)})));")
    return [(i["kind"], i["label"], i["run"]) for i in out]


def test_empty_query_lists_tabs_apps_stores_periods_and_actions():
    kinds = {k for k, _, _ in _items("", dict(_CTX, users=None))}
    assert kinds == {"Tab", "App", "Store", "Period", "Action", "User"}
    labels = [lab for _, lab, _ in _items("", dict(_CTX, users=None))]
    assert "Unknown" not in labels and "Load users to search them" in labels


def test_prefix_beats_substring_and_subsequence_matches():
    got = _items("perf", dict(_CTX, users=None))
    assert got[0] == ("Tab", "Performance", {"tab": "latency"})
    assert _items("n4h", dict(_CTX, users=None))[0][1] == "N-400 Helper"
    # "App Store" starts with the query; "All apps" only has a word that does,
    # and comes first in the list, so only the ranking puts App Store on top.
    assert _items("app", dict(_CTX, users=None))[0][1] == "App Store"
    assert _items("zzzz", dict(_CTX, users=None)) == []


def test_users_are_searchable_once_loaded():
    ctx = dict(_CTX, users=[{"id": "u1", "email": "pat@example.com"}, {"id": "u2", "email": "sam@example.com"}])
    got = _items("sam", ctx)
    assert got[0] == ("User", "sam@example.com", {"user": "u2", "email": "sam@example.com"})
    assert all(k != "User" for k, _, _ in _items("", ctx)), "no wall of users before typing"


def test_one_store_means_no_store_commands():
    assert all(k != "Store" for k, _, _ in _items("", dict(_CTX, stores=[{"id": "apple"}], users=None)))


def test_dialog_is_a_modal_combobox_over_a_listbox():
    box = HTML.split('id="cmdk"', 1)[1].split("</div>\n</div>", 1)[0]
    assert 'role="dialog" aria-modal="true" aria-labelledby="cmdk-label"' in box
    assert 'role="combobox"' in box and 'aria-controls="cmdk-list"' in box and 'role="listbox"' in box
    paint = _extract("_paintPalette")
    assert "aria-activedescendant" in paint and 'role="option" aria-selected=' in paint
    assert "esc(it.label)" in paint and "esc(it.kind)" in paint
    keys = HTML.split("// Command palette (2026-12-08).", 1)[1]
    for k in ("'Escape'", "'ArrowDown'", "'ArrowUp'", "'Enter'", "'Tab'", "e.metaKey || e.ctrlKey"):
        assert k in keys, k
    assert "_cmdkReturn.focus()" in _extract("closePalette"), "focus goes back where it was"


def test_result_count_is_announced_and_a_user_jump_focuses_the_panel():
    js = r"""
const els = {};
const mk = id => els[id] || (els[id] = {id, innerHTML: '', textContent: '', hidden: false, attrs: {},
  setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; },
  focus() { focused = id; }, scrollIntoView() {}});
let focused = null;
const document = {getElementById: mk, activeElement: null, querySelectorAll: () => []};
let _cmdkItems = [], _cmdkActive = 0, _cmdkReturn = null;
let tab = null;
function switchTab(t) { tab = t; }
function showUserDetail() { return Promise.resolve(); }
""" + "".join(_extract(n) + "\n" for n in ("esc", "_paintPalette", "closePalette", "_runPalette")) + r"""
_cmdkItems = [{label: 'a', kind: 'Tab', run: {tab: 'x'}}, {label: 'b', kind: 'Tab', run: {tab: 'y'}}];
_paintPalette();
const two = els['cmdk-count'].textContent;
_cmdkItems = [];
_paintPalette();
const none = els['cmdk-count'].textContent;
_cmdkItems = [{label: 'u', kind: 'User', run: {user: 'u1', email: 'e'}}];
_runPalette(0);
setTimeout(() => console.log(JSON.stringify({two, none, tab, focused})), 0);
"""
    out = _node(js)
    assert out["two"] == "2 results" and out["none"] == "No results"
    assert out["tab"] == "users" and out["focused"] == "user-detail-title"
    box = HTML.split('id="cmdk"', 1)[1].split("</div>\n</div>", 1)[0]
    assert 'id="cmdk-count" class="sr-only" role="status" aria-live="polite"' in box
