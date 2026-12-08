"""Light mode (2026-12-08): tokens on :root, a prefers-color-scheme block, a
manual choice stamped on <html> and kept in localStorage behind try/catch,
and charts re-stepped to light-surface colours of the same hue."""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests.test_admin_load_path import _extract, _node

HTML = (Path(__file__).resolve().parents[1] / "app" / "static" / "admin.html").read_text()


def _block(selector_re):
    m = re.search(selector_re + r"\s*\{(.*?)\n\s*\}", HTML, re.S)
    assert m, selector_re
    return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", m.group(1)))


def test_system_light_and_chosen_light_are_the_same_tokens():
    media = _block(r':root:not\(\[data-theme="dark"\]\)')
    chosen = _block(r':root\[data-theme="light"\]')
    assert media == chosen and media["--chart-mode"] == "light"
    # every light token overrides a dark one that exists
    dark = dict(re.findall(r"(--[\w-]+):\s*([^;]+);", HTML.split(":root {", 1)[1].split("\n  }", 1)[0]))
    assert set(media) <= set(dark), set(media) - set(dark)


def test_saved_choice_is_read_before_paint_and_storage_is_guarded():
    head = HTML.split("<style>", 1)[0]
    assert "localStorage.getItem('gp-admin-theme')" in head and "try {" in head
    fn = _extract("cycleTheme")
    assert re.search(r"try \{[^}]*localStorage\.(setItem|removeItem)", fn)


_JS = r"""
let mode = 'dark';
const document = {documentElement: {dataset: {}}};
function getComputedStyle() { return {getPropertyValue: n => n === '--chart-mode' ? mode : (n === '--text-dim' ? '#526072' : '')}; }
""" + "".join(_extract(n) + "\n" for n in ("_cssVar", "_isLight", "_themeColor", "_lightenOptions")) \
    + "\nconst _LIGHT_STEPS = " + re.search(r"const _LIGHT_STEPS = (\{.*?\});", HTML, re.S).group(1) + ";\n"


def test_charts_keep_dark_colours_in_dark_and_take_light_steps_in_light():
    opts = {"colors": ["#58a6ff", "#3FB950", "#123456"], "grid": {"borderColor": "#293342"},
            "series": [{"name": "#58a6ff"}], "chart": {"type": "line"}}
    out = _node(_JS + f"""
const o = {json.dumps(opts)};
const dark = _lightenOptions(o);
mode = 'light';
console.log(JSON.stringify({{dark, light: _lightenOptions(o)}}));""")
    assert out["dark"] == opts
    assert out["light"]["colors"] == ["#257de0", "#008a17", "#123456"]
    assert out["light"]["grid"]["borderColor"] == "#d5dce6"


def test_light_steps_clear_three_to_one_on_white_except_flagged_ones():
    steps = json.loads(re.sub(r"//[^\n]*", "", re.search(r"const _LIGHT_STEPS = (\{.*?\});", HTML, re.S)
                              .group(1)).replace("'", '"').replace(",\n}", "\n}"))

    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

    # Fills that sit on the light card. Pale ones are allowed only where a
    # number labels them (bar labels, heatmap low end) or as the surface.
    # The reference light steps for orange, aqua, yellow and magenta are
    # under 3:1 by design (the dataviz palette says so); charts using them
    # carry a legend and a tooltip, the relief it requires.
    allowed_pale = {"#84b9f3", "#d28e05", "#f47230", "#9be9a8", "#40c463", "#d5dce6", "#ffffff", "#94a3b8",
                    "#00b894", "#f2a600", "#ee7fac"}
    weak = {v for v in steps.values() if (1.05) / (lum(v) + 0.05) < 3 and v not in allowed_pale}
    assert not weak, weak


def test_markup_colours_come_from_theme_tokens():
    """Inline markup colours follow the theme (qa-ux r4): a literal hex in a
    style attribute stays the dark-mode value in light mode. White text on a
    filled control is the one literal allowed."""
    html = open("app/static/admin.html").read()
    body = html[html.index("<body"):]
    literal = [m.group(0) for m in re.finditer(r"(?<![-\w])(?:color|background|border)\s*:\s*[^;\"'`]*#[0-9a-fA-F]{3,6}", body)
               if not re.fullmatch(r"color\s*:\s*#fff", m.group(0))]
    literal = [x for x in literal if "${" not in x and "var(" not in x]
    assert literal == [], literal
    ch = re.search(r"const CH = \{[^}]*\}", body).group(0)
    assert "#" not in ch, "the Channel badges use theme tokens"
