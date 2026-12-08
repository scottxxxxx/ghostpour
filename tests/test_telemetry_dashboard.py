"""Telemetry dashboard tests.

Covers:
- device_models mapping (known + unknown + None)
- /v1/events/ping accepts new device_model + app_locale fields
- backward compat: old payloads without the new fields still validate
- /admin/telemetry/rich shape with no filters
- /admin/telemetry/rich applies each filter correctly
- /admin/telemetry/rich respects admin auth
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone, timedelta

import pytest

from app.services.device_models import to_marketing_name


@pytest.fixture(autouse=True)
def _isolate_synced_device_map():
    """to_marketing_name tests exercise the static fallback table, but any test
    that builds the `client` fixture (app lifespan) loads the synced device map,
    which shadows the static table (priority 1). Reset that module global around
    each test here so these assertions are order-independent — this is a
    pre-existing pollution, surfaced by the full-suite ordering."""
    from app.services import device_models_sync
    saved = device_models_sync._synced
    device_models_sync._synced = {}
    yield
    device_models_sync._synced = saved


# --- device_models -------------------------------------------------------

def test_to_marketing_name_known_iphone():
    assert to_marketing_name("iPhone17,3") == "iPhone 16"


def test_to_marketing_name_known_ipad():
    assert to_marketing_name("iPad16,4") == 'iPad Pro 11" (M4)'


def test_to_marketing_name_simulator():
    assert to_marketing_name("arm64") == "Simulator (Apple Silicon)"


def test_to_marketing_name_unknown_preserves_raw():
    name = to_marketing_name("iPhone99,99")
    assert "iPhone99,99" in name
    assert name.startswith("Unknown")


def test_to_marketing_name_none():
    assert to_marketing_name(None) is None
    assert to_marketing_name("") is None


# --- /v1/events/ping accepts new fields ----------------------------------

def _device_uuid() -> str:
    return str(uuid.uuid4())


def test_ping_accepts_new_device_fields(client):
    resp = client.post(
        "/v1/events/ping",
        json={
            "event_type": "app_start",
            "device_id": _device_uuid(),
            "app_version": "1.13",
            "os_version": "26.5",
            "device_model": "iPhone17,3",
            "app_locale": "en_US",
        },
    )
    assert resp.status_code == 204


def test_ping_backward_compat_without_new_fields(client):
    """Old iOS builds that don't know about device_model still work."""
    resp = client.post(
        "/v1/events/ping",
        json={
            "event_type": "meeting_start",
            "device_id": _device_uuid(),
            "meeting_id": "m-1",
            "model_id": "cloudzap/auto",
            "app_version": "1.12",
            "os_version": "26.5",
        },
    )
    assert resp.status_code == 204


def test_ping_rejects_overly_long_device_model(client):
    resp = client.post(
        "/v1/events/ping",
        json={
            "event_type": "app_start",
            "device_id": _device_uuid(),
            "device_model": "x" * 100,  # exceeds 64-char cap
        },
    )
    assert resp.status_code == 422  # Pydantic validation


# --- /admin/telemetry/rich -----------------------------------------------

def _seed_event(client, **kwargs):
    body = {
        "event_type": "app_start",
        "device_id": _device_uuid(),
    }
    body.update(kwargs)
    r = client.post("/v1/events/ping", json=body)
    assert r.status_code == 204
    return body["device_id"]


def test_rich_endpoint_returns_expected_shape(client):
    headers = {"X-Admin-Key": "test-admin-key"}
    resp = client.get("/webhooks/admin/telemetry/rich?days=30", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    for key in (
        "days", "filters", "kpis", "version_series", "models",
        "devices", "os_versions", "distribution", "heatmap", "funnel", "options",
    ):
        assert key in data, f"missing key {key}"
    for opt_key in ("app_versions", "os_versions", "device_models", "model_ids"):
        assert opt_key in data["options"]


def test_distribution_breakdown_labels_channels(client):
    # StoreKit 2 AppTransaction.environment values -> friendly labels.
    _seed_event(client, distribution="production")
    _seed_event(client, distribution="production")
    _seed_event(client, distribution="sandbox")
    _seed_event(client)  # older build, no distribution -> "unknown" bucket
    resp = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "test-admin-key"},
    )
    dist = {row["channel"]: row for row in resp.json()["distribution"]}
    assert dist["production"]["label"] == "App Store"
    assert dist["production"]["devices"] == 2
    assert dist["sandbox"]["label"] == "TestFlight"
    assert dist["unknown"]["label"] == "Field missing (older build)"


def test_rich_endpoint_kpi_shape(client):
    _seed_event(client, app_version="1.13", os_version="26.5", device_model="iPhone17,3")
    resp = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "test-admin-key"},
    )
    k = resp.json()["kpis"]
    for key in (
        "total_events", "distinct_devices", "distinct_users",
        "app_starts", "meeting_starts", "meeting_stops", "avg_duration_sec",
    ):
        assert key in k


def test_rich_endpoint_applies_version_filter(client):
    _seed_event(client, app_version="1.12")
    _seed_event(client, app_version="1.13")
    headers = {"X-Admin-Key": "test-admin-key"}
    all_resp = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers=headers,
    ).json()
    only_113 = client.get(
        "/webhooks/admin/telemetry/rich?days=30&app_version=1.13",
        headers=headers,
    ).json()
    # Filtered total events <= unfiltered total events.
    assert only_113["kpis"]["total_events"] <= all_resp["kpis"]["total_events"]
    # And the version_series only contains 1.13.
    versions_in_series = {s["name"] for s in only_113["version_series"]}
    assert versions_in_series.issubset({"1.13"})


def test_rich_endpoint_applies_device_filter(client):
    _seed_event(client, device_model="iPhone17,3")
    _seed_event(client, device_model="iPhone18,1")
    only_17 = client.get(
        "/webhooks/admin/telemetry/rich?days=30&device_model=iPhone17,3",
        headers={"X-Admin-Key": "test-admin-key"},
    ).json()
    devices = [d["device_model"] for d in only_17["devices"]]
    assert all(d in ("iPhone17,3", "unknown") for d in devices)


def test_rich_endpoint_null_device_labeled_pre113(client):
    """Events from pre-1.13 builds have no device_model on the wire.
    The dashboard label should clearly identify this bucket so it
    doesn't look like a mountain of unrecognized device codes."""
    _seed_event(
        client,
        event_type="meeting_start",
        # explicitly no device_model
        model_id="cloudzap/auto",
        meeting_id="null-device-test",
    )
    resp = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "test-admin-key"},
    ).json()
    null_buckets = [
        d for d in resp["devices"]
        if d["device_model"] == "unknown"
    ]
    assert null_buckets, "expected a NULL device_model bucket"
    assert "pre-1.13" in null_buckets[0]["marketing_name"].lower()


def test_rich_endpoint_devices_carry_marketing_name(client):
    _seed_event(
        client,
        event_type="meeting_start",
        device_model="iPhone17,3",
        model_id="cloudzap/auto",
        meeting_id="m-x",
    )
    resp = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "test-admin-key"},
    ).json()
    devices = [d for d in resp["devices"] if d["device_model"] == "iPhone17,3"]
    assert devices, "expected an iPhone17,3 row"
    assert devices[0]["marketing_name"] == "iPhone 16"


def test_rich_endpoint_options_lists_distinct_values(client):
    _seed_event(client, app_version="1.11", os_version="26.5")
    _seed_event(client, app_version="1.13", os_version="26.5.1")
    resp = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "test-admin-key"},
    ).json()
    assert "1.11" in resp["options"]["app_versions"]
    assert "1.13" in resp["options"]["app_versions"]
    assert "26.5" in resp["options"]["os_versions"]
    assert "26.5.1" in resp["options"]["os_versions"]


def test_rich_endpoint_funnel_orders_stages(client):
    resp = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "test-admin-key"},
    ).json()
    stages = [s["stage"] for s in resp["funnel"]]
    assert stages == ["App start", "Meeting start", "Meeting stop"]


def test_rich_endpoint_requires_admin(client):
    resp = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "wrong"},
    )
    assert resp.status_code == 403


# --- directory name resolution -------------------------------------------

def test_directory_falls_back_to_email_when_no_display_name(client, tmp_db_path):
    """A signed-in user with no display_name must show their email, not
    'anonymous'. The directory's pings carry the user_id; the only reason
    they'd read anonymous is a null display_name with no fallback."""
    import sqlite3
    from tests.conftest import _insert_user

    _insert_user(tmp_db_path, user_id="no-name-user", tier="pro", monthly_limit=5.10)
    conn = sqlite3.connect(tmp_db_path)
    conn.execute(
        "UPDATE users SET display_name = NULL, email = ? WHERE id = ?",
        ("noname@example.com", "no-name-user"),
    )
    conn.commit()
    conn.close()

    _seed_event(client, user_id="no-name-user", device_model="iPhone17,3", app_locale="en_US")
    data = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "test-admin-key"},
    ).json()
    row = next((d for d in data["directory"] if d.get("name") == "noname@example.com"), None)
    assert row is not None, [d.get("name") for d in data["directory"]]
    assert row["signed_in"] is True


def test_directory_prefers_display_name_when_present(client, tmp_db_path):
    from tests.conftest import _insert_user

    _insert_user(tmp_db_path, user_id="named-user", tier="pro", monthly_limit=5.10)
    _seed_event(client, user_id="named-user", device_model="iPhone17,3")
    data = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "test-admin-key"},
    ).json()
    assert "Test User" in [d.get("name") for d in data["directory"]]


def test_os_majors_count_each_device_once_per_major(client):
    # A device that updated 26.0.1 to 26.1 inside the window counts once,
    # under the version it reported last (2026-12-08; it used to sit under
    # both minor rows, and the Overview columns summed past 100%).
    upgraded = _seed_event(client, os_version="26.0.1")
    _seed_event(client, os_version="26.1", device_id=upgraded)
    _seed_event(client, os_version="18.6.2")
    _seed_event(client)  # no os_version
    data = client.get(
        "/webhooks/admin/telemetry/rich?days=30",
        headers={"X-Admin-Key": "test-admin-key"},
    ).json()
    minors = {r["os_version"]: r["devices"] for r in data["os_versions"]}
    majors = {r["major"]: r["devices"] for r in data["os_majors"]}
    assert minors == {"26.1": 1, "18.6.2": 1, "unknown": 1}
    assert majors == {"26": 1, "18": 1, "unknown": 1}


def test_daily_counts_and_the_prior_window_for_the_kpi_cards(client, tmp_db_path):
    import sqlite3
    a = _seed_event(client, event_type="meeting_start", meeting_id=str(uuid.uuid4()))
    _seed_event(client, event_type="meeting_start", meeting_id=str(uuid.uuid4()), device_id=a)
    old = _seed_event(client, event_type="meeting_start", meeting_id=str(uuid.uuid4()))
    ten_days_ago = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(tmp_db_path)
    conn.execute("UPDATE telemetry_events SET received_at = ? WHERE device_id = ?", (ten_days_ago, old))
    conn.commit()
    conn.close()
    headers = {"X-Admin-Key": "test-admin-key"}
    week = client.get("/webhooks/admin/telemetry/rich?days=7", headers=headers).json()
    assert week["kpis"]["meeting_starts"] == 2
    assert week["prior"] == {"meeting_starts": 1, "distinct_devices": 1}, "days 8 to 14 hold only the old device"
    assert [(r["meetings"], r["devices"]) for r in week["daily"]] == [(2, 1)]
    # Raw events are kept 30 days, so a 30-day window has no whole prior window.
    month = client.get("/webhooks/admin/telemetry/rich?days=30", headers=headers).json()
    assert month["prior"] is None
    assert [(r["meetings"], r["devices"]) for r in month["daily"]] == [(1, 1), (2, 1)]


def test_a_device_that_updated_ios_counts_once_under_its_latest_version(client):
    """2026-12-08: counting distinct devices per version put a device that
    updated mid-window under both versions, so the Overview columns summed
    past the device total (69% + 63% + 56%). Each device now counts once,
    under the version its latest event reported."""
    upgraded = _seed_event(client, os_version="25.4")
    _seed_event(client, device_id=upgraded, os_version="26.1")
    _seed_event(client, device_id=upgraded, event_type="app_start")  # later, no os_version
    _seed_event(client, os_version="26.0.1")
    data = client.get("/webhooks/admin/telemetry/rich?days=30",
                      headers={"X-Admin-Key": "test-admin-key"}).json()
    by_version = {r["os_version"]: r["devices"] for r in data["os_versions"]}
    by_major = {r["major"]: r["devices"] for r in data["os_majors"]}
    assert by_version == {"26.1": 1, "26.0.1": 1}
    assert by_major == {"26": 2}
    total = data["kpis"]["distinct_devices"]
    assert sum(by_version.values()) == total == sum(by_major.values())
