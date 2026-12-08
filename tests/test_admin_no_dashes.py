"""No em or en dash anywhere the reader sees in admin.html (2026-12-08):
empty values read "n/a" (or stay blank), prose uses a comma, colon or
semicolon, and ranges say "to". Code comments are not shown and are left
alone."""
from __future__ import annotations

from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "app" / "static" / "admin.html").read_text()


def _visible_lines():
    in_html_comment = in_block = False
    for n, line in enumerate(HTML.split("\n"), 1):
        st = line.strip()
        if in_html_comment:
            in_html_comment = "-->" not in line
            continue
        if in_block:
            in_block = "*/" not in line
            continue
        if st.startswith("<!--"):
            in_html_comment = "-->" not in line
            continue
        if st.startswith("/*"):
            in_block = "*/" not in line
            continue
        if st.startswith(("//", "*")):
            continue
        yield n, line.split(" // ", 1)[0].split("/* ", 1)[0]


def test_no_dash_in_anything_shown():
    bad = [(n, line.strip()[:120]) for n, line in _visible_lines()
           if "—" in line or "–" in line or "\\u2014" in line or "\\u2013" in line]
    assert not bad, bad


def test_no_bare_hyphen_placeholder():
    """An empty value reads "n/a", never a lone hyphen (qa-ux r5): fmt,
    fmtCost, fmtMs, _latPct, _latTps and the local formatters. A sign
    ('-' before a number) is the one hyphen string allowed."""
    import re
    pat = re.compile(r"(\?\?|\|\||\?|:)\s*['\"]-['\"]|>-<")
    bad = [(n, line.strip()[:120]) for n, line in _visible_lines()
           if pat.search(line) and "const sign =" not in line]
    assert not bad, bad
