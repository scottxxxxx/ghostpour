"""Two admin speedups that must not move a single number (2026-12-08).

1. latency-trends: `_latency_stats` became one pass over the rows, and the
   breakdown's small-multiple cells use `_trend_stats` (n, p50, p95 only).
   The ORACLE below is the previous `_latency_stats`, copied verbatim, and
   every comparison is exact equality, floats included.
2. admin/users returns a JSONResponse instead of a dict, skipping FastAPI's
   jsonable_encoder. That is only safe while every value in the payload is
   already JSON-native, which the last test checks on a seeded payload.
"""

import json
import math
import random
from datetime import datetime, timedelta, timezone

from app.routers import webhooks

ADMIN = {"X-Admin-Key": "test-admin-key"}


def _nearest_rank(sorted_values, p):
    n = len(sorted_values)
    if n == 0:
        return None
    rank = math.ceil(p / 100 * n)
    return sorted_values[max(0, min(rank, n) - 1)]


def _oracle_latency_stats(rows: list) -> dict:
    """The implementation before 2026-12-08, verbatim apart from names."""
    total = len(rows)
    ok = [r for r in rows if r["status"] == "success"]
    lat = sorted(r["response_time_ms"] for r in ok if r["response_time_ms"] is not None)
    n = len(lat)
    out_tokens = sum(r["output_tokens"] or 0 for r in ok)
    cached = sum(r["cached_tokens"] or 0 for r in ok)
    in_tokens = sum((r["input_tokens"] or 0)
                    + ((r["cached_tokens"] or 0) if r.get("provider") == "anthropic" else 0)
                    for r in ok)
    cost = sum(r["estimated_cost_usd"] or 0.0 for r in ok)
    total_ms = sum(lat)
    streaming = [r for r in ok
                 if r.get("ttft_ms") is not None and r["response_time_ms"] is not None]
    ttft = sorted(r["ttft_ms"] for r in streaming)
    stream_total = sorted(r["response_time_ms"] for r in streaming)
    gen = sorted(r["response_time_ms"] - r["ttft_ms"] for r in streaming)
    gen_ms = sum(gen)
    gen_tokens = sum(r["output_tokens"] or 0 for r in streaming)
    ttft_n = len(ttft)
    coverage = round(ttft_n / len(ok), 4) if ok else None
    return {
        # `abandoned` and the abandon-aware error count arrived with the
        # shared error definition (2026-12-08); these rows never carry
        # client_disconnect, so the oracle's values are the old ones.
        "n": n, "total": total, "errors": total - len(ok), "abandoned": 0, "retried": 0,
        "p50": _nearest_rank(lat, 50), "p95": _nearest_rank(lat, 95),
        "p99": _nearest_rank(lat, 99),
        "mean": round(total_ms / n) if n else None,
        "max": lat[-1] if n else None,
        "error_rate": round((total - len(ok)) / total, 4) if total else None,
        "tokens_per_second": round(out_tokens / total_ms * 1000, 2) if total_ms else None,
        "cache_hit_ratio": round(cached / in_tokens, 4) if in_tokens else None,
        "cost_per_call": round(cost / n, 6) if n else None,
        "ttft_n": ttft_n, "ttft_p50": _nearest_rank(ttft, 50),
        "ttft_p95": _nearest_rank(ttft, 95), "ttft_coverage": coverage,
        "streaming_share": coverage,
        "streaming_p50": _nearest_rank(stream_total, 50),
        "generation_p50_ms": _nearest_rank(gen, 50),
        "generation_tokens_per_second": round(gen_tokens / gen_ms * 1000, 2) if gen_ms else None,
    }


def _random_rows(rng: random.Random, n: int) -> list[dict]:
    rows = []
    for _ in range(n):
        rt = rng.choice([None, rng.randint(50, 20000)])
        rows.append({
            "status": rng.choice(["success"] * 6 + ["error", "rate_limited", "timeout"]),
            "response_time_ms": rt,
            "input_tokens": rng.choice([None, 0, rng.randint(1, 90000)]),
            "output_tokens": rng.choice([None, 0, rng.randint(1, 8000)]),
            "cached_tokens": rng.choice([None, 0, rng.randint(1, 60000)]),
            "estimated_cost_usd": rng.choice([None, 0.0, rng.random() / 7, rng.random() * 3]),
            "ttft_ms": (rng.choice([None, rng.randint(0, rt)]) if rt is not None
                        else rng.choice([None, 123])),
            "provider": rng.choice(["anthropic", "openai", "openrouter", None]),
        })
    return rows


def test_one_pass_stats_equal_the_old_stats_exactly():
    rng = random.Random(1208)
    sizes = [0, 1, 2, 3, 7, 20, 101, 997] + [rng.randint(0, 400) for _ in range(150)]
    for size in sizes:
        rows = _random_rows(rng, size)
        assert webhooks._latency_stats(rows) == _oracle_latency_stats(rows), size


def test_trend_cells_equal_the_old_stats_on_the_keys_they_show():
    rng = random.Random(77)
    for size in [0, 1, 2, 5, 40, 300]:
        rows = _random_rows(rng, size)
        old = _oracle_latency_stats(rows)
        assert webhooks._trend_stats(rows) == {k: old[k] for k in ("n", "p50", "p95")}


def _seed_usage(db_path: str, n: int = 400) -> None:
    import sqlite3
    import uuid

    from tests.conftest import _insert_user
    _insert_user(db_path, user_id="perf-u1", tier="pro")
    _insert_user(db_path, user_id="perf-u2", tier="free")
    rng = random.Random(5)
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(db_path)
    for _ in range(n):
        rt = rng.randint(100, 9000)
        conn.execute(
            """INSERT INTO usage_log (id, user_id, provider, model, input_tokens,
                   output_tokens, estimated_cost_usd, request_timestamp,
                   response_time_ms, status, call_type, cached_tokens, app_id, ttft_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(uuid.uuid4()), rng.choice(["perf-u1", "perf-u2"]),
             rng.choice(["anthropic", "openai"]), rng.choice(["m-a", "m-b", "m-c"]),
             rng.randint(0, 5000), rng.randint(0, 900), rng.random() / 9,
             (now - timedelta(minutes=rng.randint(0, 60 * 24 * 27))).isoformat(),
             rt, rng.choice(["success"] * 5 + ["error"]),
             rng.choice(["query", "summary", None]), rng.randint(0, 3000),
             rng.choice(["shouldersurf", "techrehearsal"]),
             rng.choice([None, rng.randint(0, rt)])))
    conn.commit()
    conn.close()


def test_latency_trends_payload_is_unchanged(client, tmp_db_path, monkeypatch):
    """The whole endpoint against itself with the oracle swapped in for both
    helpers: same rows, same buckets, every field equal."""
    _seed_usage(tmp_db_path)
    for params in ({"days": 14, "bucket": "day"}, {"days": 2, "bucket": "hour"},
                   {"days": 14, "bucket": "day", "model": "m-a"}):
        new = client.get("/webhooks/admin/latency-trends", params=params, headers=ADMIN)
        assert new.status_code == 200
        with monkeypatch.context() as m:
            m.setattr(webhooks, "_latency_stats", _oracle_latency_stats)
            m.setattr(webhooks, "_trend_stats", lambda rows: {
                k: _oracle_latency_stats(rows)[k] for k in ("n", "p50", "p95")})
            old = client.get("/webhooks/admin/latency-trends", params=params, headers=ADMIN)
        a, b = new.json(), old.json()
        a.pop("generated_at"); b.pop("generated_at")
        a["window"].pop("to"); b["window"].pop("to")
        assert a == b, params


def _is_json_native(value) -> bool:
    if value is None or isinstance(value, (str, bool, int, float)):
        return not (isinstance(value, float) and (math.isnan(value) or math.isinf(value)))
    if isinstance(value, list):
        return all(_is_json_native(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json_native(v) for k, v in value.items())
    return False


def test_users_payload_is_json_native_so_skipping_the_encoder_is_safe(
        client, tmp_db_path, monkeypatch):
    """Catches the payload before serialisation and checks every value is a
    type json.dumps writes exactly as jsonable_encoder would."""
    from tests.test_admin_users_query import _seed
    _seed(tmp_db_path)
    _seed_usage(tmp_db_path, n=60)
    seen: list = []
    real = webhooks.JSONResponse

    def capture(content, *a, **k):
        seen.append(content)
        return real(content, *a, **k)

    monkeypatch.setattr(webhooks, "JSONResponse", capture)
    r = client.get("/webhooks/admin/users", params={"days": 7}, headers=ADMIN)
    assert r.status_code == 200
    assert seen, "list_users must return through JSONResponse"
    payload = seen[-1]
    assert payload["count"] >= 3
    assert _is_json_native(payload)
    from fastapi.encoders import jsonable_encoder
    assert json.dumps(jsonable_encoder(payload)) == json.dumps(payload)
