"""Server values rendered into the admin page go through ONE escape helper.

QA round 1 (2026-12-08), D1 and D2: a usage row's metadata.scenario, which any
signed-in caller sets, was interpolated raw into the Overview table and ran
script on page load (the admin key sits in localStorage); the Errors tab did
the same with the user's email and the provider's error text. About 230
values reached innerHTML through `${row.field}` with no escaping, and the page
carried five different escape helpers, one of which left quotes alone.

These checks read the page source. The scanner below walks the inline
script, tracks strings, comments, regex literals and nested template
literals, and yields every ${...} inside a template literal together with
that literal's static text, so markup templates can be told apart from URL
and plain-text ones.
"""
import re

HTML = "app/static/admin.html"


def _src():
    return open(HTML).read()


def scan(src):
    start = src.index('<script>', src.index('</style>'))
    i = start; n = len(src); out = []
    stack = []  # for templates: list of dicts {static:[], interps:[]}
    mode = ['code']
    def line(pos): return src.count('\n', 0, pos) + 1
    while i < n:
        m = mode[-1]
        c = src[i]
        if m == 'code' or m == 'interp':
            if src.startswith('</script>', i) and m == 'code' and not stack: break
            if c == '/' and src[i+1] == '/':
                i = src.index('\n', i); continue
            if c == '/' and src[i+1] == '*':
                i = src.index('*/', i) + 2; continue
            if c in '"\'':
                j = i + 1
                while src[j] != c:
                    if src[j] == '\\': j += 1
                    j += 1
                i = j + 1; continue
            if c == '/' :
                # regex literal heuristic: previous non-space char
                k = i - 1
                while src[k] in ' \t': k -= 1
                if src[k] in '(,=:[!&|?{};\n' :
                    j = i + 1; inclass = False
                    while True:
                        if src[j] == '\\': j += 2; continue
                        if src[j] == '[': inclass = True
                        elif src[j] == ']': inclass = False
                        elif src[j] == '/' and not inclass: break
                        elif src[j] == '\n': break
                        j += 1
                    i = j + 1; continue
            if c == '`':
                # A template opened inside another one's ${...} renders into
                # it, so it inherits that template's markup context.
                # Unless the interpolation hands it to esc() or jsArg(),
                # which escape the whole result.
                parent = None
                if m == 'interp' and stack:
                    prefix = src[stack[-1]['istart']:i]
                    if not re.search(r"\b(esc|jsArg)\(", prefix):
                        parent = stack[-1]['id']
                stack.append({'start': i, 'static': [], 'interps': [], 'id': i, 'parent': parent})
                mode.append('tpl'); i += 1; continue
            if m == 'interp':
                if c == '{': stack[-1]['depth'] += 1
                elif c == '}':
                    if stack[-1]['depth'] == 0:
                        t = stack[-1]
                        t['interps'].append((t['istart'], src[t['istart']:i]))
                        mode.pop(); i += 1; continue
                    stack[-1]['depth'] -= 1
            i += 1; continue
        if m == 'tpl':
            t = stack[-1]
            if c == '\\': t['static'].append(src[i:i+2]); i += 2; continue
            if c == '`':
                stack.pop(); mode.pop()
                out.append({'line': line(t['start']), 'static': ''.join(t['static']),
                            'id': t['id'], 'parent': t['parent'],
                            'interps': [(line(p), e) for p, e in t['interps']], 'pos': [p for p, e in t['interps']]})
                i += 1; continue
            if src.startswith('${', i):
                t['istart'] = i + 2; t['depth'] = 0; mode.append('interp'); i += 2; continue
            t['static'].append(c); i += 1; continue
    return out



_MEMBER = re.compile(
    r"^\s*[A-Za-z_$][\w$]*(\??\.[\w$]+|\[[^\]]+\])+\s*"
    r"((\|\||\?\?)\s*('[^']*'|\"[^\"]*\"|\d+|[A-Za-z_$][\w$.]*))?\s*$")

# Member reads that ARE markup the page built itself: inline SVG icons from
# a constant table, and the delta chip and device glyph helpers' output.
_MARKUP_FIELDS = re.compile(r"^\s*(_ANA_ICONS|_PERF_ICONS|c\.delta|k\.delta|r\.glyph)\b")


def _markup_templates():
    """Templates whose text is markup, plus every template nested inside
    one's ${...}: `${ok ? `${r.currency} ${r.price}` : 'free'}` renders the
    inner template into the outer markup though its own text has no tag
    (QA round 3, the purchases table's price cell)."""
    src = _src()
    tpls = scan(src)
    by_id = {t["id"]: t for t in tpls}
    tagged = {t["id"] for t in tpls if re.search(r"<[a-zA-Z/]", t["static"])}
    # A template whose nested template carries the tag is markup too: in
    # `${u.app_version}${b ? ` <span>...</span>` : ''}` the outer text has no
    # tag of its own (QA round 3: an unauthenticated ping's app_version ran
    # on the Users tab through exactly this shape).
    for t in tpls:
        if t["id"] in tagged:
            p = by_id.get(t["parent"])
            while p is not None:
                tagged.add(p["id"])
                p = by_id.get(p["parent"])
    def markup(t):
        while t is not None:
            if t["id"] in tagged:
                return True
            t = by_id.get(t["parent"])
        return False
    helpers = _markup_helpers(src, by_id)
    return [t for t in tpls if markup(t) or _helper_arg(src, t["id"], helpers)]


_HELPER = re.compile(r"(?:const|let) (\w+) = \(?([\w\s,=']*)\)? =>\s*`")


def _markup_helpers(src, by_id):
    """Local arrow helpers (`const card = (label, value) => `<div>${value}</div>``)
    that put a parameter into markup unescaped. What their callers pass is
    markup, so their arguments are checked like markup interpolations."""
    out = {}
    for m in _HELPER.finditer(src):
        params = [p.split("=")[0].strip() for p in m.group(2).split(",") if p.strip()]
        t = by_id.get(m.end() - 1)
        if t is None:
            continue
        family = [t] + [x for x in by_id.values() if x["parent"] == t["id"]]
        if not any(re.search(r"<[a-zA-Z/]", x["static"]) for x in family):
            continue
        raw = {b.strip() for x in family for _, e in x["interps"] for b in _branches(e)}
        idx = {i for i, p in enumerate(params) if p in raw}
        if idx:
            out.setdefault(m.group(1), set()).update(idx)
    return out


def _helper_arg(src, pos, helpers):
    """True when the template at `pos` is an argument of a call to one of
    `helpers`: walk back to the innermost unclosed `(` and read its name."""
    depth = 0
    for i in range(pos - 1, max(pos - 600, 0), -1):
        c = src[i]
        if c == ")":
            depth += 1
        elif c == "(":
            if depth == 0:
                name = re.search(r"(\w+)\s*$", src[max(i - 40, 0):i])
                return bool(name and name.group(1) in helpers)
            depth -= 1
        elif c in ";{}" and depth == 0:
            return False
    return False


def test_local_markup_helpers_get_escaped_arguments():
    """A bare member read passed straight to a local markup helper
    (`card('Plan', r.tier)`) reaches markup like `${r.tier}` would."""
    src = _src()
    by_id = {t["id"]: t for t in scan(src)}
    helpers = _markup_helpers(src, by_id)
    assert {"card", "stat", "kv"} <= set(helpers), helpers
    bad = []
    for name in helpers:
        for m in re.finditer(r"\b" + name + r"\(", src):
            depth, j, args, cur = 0, m.end(), [], ""
            while j < len(src):
                c = src[j]
                if c in "([{`'\"":
                    if c in "`'\"":
                        k = src.index(c, j + 1) if c != "`" else j + 1
                        if c == "`":
                            d = 0
                            while not (src[k] == "`" and d == 0):
                                d += src[k] == "{"; d -= src[k] == "}"; k += 1
                        cur += src[j:k + 1]; j = k + 1; continue
                    depth += 1
                elif c in ")]}":
                    if depth == 0:
                        break
                    depth -= 1
                if c == "," and depth == 0:
                    args.append(cur); cur = ""
                else:
                    cur += c
                j += 1
            args.append(cur)
            for i, a in enumerate(args):
                if i in helpers[name] and any(_MEMBER.match(b) and not _MARKUP_FIELDS.match(b) for b in _branches(a.strip())):
                    bad.append(f"line {src.count(chr(10), 0, m.start()) + 1}: {name}({a.strip()})")
    assert not bad, "member reads passed raw to a local markup helper:\n" + "\n".join(bad[:40])


def _branches(expr):
    """The value positions of an interpolation: the expression itself, and
    when it is a top-level ternary, each branch (recursively), so
    `${x ? r.field : ''}` is checked like `${r.field}`."""
    depth = 0; q = None; qmark = colon = -1; nest = 0; i = 0
    while i < len(expr):
        c = expr[i]
        if q:
            if c == "\\": i += 2; continue
            if c == q: q = None
        elif c in "'\"`": q = c
        elif c in "([{": depth += 1
        elif c in ")]}": depth -= 1
        elif depth == 0 and c == "?" and expr[i + 1:i + 2] not in (".", "?") and expr[i - 1:i] != "?":
            if qmark < 0: qmark = i
            else: nest += 1
        elif depth == 0 and c == ":" and qmark >= 0:
            if nest: nest -= 1
            elif colon < 0: colon = i
        i += 1
    if qmark < 0 or colon < 0:
        return [expr]
    out = []
    for part in (expr[qmark + 1:colon], expr[colon + 1:]):
        out += _branches(part.strip().strip("()").strip()) if part.strip().startswith("(") else _branches(part)
    return out


def test_the_scanner_sees_the_page():
    tpls = _markup_templates()
    n = sum(len(t["interps"]) for t in tpls)
    # A scanner that silently stopped early would pass everything below.
    assert len(tpls) > 300 and n > 900, (len(tpls), n)


def test_no_row_field_reaches_markup_unescaped():
    bad = []
    for t in _markup_templates():
        for ln, e in t["interps"]:
            for b in _branches(e):
                if _MEMBER.match(b) and not _MARKUP_FIELDS.match(b):
                    bad.append(f"line {ln}: ${{{e.strip()}}}")
                    break
    assert not bad, (
        "server values interpolated into markup without esc() "
        "(QA D1: ${s.scenario} ran script on Overview):\n" + "\n".join(bad[:40]))


def test_option_lists_escape_their_values():
    # The Telemetry filters were built as <option value="${v}">${v}</option>
    # from values the unauthenticated ping endpoint stores.
    src = _src()
    bad = re.findall(r"<option value=\"\$\{(?!esc\()[^}]*\}\"", src)
    assert not bad, bad


def test_inline_handlers_take_arguments_through_jsArg():
    # In onclick="f('${esc(x)}')" the browser decodes &#39; back into a quote
    # before the handler runs, so esc() does not keep x inside the string.
    src = _src()
    bad = []
    for m in re.finditer(r"\son[a-z]+=\"([^\"]*)\"", src):
        if re.search(r"'\$\{", m.group(1)):
            bad.append(m.group(0)[:120])
    assert not bad, bad


def test_one_escape_helper():
    src = _src()
    script = src[src.index("<script>", src.index("</style>")):]
    defs = re.findall(r"replace\(\s*/\[&<>", script)
    assert len(defs) == 1, f"{len(defs)} escape implementations; use esc()"
    assert re.search(r"^function esc\(", src, re.M)
    assert re.search(r"^function jsArg\(", src, re.M)


def test_chart_legends_and_tooltip_titles_are_escaped():
    # ApexCharts writes legend text and tooltip titles with innerHTML; a
    # device_model or app_version from the unauthenticated ping ran script
    # from the Telemetry legend before this (2026-12-08, headless Chrome).
    import shutil
    import pytest
    if shutil.which("node") is None:
        pytest.skip("node is needed to evaluate the page's JS")
    from tests.test_admin_load_path import _extract, _node
    js = _extract("esc") + "\n" + _extract("_escChartText") + """
    const P = '<img src=x onerror=1>';
    const a = _escChartText({labels: [P, 3], series: [{name: P, data: [1]}],
                             xaxis: {categories: [P]}});
    const d = _escChartText({series: [{name: 'ok', data: []}], xaxis: {type: 'datetime'}});
    console.log(JSON.stringify({
      label: a.labels[0], num: a.labels[1], series: a.series[0].name,
      axis: a.xaxis.categories[0], tip: a.tooltip.x.formatter(P),
      datetimeTip: !!(d.tooltip && d.tooltip.x),
    }));"""
    out = _node(js)
    assert out["label"].startswith("&lt;img") and out["series"].startswith("&lt;img")
    assert out["num"] == 3
    # Axis categories are SVG text: left alone so they do not print &lt;.
    assert out["axis"] == "<img src=x onerror=1>"
    assert out["tip"].startswith("&lt;img")
    assert out["datetimeTip"] is False, "a datetime axis keeps Apex's own date title"
