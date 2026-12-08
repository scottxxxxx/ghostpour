"""POST /v1/events/ping takes no auth, so what it stores must not be able to
carry markup into the admin page (2026-12-08, QA round 3: an app_version of
"<img src=x onerror=...>" ran on the Users tab). app_version is a version
string or it is refused."""
import uuid

import pytest


def _ping(client, version):
    return client.post("/v1/events/ping", json={
        "event_type": "app_start", "device_id": str(uuid.uuid4()), "app_version": version})


@pytest.mark.parametrize("v", ["1.20", "1.20.1", "26.1.0.3", "1.20 (2617)", "1.20(2617)",
                               "1.21-beta2", "2.0+build.7"])
def test_real_version_strings_are_accepted(client, v):
    assert _ping(client, v).status_code == 204


@pytest.mark.parametrize("v", ["<img src=x onerror=alert(1)>", "1.20<b>", "\"><svg>", "",
                               "v1.2", "1.2 beta", "1.2;drop", "1..2"])
def test_anything_else_is_refused(client, v):
    assert _ping(client, v).status_code == 422


def test_no_version_is_still_fine(client):
    r = client.post("/v1/events/ping", json={"event_type": "app_start", "device_id": str(uuid.uuid4())})
    assert r.status_code == 204
