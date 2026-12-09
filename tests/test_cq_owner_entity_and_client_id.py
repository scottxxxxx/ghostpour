"""CQ #519 and #520 cross GP in both directions (2026-12-09).

#519: `owner_entity_id` on POST and PATCH /quilt/{u}/patches, an explicit
link from a commitment or blocker to one person, for SS's owner picker.
"" on PATCH clears the link, and the PATCH response gains a top-level
`owner_entity_id`. A bad id is CQ's 422 OWNER_ENTITY_NOT_FOUND.

#520: an optional `client_id` on POST /people/{u}, reassign-speaker (top
level) and speaker-map (per label), so SS's offline outbox can resend.

Request side and response side are separate claims (CLAUDE.md rule 3), so
each has its own test. All of these forwarded before this change through
extra="allow" or an untyped body; the tests pin that it stays so.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.dependencies import get_current_user
from app.main import app
from app.models.user import UserRecord
from app.routers import cq_proxy

USER = "user-owner-entity-1"
OWNER = "3F2504E0-4F89-11D3-9A0C-0305E82C3301"  # as SS sends it; CQ lowercases
CLIENT = "B1A2C3D4-0000-4000-8000-000000000001"


@pytest.fixture
def cq_client(client):
    app.dependency_overrides[get_current_user] = lambda: UserRecord(
        id=USER, apple_sub="sub_owner_entity", tier="pro",
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
    yield client
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def cq_returns(monkeypatch):
    monkeypatch.setattr(cq_proxy, "get_settings",
                        lambda: SimpleNamespace(cq_base_url="http://cq-mock"))

    async def _people_ok(*a, **k):
        return None
    monkeypatch.setattr(cq_proxy, "_require_people", _people_ok)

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


def _sent(inst):
    return inst.request.call_args.kwargs["json"]


# --- #519 owner_entity_id ------------------------------------------------------


def test_owner_entity_id_is_modelled_by_name_on_both_patch_models():
    assert "owner_entity_id" in cq_proxy.PatchCreateRequest.model_fields
    assert "owner_entity_id" in cq_proxy.PatchUpdateRequest.model_fields


def test_create_forwards_owner_entity_id_byte_identical(cq_client, cq_returns):
    inst = cq_returns({"status": "created", "patch_id": "p1"})
    r = cq_client.post(f"/v1/quilt/{USER}/patches",
                       json={"type": "commitment", "text": "Send the deck", "owner_entity_id": OWNER})
    assert r.status_code == 200
    assert _sent(inst)["owner_entity_id"] == OWNER


@pytest.mark.parametrize("value", [OWNER, ""])
def test_update_forwards_owner_entity_id_including_the_empty_clear(cq_client, cq_returns, value):
    inst = cq_returns({"status": "updated", "owner_entity_id": None})
    r = cq_client.patch(f"/v1/quilt/{USER}/patches/p1", json={"owner_entity_id": value})
    assert r.status_code == 200
    sent = _sent(inst)
    assert "owner_entity_id" in sent, (
        f"GP ate owner_entity_id={value!r}; '' is CQ's clear signal. Sent: {sent}")
    assert sent["owner_entity_id"] == value


def test_update_without_the_field_sends_no_owner_entity_id(cq_client, cq_returns):
    inst = cq_returns({"status": "updated"})
    cq_client.patch(f"/v1/quilt/{USER}/patches/p1", json={"fact": "new text"})
    assert "owner_entity_id" not in _sent(inst)


@pytest.mark.parametrize("echo", ["3f2504e0-4f89-11d3-9a0c-0305e82c3301", None])
def test_update_echo_of_owner_entity_id_reaches_the_client(cq_client, cq_returns, echo):
    cq_returns({"status": "updated", "owner_entity_id": echo})
    got = cq_client.patch(f"/v1/quilt/{USER}/patches/p1", json={"owner_entity_id": OWNER}).json()
    assert "owner_entity_id" in got, "GP DROPPED owner_entity_id from the PATCH response"
    assert got["owner_entity_id"] == echo


def test_a_bad_owner_id_comes_back_as_cqs_422_untouched(cq_client, cq_returns):
    detail = {"detail": {"code": "OWNER_ENTITY_NOT_FOUND", "field": "owner_entity_id",
                         "owner_entity_id": OWNER, "reason": "not_a_person"}}
    cq_returns(detail, status=422)
    r = cq_client.patch(f"/v1/quilt/{USER}/patches/p1", json={"owner_entity_id": OWNER})
    assert r.status_code == 422
    assert r.json() == detail


# --- #520 client_id ------------------------------------------------------------


def test_client_id_is_modelled_by_name_on_reassign_speaker():
    assert "client_id" in cq_proxy.ReassignSpeakerRequest.model_fields


def test_reassign_speaker_forwards_top_level_client_id(cq_client, cq_returns):
    inst = cq_returns({"patches_updated": 0})
    r = cq_client.post(f"/v1/quilt/{USER}/reassign-speaker",
                       json={"from_labels": [{"label": "Speaker 2", "meeting_id": "M1"}],
                             "to_name": "Dana", "client_id": CLIENT})
    assert r.status_code == 200, r.text
    assert _sent(inst)["client_id"] == CLIENT


def test_speaker_map_forwards_per_label_client_id(cq_client, cq_returns):
    inst = cq_returns({"status": "ok"})
    body = {"meeting_id": "M1", "labels_are_complete": True,
            "labels": [{"label": "Speaker 1", "to_name": "Dana", "client_id": CLIENT}]}
    r = cq_client.post(f"/v1/quilt/{USER}/speaker-map", json=body)
    assert r.status_code == 200, r.text
    assert _sent(inst)["labels"][0]["client_id"] == CLIENT


def test_create_person_forwards_client_id(cq_client, cq_returns):
    inst = cq_returns({"status": "exists", "entity_id": "e1"})
    r = cq_client.post(f"/v1/people/{USER}", json={"name": "Dana", "client_id": CLIENT})
    assert r.status_code == 200, r.text
    assert _sent(inst)["client_id"] == CLIENT
    assert r.json() == {"status": "exists", "entity_id": "e1"}


def test_a_structured_409_on_resend_comes_back_untouched(cq_client, cq_returns):
    detail = {"detail": {"code": "ALREADY_COMPLETED", "message": "Patch already completed",
                         "patch_status": "completed"}}
    cq_returns(detail, status=409)
    r = cq_client.post(f"/v1/quilt/{USER}/patches",
                       json={"type": "commitment", "text": "t", "client_id": CLIENT})
    assert r.status_code == 409
    assert r.json() == detail
