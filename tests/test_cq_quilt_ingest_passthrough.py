"""CQ's `ingest` state must cross GET /v1/quilt untouched, at both depths.

CQ #512 (live 2026-12-01) serves `ingest: {"state", "reason"}` in two
places on one route: at the TOP level of a `?origin_id=` read, and on each
item of the `meetings` array of a `?group_by=origin` read. SS renders a
line from it in 1.21. GP models nothing on this route, so today both
arrive, and a prod read through `_cq_proxy` on the day it shipped saw
them. That is passthrough by nobody having typed the response yet, which
is one refactor from ending with a 200 and a page that simply lacks a
line. The people routes have had this guard since 2026-09-02; this route
had none.

The shapes below are the ones read off prod, keys only: an item is
{ingest, origin_id, origin_type, patches}; `ingest` is an object with a
null `reason` when done, an object with a string `reason` when skipped,
or null outright. All three ride, because a proxy that rebuilt the object
from truthy values would keep the second and lose the other two.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.dependencies import get_current_user
from app.main import app
from app.models.user import UserRecord
from app.routers import cq_proxy

USER = "user-quilt-ingest-1"

DONE = {"state": "done", "reason": None}
SKIPPED = {"state": "skipped", "reason": "too_short"}

GROUPED = {
    "user_id": USER,
    "facts": [],
    "action_items": [],
    "completed": [],
    "deleted": [],
    "ingest": None,
    "meetings": [
        {"origin_id": "m-done", "origin_type": "meeting", "ingest": DONE,
         "patches": [{"patch_id": "p1", "patch_type": "decision"}]},
        {"origin_id": "m-skipped", "origin_type": "meeting", "ingest": SKIPPED,
         "patches": [{"patch_id": "p2", "patch_type": "role"}]},
        {"origin_id": "m-null", "origin_type": "meeting", "ingest": None,
         "patches": [{"patch_id": "p3", "patch_type": "project"}]},
    ],
    "server_time": "2026-12-01T00:00:00Z",
    "total_available": 3,
    "truncated": False,
}

ONE_MEETING = {
    "user_id": USER,
    "facts": [],
    "action_items": [],
    "completed": [],
    "deleted": [],
    "meetings": [],
    "ingest": SKIPPED,
    "server_time": "2026-12-01T00:00:00Z",
    "total_available": 0,
    "truncated": False,
}


@pytest.fixture
def quilt_client(client):
    app.dependency_overrides[get_current_user] = lambda: UserRecord(
        id=USER, apple_sub="sub_quilt_ingest", tier="pro",
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
    yield client
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def cq_returns(monkeypatch):
    monkeypatch.setattr(cq_proxy, "get_settings",
                        lambda: SimpleNamespace(cq_base_url="http://cq-mock"))
    holder = {}

    def _install(payload):
        resp = MagicMock(); resp.status_code = 200
        resp.json.return_value = payload; resp.text = ""
        inst = AsyncMock()
        inst.__aenter__ = AsyncMock(return_value=inst)
        inst.__aexit__ = AsyncMock(return_value=False)
        inst.request = AsyncMock(return_value=resp)
        holder["inst"] = inst
        monkeypatch.setattr(cq_proxy.httpx, "AsyncClient", lambda *a, **k: inst)
        return inst
    return _install


def test_ingest_on_each_meetings_item_survives_group_by_origin(quilt_client, cq_returns):
    inst = cq_returns(GROUPED)
    r = quilt_client.get(f"/v1/quilt/{USER}?group_by=origin")
    assert r.status_code == 200
    got = {m["origin_id"]: m for m in r.json()["meetings"]}
    assert set(got) == {"m-done", "m-skipped", "m-null"}
    # Presence and value are separate claims: a dropped key and a null
    # value both read as None through .get().
    for oid in got:
        assert "ingest" in got[oid], f"{oid}: the ingest key did not cross"
    assert got["m-done"]["ingest"] == DONE
    assert got["m-skipped"]["ingest"] == SKIPPED
    assert got["m-null"]["ingest"] is None
    assert r.json() == GROUPED
    assert inst.request.await_args.args[1] == f"/v1/quilt/{USER}?group_by=origin"


def test_top_level_ingest_survives_an_origin_id_read(quilt_client, cq_returns):
    inst = cq_returns(ONE_MEETING)
    r = quilt_client.get(f"/v1/quilt/{USER}?origin_id=m-skipped")
    assert r.status_code == 200
    assert "ingest" in r.json(), "the top-level ingest key did not cross"
    assert r.json()["ingest"] == SKIPPED
    assert r.json() == ONE_MEETING
    assert inst.request.await_args.args[1] == f"/v1/quilt/{USER}?origin_id=m-skipped"
