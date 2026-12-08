"""WCAG 2.2 AA on the admin page (qa-ux r6, 2026-12-08): accessible names for
every control, keyboard reach for every clickable element, AA contrast from
the theme tokens, landmarks and the ARIA tabs pattern, a text alternative
for every chart, reduced motion, and Refresh not waiting on the portfolio.

The node tests run the page's own functions against a small fake DOM; the
browser proof (axe-core on every tab, both themes) is in the PR body."""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests.test_admin_load_path import _extract, _node

HTML = (Path(__file__).resolve().parents[1] / "app" / "static" / "admin.html").read_text()

# A DOM just rich enough for _controlName, _a11yPass and wireTabKeyboard:
# elements with attributes, classes, parents, siblings and a selector matcher
# that understands the selector shapes those functions use.
_FAKE_DOM = r"""
function el(tag, attrs = {}, kids = []) {
  const e = {tagName: tag.toUpperCase(), attrs: Object.assign({}, attrs), children: [], parentElement: null,
    textContent: attrs._text || '', dataset: {}, options: attrs._options || null, labels: attrs._labels || [],
    isConnected: true, cellIndex: attrs._cell || 0,
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    hasAttribute(k) { return k in this.attrs; },
    get tabIndex() { return this.attrs.tabindex != null ? +this.attrs.tabindex : -1; },
    set tabIndex(v) { this.attrs.tabindex = String(v); },
    get id() { return this.attrs.id || ''; }, set id(v) { this.attrs.id = v; },
    get className() { return this.attrs.class || ''; }, set className(v) { this.attrs.class = v; },
    get previousElementSibling() { const p = this.parentElement; if (!p) return null; const i = p.children.indexOf(this); return i > 0 ? p.children[i - 1] : null; },
    classList: null,
    matches(sel) { return sel.split(',').some(s => matchOne(this, s.trim())); },
    closest(sel) { let n = this; while (n) { if (n.matches && n.matches(sel)) return n; n = n.parentElement; } return null; },
    querySelectorAll(sel) { const out = []; const walk = n => n.children.forEach(c => { if (c.matches(sel)) out.push(c); walk(c); }); walk(this); return out; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    insertBefore(n, ref) { n.parentElement = this; const i = this.children.indexOf(ref); this.children.splice(i < 0 ? 0 : i, 0, n); },
  };
  e.classList = {contains: c => (' ' + e.className + ' ').includes(' ' + c + ' ')};
  kids.forEach(k => { k.parentElement = e; e.children.push(k); });
  return e;
}
function matchOne(e, s) {
  s = s.replace(/:scope > /, '');
  const not = s.match(/:not\(\[(\w[\w-]*)="([^"]*)"\]\)/);
  if (not) { if (e.getAttribute(not[1]) === not[2]) return false; s = s.replace(not[0], ''); }
  const m = s.match(/^([a-z0-9]*)((?:\.[\w-]+)*)((?:\[[^\]]+\])*)$/i);
  if (!m) return false;
  if (m[1] && e.tagName !== m[1].toUpperCase()) return false;
  for (const c of (m[2] || '').split('.').filter(Boolean)) if (!e.classList.contains(c)) return false;
  for (const a of (m[3] || '').match(/\[[^\]]+\]/g) || []) {
    const [, k, v] = a.match(/\[([\w-]+)(?:="([^"]*)")?\]/);
    if (!e.hasAttribute(k) || (v !== undefined && e.getAttribute(k) !== v)) return false;
  }
  return true;
}
"""


_SKIP = re.search(r"^const _KBD_SKIP = .*;$", HTML, re.M).group(0)


def _run(body, fns):
    return _node(_FAKE_DOM + _SKIP + "\n" + "".join(_extract(n) + "\n" for n in fns) + body)


def test_every_control_gets_a_name_and_an_explicit_one_wins():
    out = _run(r"""
const titled = el('select', {title: 'Window'});
const explicit = el('select', {'aria-label': 'Time window', title: 'x'});
const labelled = el('input', {_labels: [{}]});
const capSel = el('select', {id: 'pcc-locale-free'});
const cap = el('div', {}, [el('div', {class: 'lbl', _text: 'Project Chat context cap (chars)'}), el('div', {}, [capSel])]);
const hard = el('input', {type: 'number'});
el('div', {}, [el('span', {_text: 'Hard cap'}), hard]);
const cellSel = el('select', {_cell: 1});
const td = el('td', {_cell: 1}, [cellSel]);
const table = el('table', {}, [el('tbody', {}, [el('tr', {}, [el('td'), td])])]);
table.tHead = {rows: [{cells: [{textContent: 'User'}, {textContent: 'Tier'}]}]};
const bare = el('select', {_options: [{textContent: 'All models'}]});
const idOnly = el('textarea', {id: 'upsell-text'});
console.log(JSON.stringify([titled, explicit, labelled, capSel, hard, cellSel, bare, idOnly].map(_controlName)));
""", ("_controlName",))
    assert out == ["Window", None, None, "Project Chat context cap (chars)", "Hard cap", "Tier",
                   "All models", "upsell text"]


def test_the_pass_names_controls_and_makes_clickables_keyboard_reachable():
    out = _run(r"""
const sel = el('select', {title: 'Window'});
const th = el('th', {onclick: 'sortUserTable(1)'});
const div = el('div', {onclick: 'openConfig(1)'});
const own = el('div', {onclick: 'x()', onkeydown: 'y()'});
const back = el('div', {onclick: 'if (event.target === this) closePalette()'});
const btn = el('button', {onclick: 'go()'});
const scroll = el('div', {class: 'table-wrap scroll-y'});
const pill = el('span', {onclick: 'openLang(1)'});
const card = el('div', {onclick: 'openConfig(2)'}, [pill]);
const root = el('div', {}, [sel, th, div, own, back, btn, scroll, card]);
_a11yPass(root);
const a = e => ({kbd: e.hasAttribute('data-kbd'), tab: e.getAttribute('tabindex'), role: e.getAttribute('role'), label: e.getAttribute('aria-label')});
console.log(JSON.stringify({sel: a(sel), th: a(th), div: a(div), own: a(own), back: a(back), btn: a(btn), scroll: a(scroll), card: a(card), pill: a(pill)}));
""", ("_controlName", "_a11yPass")).copy()
    js_skip = re.search(r"const _KBD_SKIP = '([^']+)';", HTML).group(1)
    assert "[onkeydown]" in js_skip and "button" in js_skip
    assert out["sel"]["label"] == "Window"
    assert out["th"] == {"kbd": True, "tab": "0", "role": None, "label": None}, "a header keeps its role"
    assert out["div"] == {"kbd": True, "tab": "0", "role": "button", "label": None}
    assert not out["own"]["kbd"], "an element with its own key handler is left alone"
    assert not out["back"]["kbd"], "a backdrop click is not a control"
    assert not out["btn"]["kbd"], "a real button needs nothing"
    assert out["scroll"]["tab"] == "0", "a scrolling table a keyboard can reach"
    assert out["card"] == {"kbd": True, "tab": "0", "role": None, "label": None}, \
        "a card holding its own controls is reachable but is not a button (nested-interactive)"
    assert out["pill"]["role"] == "button" and out["pill"]["kbd"]
    assert re.search(r"span\[data-kbd\] \{[^}]*min-height: 24px; min-width: 24px;", HTML), "2.5.8 target size"


def test_enter_and_space_click_a_kbd_element_and_the_pass_reruns_on_new_nodes():
    fn = _extract("_wireA11y")
    assert "e.key !== 'Enter' && e.key !== ' '" in fn and "el.click()" in fn
    assert "hasAttribute('data-kbd')" in fn
    assert "new MutationObserver" in fn and "childList: true, subtree: true" in fn
    assert "_wireA11y();" in HTML


def test_tabs_are_one_stop_with_panels_and_an_h2_each():
    out = _run(r"""
const mk = (name, on) => { const t = el('div', {role: 'tab', class: 'tab' + (on ? ' active' : ''), _text: name.toUpperCase()}); t.dataset.tab = name; t.focus = () => {}; return t; };
const tabs = [mk('overview', true), mk('users', false)];
const strip = el('div', {class: 'tabs', role: 'tablist'}, tabs);
strip.addEventListener = () => {};
const panels = {'tab-overview': el('div', {id: 'tab-overview'}), 'tab-users': el('div', {id: 'tab-users'})};
const document = {querySelector: () => strip, getElementById: id => panels[id],
  createElement: tag => el(tag)};
function MutationObserver() { return {observe() {}}; }
wireTabKeyboard();
console.log(JSON.stringify({
  tabs: tabs.map(t => [t.id, t.getAttribute('aria-controls'), t.getAttribute('tabindex'), t.getAttribute('aria-selected')]),
  panels: Object.values(panels).map(p => [p.getAttribute('role'), p.getAttribute('aria-labelledby'), p.children[0] && p.children[0].tagName, p.children[0] && p.children[0].textContent]),
}));
""", ("wireTabKeyboard",))
    assert out["tabs"] == [["tabbtn-overview", "tab-overview", "0", "true"],
                           ["tabbtn-users", "tab-users", "-1", "false"]], "roving tabindex: one stop"
    assert out["panels"] == [["tabpanel", "tabbtn-overview", "H2", "OVERVIEW"],
                             ["tabpanel", "tabbtn-users", "H2", "USERS"]]


def test_landmarks_skip_link_and_one_h1():
    dash = HTML.split('<div id="dashboard">', 1)[1].split("<script>", 1)[0]
    assert '<a class="skip-link" href="#main"' in dash
    assert '<header class="header-row">' in dash and '<nav aria-label="Dashboard sections">' in dash
    assert dash.index("<nav") < dash.index('<main id="main" tabindex="-1">') < dash.index('id="tab-overview"')
    assert dash.index('id="tab-alerts"') < dash.index("</main>")
    assert dash.count("<h1") == 1 and "<h2" not in dash, "the subtitle is not a heading; sections get the h2s"
    assert 'id="period" aria-label="Time window"' in dash


def test_every_chart_and_map_gets_a_text_alternative():
    out = _run(r"""
console.log(JSON.stringify([
  _chartSummary('Daily trend', {chart: {type: 'line'}, xaxis: {categories: ['Dec 1', 'Dec 2', 'Dec 3']},
    series: [{name: 'Meetings', data: [3, 9, 4]}, {name: 'Cost', data: [1, 2, 5]}]}),
  _chartSummary('Tier mix', {chart: {type: 'donut'}, labels: ['Free', 'Plus'], series: [30, 10]}),
  _chartSummary('MRR', {chart: {type: 'area'}, series: [{name: 'MRR', data: [[Date.UTC(2026, 10, 1), 5], [Date.UTC(2026, 11, 1), 8]]}]}),
]));
""", ("_chartSummary",))
    assert out[0] == ("Daily trend, line chart. From Dec 1 to Dec 3. Meetings: latest 4, highest 9 at Dec 2; "
                      "Cost: latest 5, highest 5 at Dec 3.")
    assert out[1] == "Tier mix, donut chart. Free 30 (75%), Plus 10 (25%)."
    assert out[2] == "MRR, area chart. From 2026-11-01 to 2026-12-01. MRR: latest 8, highest 8 at 2026-12-01."
    rc = _extract("_renderChart")
    assert "setAttribute('role', 'img')" in rc and "_chartSummary(_chartTitle(el), options)" in rc
    assert HTML.count("new ApexCharts(") == 1, "every Apex chart goes through _renderChart"
    dm = _extract("_drawHeatMap")
    assert "host.setAttribute('role', 'img')" in dm and "aria-label" in dm


def test_reduced_motion_turns_chart_animation_off():
    out = _run(r"""
const window = {matchMedia: q => ({matches: q.includes('reduce')})};
const matchMedia = window.matchMedia;
const target = el('div', {id: 'c'});
const document = {getElementById: () => target};
const _telCharts = {}; const _telTheme = {}; const _telForeground = '#fff'; const _telGrid = '#000';
function _isLight() { return false; } function _escChartText() {} function _chartTitle() { return 'T'; }
let seen = null;
function ApexCharts(e, o) { seen = o; this.render = () => {}; this.destroy = () => {}; }
_renderChart('c', {chart: {type: 'line'}, series: [{name: 'A', data: [1, 2]}]});
const first = seen;
_renderChart('c', {chart: {type: 'bar', animations: {enabled: true}}, series: [{name: 'A', data: [1, 2]}]});
console.log(JSON.stringify({anim: first.chart.animations.enabled, callerAnim: seen.chart.animations.enabled,
  role: target.getAttribute('role'), label: first && target.getAttribute('aria-label')}));
""", ("_reducedMotion", "_chartSummary", "_renderChart"))
    assert out["anim"] is False and out["role"] == "img"
    assert out["callerAnim"] is False, "a caller asking for animation does not override reduced motion"
    assert out["label"] == "T, bar chart. A: latest 2, highest 2.", out["label"]
    assert "zoomAnimate: !_reducedMotion()" in HTML
    assert "@media (prefers-reduced-motion: reduce)" in HTML


def _tokens(block_re):
    m = re.search(block_re + r"\s*\{(.*?)\n\s*\}", HTML, re.S)
    return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", m.group(1)))


def _lum(hexc):
    h = hexc.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _ratio(a, b):
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _over(fg_rgba, bg):
    """A translucent badge fill over its card."""
    r, g, b, a = fg_rgba
    bh = bg.lstrip("#")
    base = [int(bh[i:i + 2], 16) for i in (0, 2, 4)]
    return "#" + "".join(f"{round(c * a + o * (1 - a)):02x}" for c, o in zip((r, g, b), base))


def test_text_tokens_pass_aa_in_both_themes():
    dark = dict(re.findall(r"(--[\w-]+):\s*([^;]+);", HTML.split(":root {", 1)[1].split("\n  }", 1)[0]))
    light = _tokens(r':root\[data-theme="light"\]')
    for name, t in (("dark", dark), ("light", light)):
        assert _ratio(t["--on-accent"], t["--accent"]) >= 4.5, name
        assert _ratio(t["--text-dim"], t["--surface"]) >= 4.5, name
        for c in ("--red", "--orange", "--green"):
            assert _ratio(t[c], t["--surface"]) >= 4.5, (name, c)
    # Errors-tab badges: the colour on its own 15% tint, on a white card.
    assert _ratio(light["--red"], _over((248, 81, 73, 0.15), "#ffffff")) >= 4.5
    assert _ratio(light["--orange"], _over((210, 153, 34, 0.15), "#ffffff")) >= 4.5
    assert _ratio(dark["--on-accent"], dark["--green"]) >= 4.5, "Send Test reads on green"


def test_no_text_is_dimmed_by_opacity_or_white_on_accent():
    assert ".pf-dim { opacity" not in HTML
    assert "background: var(--accent); color: #fff" not in HTML
    assert "background:var(--accent);color:#fff" not in HTML and "background:var(--green);color:#fff" not in HTML
    assert '<span style="opacity:.6">production</span>' not in HTML and 'opacity:.4">same for all' not in HTML
    assert '<span style="opacity:0.75">on ' not in HTML, "the build badge"
    assert re.search(r"\.share-row:focus-visible, \.heat-row:focus-visible, \[data-kbd\]:focus-visible[^{]*\{\s*outline: 2px solid var\(--accent\)", HTML)


def test_refresh_does_not_start_portfolio_or_digest_beside_the_group():
    fn = _extract("refresh")
    settle = fn.index("await Promise.allSettled(")
    assert fn.index("loadPortfolio(days)") > settle and fn.index("loadDigest()") > settle
    assert "await loadPortfolio" not in fn and "await loadDigest" not in fn


def test_trend_says_near_zero_past_a_tenfold_rise():
    out = _run(r"""
console.log(JSON.stringify([_pfTrend('AI cost', 112, 100, 7), _pfTrend('AI cost', 50, 100, 1),
  _pfTrend('AI cost', 599, 1, 30), _pfTrend('cost', 5, 0, 7)]));
""", ("_pfTrend",))
    assert out == ["AI cost up 12% on the prior 7 days", "AI cost down 50% on the prior day",
                   "AI cost up from near zero on the prior 30 days", ""]


def test_the_page_reads_the_registry_display_name():
    fn = _extract("loadAppFilter")
    assert "label: a.display_name || a.label" in fn
    assert '<option value="shouldersurf">ShoulderSurf</option>' not in HTML
