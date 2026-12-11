"""POST /v1/judge/same-task: Jev as SS's fallback judge (Scott, 2026-12-09).

Pinned: dark until the served flag; every plan, behind the same allowance
gate as chat; only the two strings and the language reach Jev; null (do not
flag) for anything Jev was not sure of, could not be asked, or was not
asked; spend reaches usage_log and the account meter.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.routers import same_task_judge as stj
from app.services import typesafe_judge as tj

URL = "/v1/judge/same-task"
SHIPPED = json.load(open("config/remote/same-task-judge.json"))


@pytest.fixture
def on(client, monkeypatch):
    client.app.state.remote_configs["same-task-judge"] = {**SHIPPED, "enabled": True}
    monkeypatch.setattr(stj, "get_settings", lambda: SimpleNamespace(typesafe_api_key="k"))
    tj.breaker.success()
    yield client
    client.app.state.remote_configs["same-task-judge"] = SHIPPED
    tj.breaker.success()


@pytest.fixture
def jev(monkeypatch):
    """Answers by task_a: {task_a: (choice, confidence)} or an exception."""
    sent, answers = [], {}

    async def _ask(api_key, state, questions, timeout=tj.TIMEOUT_SECONDS):
        sent.append(state)
        got = answers[state["task_a"]]
        if isinstance(got, Exception):
            raise got
        return {"answers": {"same": {"choice": got[0], "confidence": got[1]}},
                "usage": {"input_tokens": 300}}
    monkeypatch.setattr(tj, "ask", _ask)
    return SimpleNamespace(sent=sent, answers=answers)


def _pair(key, a, b="the other task", language="en"):
    return {"key": key, "a": a, "b": b, "language": language}


def _used(db, uid):
    conn = sqlite3.connect(db)
    try:
        used = conn.execute("SELECT monthly_used_usd FROM users WHERE id=?", (uid,)).fetchone()[0]
        rows = conn.execute("SELECT provider, call_type, input_tokens, estimated_cost_usd "
                            "FROM usage_log WHERE user_id=?", (uid,)).fetchall()
    finally:
        conn.close()
    return used, rows


def test_shipped_on_in_the_app_languages_and_readable_by_the_phone(client, free_user):
    # Turned on 2026-12-10 on Scott's word in GP chat; five app languages 2026-12-11.
    assert SHIPPED["enabled"] is True and SHIPPED["languages"] == ["en", "es", "fr", "ja", "pt"]
    assert "server_only" not in SHIPPED
    r = client.get("/v1/config/same-task-judge", headers=free_user["headers"])
    assert r.status_code == 200 and r.json()["enabled"] is True


def test_switched_off_the_route_refuses(client, free_user):
    client.app.state.remote_configs["same-task-judge"] = {**SHIPPED, "enabled": False}
    try:
        r = client.post(URL, json={"pairs": [_pair("k", "a")]}, headers=free_user["headers"])
        assert r.status_code == 403 and r.json()["detail"]["code"] == "same_task_judge_off"
    finally:
        client.app.state.remote_configs["same-task-judge"] = SHIPPED


def test_verdicts_map_to_same_and_null_means_do_not_flag(on, free_user, jev):
    jev.answers.update({"t1": ("same", 0.95), "t2": ("different", 0.9),
                        "t3": ("unsure", 0.99), "t4": ("same", 0.5)})
    r = on.post(URL, json={"pairs": [_pair("k1", "t1"), _pair("k2", "t2"),
                                      _pair("k3", "t3"), _pair("k4", "t4")]},
                headers=free_user["headers"])
    assert r.status_code == 200, r.text
    got = {x["key"]: x for x in r.json()["results"]}
    assert [x["key"] for x in r.json()["results"]] == ["k1", "k2", "k3", "k4"]
    assert got["k1"]["same"] is True and got["k2"]["same"] is False
    assert got["k3"]["same"] is None, "unsure is never a flag"
    assert got["k4"]["same"] is None and got["k4"]["reason"] == "not_sure", "under the floor"


def test_only_the_two_strings_and_the_language_reach_jev(on, free_user, jev):
    jev.answers["t1"] = ("same", 0.9)
    on.post(URL, json={"pairs": [_pair("k1", "t1", "other", "en-US")]}, headers=free_user["headers"])
    assert jev.sent == [{"task_a": "t1", "task_b": "other", "language": "en"}]


def test_an_unchecked_language_is_null_without_a_call(on, free_user, jev, tmp_db_path):
    r = on.post(URL, json={"pairs": [_pair("k1", "t1", language="de")]}, headers=free_user["headers"])
    assert r.json()["results"][0] == {"key": "k1", "same": None, "verdict": None,
                                      "confidence": None, "reason": "language"}
    assert jev.sent == [] and _used(tmp_db_path, free_user["user_id"])[1] == []


@pytest.mark.parametrize("code,sent", [("es", "es"), ("fr-FR", "fr"), ("ja", "ja"), ("pt-BR", "pt")])
def test_the_five_app_languages_reach_jev(on, free_user, jev, code, sent):
    jev.answers["t1"] = ("same", 0.9)
    r = on.post(URL, json={"pairs": [_pair("k1", "t1", "other", code)]}, headers=free_user["headers"])
    assert r.json()["results"][0]["same"] is True
    assert jev.sent == [{"task_a": "t1", "task_b": "other", "language": sent}]


def test_jev_failing_is_null_not_an_error(on, free_user, jev):
    jev.answers["t1"] = RuntimeError("down")
    r = on.post(URL, json={"pairs": [_pair("k1", "t1")]}, headers=free_user["headers"])
    assert r.status_code == 200
    assert r.json()["results"][0]["same"] is None
    assert r.json()["results"][0]["reason"] == "error"


def test_spend_reaches_usage_log_and_the_account_meter(on, free_user, jev, tmp_db_path):
    jev.answers.update({"t1": ("same", 0.9), "t2": ("different", 0.9)})
    on.post(URL, json={"pairs": [_pair("k1", "t1"), _pair("k2", "t2")]}, headers=free_user["headers"])
    used, rows = _used(tmp_db_path, free_user["user_id"])
    assert rows == [("typesafe", "same_task_judge", 600, pytest.approx(600 * tj.USD_PER_INPUT_TOKEN))]
    assert used == pytest.approx(600 * tj.USD_PER_INPUT_TOKEN)


def test_an_exhausted_allowance_is_gated_before_jev(on, free_user, jev, tmp_db_path):
    conn = sqlite3.connect(tmp_db_path)
    conn.execute("UPDATE users SET monthly_used_usd = 1000 WHERE id=?", (free_user["user_id"],))
    conn.commit(); conn.close()
    r = on.post(URL, json={"pairs": [_pair("k1", "t1")]}, headers=free_user["headers"])
    assert r.status_code == 200
    assert r.json()["budget_exhausted"] is True
    assert r.json()["results"][0]["same"] is None and jev.sent == []


def test_every_plan_is_served(on, pro_user, jev):
    jev.answers["t1"] = ("same", 0.9)
    r = on.post(URL, json={"pairs": [_pair("k1", "t1")]}, headers=pro_user["headers"])
    assert r.json()["results"][0]["same"] is True


@pytest.mark.parametrize("pairs,code", [
    ([_pair(f"k{i}", "t") for i in range(11)], "too_many_pairs"),
    ([_pair("k", "t"), _pair("k", "u")], "duplicate_keys"),
    ([_pair("k", "x" * 401)], "task_too_long"),
])
def test_oversized_requests_are_refused(on, free_user, jev, pairs, code):
    r = on.post(URL, json={"pairs": pairs}, headers=free_user["headers"])
    assert r.status_code == 422 and r.json()["detail"]["code"] == code
    assert jev.sent == []
