"""Admin dashboard defects found in the 2026-12-08 audit (headless Chrome at
1440 and 390 px against a temp DB with synthetic fixtures).

1. App names came from three hand-kept maps (Configs, Campaigns, Usage by
   Place) instead of the /admin/apps registry the app filter already reads,
   so N-400 and I-765 config sections were headed by their raw ids and a new
   app needed three edits before it showed up by name.
2. The campaign editor's App select was four hardcoded <option> tags.
3. A heat map built while its tab was hidden measured a 0x0 box, and the
   updateSize() on first open wrote scale(NaN): two console errors on every
   first open of Users.
4. Live Log rows at phone width gave the path cell zero width, so no row
   showed which endpoint it was.

The JS checks are EXECUTED in node with the page's own functions, reusing
the extractor from tests/test_admin_load_path.py.
"""

import re
import shutil

import pytest

from tests.test_admin_load_path import _extract, _node

HTML = "app/static/admin.html"

needs_node = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is needed to evaluate the page's JS")


def _src():
    return open(HTML).read()


_REGISTRY = """
let _APPS = [
  {id: 'shouldersurf', label: 'ShoulderSurf'},
  {id: 'techrehearsal', label: 'Tech Rehearsal'},
  {id: 'n400', label: 'N-400 Helper'},
  {id: 'newapp', label: 'Brand New App'},
  {id: 'unknown', label: 'Unknown / unattributed'},
];
let _DEFAULT_APP = 'shouldersurf';
const esc = s => String(s);
"""


@needs_node
def test_app_label_and_order_come_from_the_registry():
    js = _REGISTRY + _extract("appLabel") + "\n" + _extract("appOrder") + """
    console.log(JSON.stringify({
      n400: appLabel('n400'), fresh: appLabel('newapp'), shared: appLabel('shared'),
      stray: appLabel('zzz'),
      order: appOrder(['shared', 'zzz', 'newapp', 'shouldersurf', 'n400']),
    }));"""
    out = _node(js)
    assert out["n400"] == "N-400 Helper"
    # A newly registered app is named on every panel with no code change.
    assert out["fresh"] == "Brand New App"
    assert out["shared"] == "Shared / Internal"
    assert out["stray"] == "zzz"
    assert out["order"] == ["shouldersurf", "n400", "newapp", "zzz", "shared"]


def test_no_panel_keeps_its_own_app_label_map():
    src = _src()
    for gone in ("CONFIG_APP_LABELS", "CONFIG_APP_ORDER", "placeApps", "CAMPAIGN_APPS"):
        assert gone not in src, f"{gone} is a hand-kept app list; use appLabel()/appOrder()"


@needs_node
def test_campaign_app_select_is_built_from_the_registry():
    js = _REGISTRY + _extract("_fillCampaignAppSelect") + """
    const sel = {innerHTML: '', options: []};
    Object.defineProperty(sel, 'innerHTML', {set(v) {
      this._h = v;
      this.options = [...v.matchAll(/value="([^"]+)"/g)].map(m => ({value: m[1]}));
    }, get() { return this._h; }});
    const document = {getElementById: () => sel};
    const fresh = _fillCampaignAppSelect();
    const kept = _fillCampaignAppSelect('retiredapp');
    console.log(JSON.stringify({fresh, kept}));"""
    out = _node(js)
    assert out["fresh"] == ["shouldersurf", "techrehearsal", "n400", "newapp"], \
        "unknown is not a target app, every registered app is"
    assert out["kept"][-1] == "retiredapp", "an existing campaign's app must stay selectable"


@needs_node
def test_a_hidden_heat_map_is_deferred_not_built():
    body = _extract("_drawHeatMap")
    js = """
    let built = 0;
    function _cssVar() { return ''; } function _isLight() { return false; } function _themeColor(c) { return c; } function _reducedMotion() { return false; } function _chartTitle() { return ''; } function _chartSummary() { return ''; }
    function jsVectorMap() { built++; this.regions = {}; }
    const _heatMaps = {m: {view: 'world', countryValues: {US: 3}, stateValues: {}}};
    const el = {offsetWidth: 0, innerHTML: '', querySelector: () => null, classList: {toggle(){}}};
    const document = {getElementById: id => id === 'm' ? el : null};
    """ + body + """
    _drawHeatMap('m');
    const hidden = {built, deferred: _heatMaps.m.deferred};
    console.log(JSON.stringify(hidden));"""
    out = _node(js)
    assert out == {"built": 0, "deferred": True}


def test_deferred_maps_are_drawn_when_a_tab_opens_and_on_resize():
    src = _src()
    switch = _extract("switchTab")
    assert "_drawDeferredHeatMaps();" in switch
    resize = src[src.index("window.addEventListener('resize'"):]
    resize = resize[:resize.index("\n});") + 4]
    assert "_drawDeferredHeatMaps();" in resize
    draw = _extract("_drawDeferredHeatMaps")
    assert "st.deferred" in draw and "el.offsetWidth" in draw


def test_live_log_path_gets_its_own_line_on_a_phone():
    src = _src()
    rows = _extract("renderLiveLogEntries")
    assert 'class="ll-path"' in rows and 'class="ll-row"' in rows
    phone = re.search(r"@media \(max-width: 600px\) \{(.*?)\n  \}", src, re.S)
    assert phone, "the 600 px media block is missing"
    assert re.search(r"\.ll-path\s*\{[^}]*flex-basis:\s*100%", phone.group(1)), \
        "under 600 px the path must take a full line or it gets zero width"
    assert re.search(r"\.ll-path\s*\{[^}]*min-width:\s*0", src)


def test_a_hidden_map_never_gets_a_transform_from_a_zero_size():
    """QA round 3: the library's own resize handler reached the
    _applyTransform override for maps in hidden tabs and drew scale(NaN)."""
    from tests.test_admin_load_path import _extract, _node
    out = _node(_extract("_heatPanRange") + _extract("_freeHeatPan") + r"""
    const calls = [];
    const mk = (w, h, off) => ({_width: w, _height: h, container: {offsetWidth: off}, scale: 2, _baseScale: 1,
      _defaultWidth: 100, _defaultHeight: 50, transX: 0, transY: 0,
      canvas: {applyTransformParams: (...a) => calls.push(a)}, _repositionLabels() {},
      _applyTransform() { calls.push('strict'); }});
    const hidden = mk(0, 0, 0), visible = mk(400, 200, 400);
    _freeHeatPan(hidden); _freeHeatPan(visible);
    hidden._applyTransform(); const afterHidden = calls.length;
    visible._applyTransform();
    console.log(JSON.stringify({afterHidden, after: calls.length}));
    """)
    assert out == {"afterHidden": 0, "after": 1}
