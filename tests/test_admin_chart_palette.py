"""No chart puts blue beside violet (2026-12-08): the pair failed the dataviz
validator's colour-blind and normal-vision checks in both themes. Each
chart's colour list is checked as the validator does, on adjacent pairs, in
both the dark list and its light steps."""
from __future__ import annotations

import re
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "app" / "static" / "admin.html").read_text()
BLUES = {"#58a6ff", "#4c9aff", "#3987e5", "#6c8cff", "#338ced", "#257de0", "#79c0ff"}
VIOLETS = {"#bc8cff", "#b48cff", "#a78bfa", "#9085e9", "#9887ef", "#6a4ce2"}


def _lists():
    for m in re.finditer(r"colors: \[([^\]]*)\]", HTML):
        vals = [v.lower() for v in re.findall(r"'(#[0-9a-fA-F]{6})'", m.group(1))]
        if len(vals) >= 2:
            yield HTML[:m.start()].count("\n") + 1, vals


def test_no_chart_puts_blue_beside_violet():
    steps = dict(re.findall(r"'(#[0-9a-f]{6})': '(#[0-9a-f]{6})'",
                            HTML.split("const _LIGHT_STEPS = {", 1)[1].split("};", 1)[0]))
    bad = []
    for line, vals in _lists():
        for theme in (vals, [steps.get(v, v) for v in vals]):
            for a, b in zip(theme, theme[1:]):
                if {a, b} & BLUES and {a, b} & VIOLETS:
                    bad.append((line, a, b))
    assert not bad, bad


def test_reference_steps_have_light_twins():
    steps = HTML.split("const _LIGHT_STEPS = {", 1)[1].split("};", 1)[0]
    for dark, light in (("#338ced", "#257de0"), ("#e76624", "#f47230"), ("#00a888", "#00b894"),
                        ("#d28e05", "#f2a600"), ("#e24d8b", "#ee7fac")):
        assert f"'{dark}': '{light}'" in steps
