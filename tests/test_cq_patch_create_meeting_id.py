"""`meeting_id` on POST /quilt/{u}/patches crosses GP in both directions.

CQ #517 (2026-12-08) lets a manual task name the meeting it was made in:
an optional request field `meeting_id` (the client's uppercase meeting
UUID) and a top-level response field `meeting_id` (string or null). CQ
proved it on its own socket only and asked GP to model it, because a field
eaten on this hop lands the task on no meeting and nothing errors.

Request side and response side are separate claims (CLAUDE.md rule 3), so
each has its own test here.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.dependencies import get_current_user
from app.main import app
from app.models.user import UserRecord
from app.routers import cq_proxy

USER = "user-patch-meeting-1"
URL = f"/v1/quilt/{USER}/patches"
# Uppercase, as SS's uuidString mints it. CQ matches origin ids exactly.
MEETING = "7C9E6679-7425-40DE-944B-E07FC1F90AE7"


@pytest.fixture
def patch_client(client):
    app.dependency_overrides[get_current_user] = lambda: UserRecord(
        id=USER, apple_sub="sub_patch_meeting", tier="free",
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
    yield client
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def cq_returns(monkeypatch):
    monkeypatch.setattr(cq_proxy, "get_settings",
                        lambda: SimpleNamespace(cq_base_url="http://cq-mock"))

    def _install(payload, status=200):
        resp = MagicMock(); resp.status_code = status
        resp.json.return_value = payload; resp.text = ""
        inst = AsyncMock()
        inst.__aenter__ = AsyncMock(return_value=inst)
        inst.__aexit__ = AsyncMock(return_value=False)
        inst.request = AsyncMock(return_value=resp)
        monkeypatch.setattr(cq_proxy.httpx, "AsyncClient", lambda *a, **k: inst)
        return inst
    return _install


def test_meeting_id_is_modelled_by_name():
    assert "meeting_id" in cq_proxy.PatchCreateRequest.model_fields


def test_request_meeting_id_reaches_cq_byte_identical(patch_client, cq_returns):
    inst = cq_returns({"status": "created", "patch_id": "p1", "meeting_id": MEETING})
    r = patch_client.post(URL, json={"type": "commitment", "text": "Send the deck",
                                     "meeting_id": MEETING})
    assert r.status_code == 200
    sent = inst.request.call_args.kwargs["json"]
    assert sent["meeting_id"] == MEETING, (
        "GP changed or dropped meeting_id on the way to CQ; CQ matches it "
        f"exactly, so the task would land on no meeting. Sent: {sent}")


def test_a_task_with_no_meeting_sends_no_meeting_id(patch_client, cq_returns):
    inst = cq_returns({"status": "created", "patch_id": "p1", "meeting_id": None})
    patch_client.post(URL, json={"type": "commitment", "text": "Send the deck"})
    assert "meeting_id" not in inst.request.call_args.kwargs["json"]


@pytest.mark.parametrize("echo", [MEETING, None])
def test_response_meeting_id_reaches_the_client(patch_client, cq_returns, echo):
    """null is carried on purpose: a hop that dropped null keys would turn
    "CQ stored no meeting" into "echo absent" on the device."""
    cq_returns({"status": "created", "patch_id": "p1", "meeting_id": echo})
    got = patch_client.post(URL, json={"type": "commitment", "text": "t",
                                       "meeting_id": MEETING}).json()
    assert "meeting_id" in got, "GP DROPPED meeting_id from the create response"
    assert got["meeting_id"] == echo
