"""A comped account never drops below its comp tier (Scott, 2026-12-09, asked
that one of our own accounts stay Pro whether or not it pays). The floor is a trigger on users, so these drive real
lowering paths end to end and read the row back."""
import sqlite3

import pytest


@pytest.fixture
def admin_headers():
    return {"X-Admin-Key": "test-admin-key"}


def _row(db, uid):
    c = sqlite3.connect(db)
    try:
        return c.execute(
            "SELECT tier, comp_tier, monthly_cost_limit_usd, monthly_used_usd "
            "FROM users WHERE id=?", (uid,)).fetchone()
    finally:
        c.close()


def _admin(client, admin_headers, uid, tier, comp=None):
    body = {"user_id": uid, "tier": tier}
    if comp is not None:
        body["comp"] = comp
    return client.post("/webhooks/admin/set-tier", json=body, headers=admin_headers)


def _comp_pro(client, admin_headers, uid):
    r = _admin(client, admin_headers, uid, "pro", comp=True)
    assert r.status_code == 200, r.text
    assert r.json()["comp_tier"] == "pro"
    assert r.json()["new_tier"] == "pro"


def test_sync_with_no_product_keeps_a_comped_account_on_pro(client, free_user, tmp_db_path, admin_headers):
    uid = free_user["user_id"]
    _comp_pro(client, admin_headers, uid)
    r = client.post("/v1/sync-subscription", json={"active_product_id": None},
                    headers=free_user["headers"])
    assert r.status_code == 200
    assert r.json()["action"] == "none"
    assert r.json()["tier"] == "pro"
    assert _row(tmp_db_path, uid)[0] == "pro"


def test_a_raw_downgrade_write_is_put_back_with_the_old_allowance(client, free_user, tmp_db_path, admin_headers):
    """What _downgrade_to_free (ASSN EXPIRED, REVOKE, REFUND) does to the row:
    tier free and the meter set to the free cap. The trigger has to undo all of
    it, or a comped account keeps Pro on paper with no allowance left."""
    uid = free_user["user_id"]
    _comp_pro(client, admin_headers, uid)
    before = _row(tmp_db_path, uid)
    c = sqlite3.connect(tmp_db_path)
    c.execute("UPDATE users SET tier='free', monthly_cost_limit_usd=0.05, "
              "monthly_used_usd=0.05, is_trial=0 WHERE id=?", (uid,))
    c.commit()
    c.close()
    assert _row(tmp_db_path, uid) == before


def test_admin_lowering_without_removing_the_comp_is_refused_and_echoed(client, free_user, tmp_db_path, admin_headers):
    uid = free_user["user_id"]
    _comp_pro(client, admin_headers, uid)
    r = _admin(client, admin_headers, uid, "free")
    assert r.json()["new_tier"] == "pro"
    assert _row(tmp_db_path, uid)[0] == "pro"


def test_removing_the_comp_lets_the_tier_drop(client, free_user, tmp_db_path, admin_headers):
    uid = free_user["user_id"]
    _comp_pro(client, admin_headers, uid)
    r = _admin(client, admin_headers, uid, "free", comp=False)
    assert r.json()["new_tier"] == "free"
    assert r.json()["comp_tier"] is None
    assert _row(tmp_db_path, uid)[:2] == ("free", None)


def test_an_account_without_a_comp_still_downgrades(client, free_user, tmp_db_path, admin_headers):
    uid = free_user["user_id"]
    _admin(client, admin_headers, uid, "pro")
    r = client.post("/v1/sync-subscription", json={"active_product_id": None},
                    headers=free_user["headers"])
    assert r.json()["action"] == "downgraded"
    assert _row(tmp_db_path, uid)[0] == "free"
