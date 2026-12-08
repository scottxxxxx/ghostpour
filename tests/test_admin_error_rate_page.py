"""The page reads dev-orch's shared error rule (#1313) and never recomputes it.

Overview shows the server's `usage.error_rate` (a fraction, or null when
nothing reached an outcome) and the `abandoned` count beside it; the
Performance bucket tip shows each block's `abandoned`.
"""
from __future__ import annotations

from tests.test_admin_load_path import _extract, _node

_HELPERS = ("esc", "fmt", "fmtCost", "fmtMs", "card", "_latPct", "_latTps")


def _cards(u):
    import json
    js = "".join(_extract(n) + "\n" for n in _HELPERS + ("_periodCards",)) + \
        f"console.log(JSON.stringify(_periodCards({json.dumps(u)})));"
    return _node(js)


def test_overview_shows_the_servers_rate_not_errors_over_requests():
    # 3 errors, 2 abandoned, 9 rows: the server says 0.4286. errors/total
    # would be 33.3%, which is the number the page must NOT show.
    h = _cards({"total_requests": 9, "successful": 4, "errors": 3, "abandoned": 2, "error_rate": 0.4286})
    assert "42.9%" in h and "33.3%" not in h
    assert "2 abandoned" in h and "4 OK / 3 errors / 2 abandoned" in h


def test_retried_is_a_neutral_count_of_its_own():
    h = _cards({"total_requests": 12, "successful": 4, "errors": 3, "abandoned": 2, "retried": 3,
                "error_rate": 0.4286})
    card = h.split(">Retried<")[1].split("</div></div>")[0]
    assert '<div class="value ">3<' in card, "neutral class, not red or orange"
    assert "recovered" not in h.lower(), "a retry row does not say the retry worked"
    assert "failures of a retry count as errors" in card
    assert "42.9%" in h, "the server's rate, retried rows already out of it"


def test_a_null_rate_reads_n_a_never_zero():
    h = _cards({"total_requests": 2, "successful": 0, "errors": 0, "abandoned": 2, "error_rate": None})
    assert ">n/a<" in h and "0.0%" not in h


def test_performance_bucket_tip_names_abandons():
    import json
    b = {"bucket": "2026-12-08 04:00", "p50": 1, "p95": 2, "p99": 3, "n": 9, "errors": 3,
         "abandoned": 2, "retried": 1, "error_rate": 0.4286, "tokens_per_second": 1.0, "cache_hit_ratio": 0.5,
         "cost_per_call": 0.01}
    js = "".join(_extract(n) + "\n" for n in _HELPERS + ("_perfBucketTip",)) + \
        f"console.log(JSON.stringify(_perfBucketTip({json.dumps(b)})));"
    h = _node(js)
    assert "3 errors (42.9%), 2 abandoned, 1 retried" in h
