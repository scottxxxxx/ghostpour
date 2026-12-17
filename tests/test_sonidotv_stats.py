"""SonidoTV usage tab (2026-12-16): GP relays SonidoTV's stats to the admin
page and stores nothing.

Request side: the token, path and query reach SonidoTV exactly. Response side:
the body comes back whole, an unknown nested field included, and every way the
read can fail says which way, never a 200 of zeros. Demo data only on demo=1.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.routers import sonidotv_stats

ADMIN = {"X-Admin-Key": "test-admin-key"}
Q = "from=2026-11-16&to=2026-12-15&tz_offset_min=-360"


@pytest.fixture
def upstream(monkeypatch):
    """Swap SonidoTV's server for a handler; records every request."""
    seen: list[httpx.Request] = []
    state = {"handler": lambda req: httpx.Response(200, json={"schema_version": 1})}

    real = httpx.AsyncClient

    def factory(*a, **kw):
        def h(req):
            seen.append(req)
            return state["handler"](req)
        kw["transport"] = httpx.MockTransport(h)
        return real(*a, **kw)

    monkeypatch.setattr(sonidotv_stats.httpx, "AsyncClient", factory)
    return seen, state


def _token(client, value="stv-test-token"):
    client.app.state.settings.sonidotv_stats_token = value


def test_no_token_means_not_connected_and_no_call(client, upstream):
    seen, _ = upstream
    _token(client, "")
    r = client.get(f"/webhooks/admin/sonidotv/stats?{Q}", headers=ADMIN)
    assert r.status_code == 200
    assert r.json() == {"connected": False, "reason": "token_not_set"}
    assert seen == []


def test_request_reaches_sonidotv_exactly_and_body_comes_back_whole(client, upstream):
    seen, state = upstream
    _token(client)
    body = {"schema_version": 1, "totals": {"active_users": 7},
            "features_by_plan": {"free": {"scenes": {"users": 2, "seconds": 60}}},
            "a_field_gp_never_heard_of": [{"nested": [1, 2]}]}
    state["handler"] = lambda req: httpx.Response(200, json=body)
    r = client.get(f"/webhooks/admin/sonidotv/stats?{Q}", headers=ADMIN)
    assert r.json() == {"connected": True, "data": body}
    (req,) = seen
    assert req.url.path == "/internal/stats"
    assert dict(req.url.params) == {"from": "2026-11-16", "to": "2026-12-15", "tz_offset_min": "-360"}
    assert req.headers["authorization"] == "Bearer stv-test-token"
    assert str(req.url).startswith("http://sonidotv_backend:4000/")


@pytest.mark.parametrize("status,reason", [(401, "token_rejected"), (404, "route_not_live"), (500, "upstream_500")])
def test_failures_say_which_failure(client, upstream, status, reason):
    _, state = upstream
    _token(client)
    state["handler"] = lambda req: httpx.Response(status, json={"schema_version": 1, "totals": {"active_users": 0}})
    assert client.get(f"/webhooks/admin/sonidotv/stats?{Q}", headers=ADMIN).json() == {"connected": False, "reason": reason}


def test_newer_contract_is_refused_not_drawn(client, upstream):
    _, state = upstream
    _token(client)
    state["handler"] = lambda req: httpx.Response(200, json={"schema_version": 2})
    j = client.get(f"/webhooks/admin/sonidotv/stats?{Q}", headers=ADMIN).json()
    assert j["connected"] is False and j["reason"] == "schema_mismatch"


def test_timeout_and_unreachable(client, upstream):
    _, state = upstream
    _token(client)

    def boom(req):
        raise httpx.ReadTimeout("slow", request=req)
    state["handler"] = boom
    assert client.get(f"/webhooks/admin/sonidotv/stats?{Q}", headers=ADMIN).json()["reason"] == "timeout"

    def down(req):
        raise httpx.ConnectError("no route", request=req)
    state["handler"] = down
    assert client.get(f"/webhooks/admin/sonidotv/users?{Q}", headers=ADMIN).json()["reason"] == "unreachable"


def test_demo_never_calls_out_and_is_marked(client, upstream):
    seen, _ = upstream
    _token(client)
    j = client.get(f"/webhooks/admin/sonidotv/stats?{Q}&demo=1", headers=ADMIN).json()
    assert j["demo"] is True and j["data"]["schema_version"] == 1
    assert seen == []


def test_real_read_never_carries_the_demo_mark(client, upstream):
    _token(client)
    j = client.get(f"/webhooks/admin/sonidotv/stats?{Q}", headers=ADMIN).json()
    assert "demo" not in j


def test_sessions_path_and_user_guard(client, upstream):
    seen, _ = upstream
    _token(client)
    client.get(f"/webhooks/admin/sonidotv/users/ab12cd34ef/sessions?{Q}", headers=ADMIN)
    assert seen[-1].url.path == "/internal/stats/users/ab12cd34ef/sessions"
    n = len(seen)
    for bad in ["..%2Fstats", "ABC123", "ab12cd34ef%3Fx%3D1", "a"]:
        r = client.get(f"/webhooks/admin/sonidotv/users/{bad}/sessions?{Q}", headers=ADMIN)
        assert r.status_code in (404, 422), bad
    assert len(seen) == n


def test_admin_key_required(client, upstream):
    seen, _ = upstream
    _token(client)
    assert client.get(f"/webhooks/admin/sonidotv/stats?{Q}", headers={"X-Admin-Key": "wrong"}).status_code == 403
    assert seen == []


def test_range_checks(client, upstream):
    _token(client)
    assert client.get("/webhooks/admin/sonidotv/stats?from=2026-12-15&to=2026-12-01", headers=ADMIN).status_code == 422
    assert client.get("/webhooks/admin/sonidotv/stats?from=2024-01-01&to=2026-12-01", headers=ADMIN).status_code == 422


def test_demo_file_says_it_is_made_up_and_is_not_public():
    p = Path(sonidotv_stats.__file__).parent / "sonidotv_demo.json"
    doc = json.loads(p.read_text())
    assert "MADE-UP" in doc["_note"]
    assert not (Path(sonidotv_stats.__file__).parent.parent / "static" / "sonidotv_demo.json").exists()


def test_tab_is_wired():
    src = (Path(sonidotv_stats.__file__).parent.parent / "static" / "admin.html").read_text()
    assert 'data-tab="sonidotv"' in src and 'id="tab-sonidotv"' in src
    assert "sonidotv: () => loadSonidoTV()," in src
    # A missing number must read as missing, never as 0.
    assert "not reported yet" in src


def test_users_asks_for_the_full_list(client, upstream):
    seen, _ = upstream
    _token(client)
    client.get(f"/webhooks/admin/sonidotv/users?{Q}", headers=ADMIN)
    assert seen[-1].url.path == "/internal/stats/users"
    assert seen[-1].url.params["limit"] == "1000"


def test_service_names_match_the_tv_app():
    # The TV app's SERVICE_NAMES (AmazonDev tv/music/MusicController.kt).
    # 303 Sonos Radio was the top source on the first real data and showed
    # as "Service 303" until this map matched the TV's.
    import re
    src = (Path(sonidotv_stats.__file__).parent.parent / "static" / "admin.html").read_text()
    line = re.search(r"const _STV_SID = \{([^}]*)\};", src).group(1)
    got = {int(k): v for k, v in re.findall(r"(\d+): '([^']+)'", line)}
    assert got == {204: "Apple Music", 12: "Spotify", 9: "Spotify", 254: "TuneIn",
                   303: "Sonos Radio", 2: "Deezer", 160: "SoundCloud",
                   201: "Amazon Music", 284: "YouTube Music"}
