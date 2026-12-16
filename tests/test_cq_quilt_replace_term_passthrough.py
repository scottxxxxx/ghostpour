"""POST /v1/quilt/{user}/replace-term is carried verbatim (CQ #527).

The account-wide twin of the per-origin route. Same hop risks (rule 3), and
one more: CQ writes only when `preview` is exactly false, so a hop that
dropped it, or coerced it, would make every fix a silent preview.
"""
from __future__ import annotations

import json

import pytest

from tests.test_cq_project_rename_passthrough import _outbound, as_user, cq  # noqa: F401

USER = "user-rename-1"
PATH = f"/v1/quilt/{USER}/replace-term"
ECHO = {"preview": False, "matches": 12, "patches_changed": 9,
        "entities_renamed": [{"entity_id": "e1", "from": "core.ai", "to": "Kore.ai"}]}


@pytest.mark.parametrize("body", [
    {"from": "core.ai", "to": "Kore.ai", "match_case": False, "preview": True},
    {"from": "core.ai", "to": "Kore.ai", "match_case": True, "preview": False},
])
def test_all_four_keys_reach_cq_exactly(as_user, cq, body):
    cq.install(ECHO)
    resp = as_user.post(PATH, json=body)
    assert resp.status_code == 200
    method, upstream, sent = _outbound(cq)
    assert method == "POST"
    assert upstream.endswith(f"/v1/quilt/{USER}/replace-term")
    assert sent == body
    assert sent["preview"] is body["preview"]


def test_the_echo_and_a_422_come_back_whole(as_user, cq):
    cq.install(ECHO)
    ok = as_user.post(PATH, json={"from": "core.ai", "to": "Kore.ai", "match_case": False, "preview": False})
    assert json.loads(ok.content) == ECHO
    detail = {"detail": {"code": "empty_term", "message": "from and to must be non-empty"}}
    cq.install(detail, status=422)
    bad = as_user.post(PATH, json={"from": "", "to": "Kore.ai", "match_case": False, "preview": False})
    assert bad.status_code == 422 and json.loads(bad.content) == detail


def test_another_users_quilt_is_refused_before_cq_is_called(as_user, cq):
    cq.install(ECHO)
    resp = as_user.post("/v1/quilt/someone-else/replace-term",
                        json={"from": "a", "to": "b", "match_case": False, "preview": False})
    assert resp.status_code == 403
    assert cq.instance.request.await_count == 0
