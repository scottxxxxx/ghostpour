"""An admin grant of an app's FREE plan to one account (Scott, 2026-12-02).

A Tech Rehearsal simulator test account cannot sign in with Apple, so it can
never reach the free plan the normal way, and anonymous with no plan gets
nothing. The grant gives exactly what signing in gives: free, never paid, and
a real purchase still wins. Asserted on what the client decodes
(GET /v1/entitlement and the chat gate), not only on the stored row.
"""
import uuid
from unittest.mock import patch

from tests.test_tr_plan import (ROUTE, TR, _anon, _buy, _chat, _q, _sign, _signed_in)

ADMIN = {"X-Admin-Key": "test-admin-key"}


def _grant(client, uid, granted=True, app_id="techrehearsal"):
    return client.post("/webhooks/admin/app-free-grant", headers=ADMIN,
                       json={"user_id": uid, "app_id": app_id, "granted": granted})


def test_an_anonymous_tr_account_with_the_grant_reads_free(client):
    uid, hdr, _ = _anon(client)
    assert client.get("/v1/entitlement", headers=hdr).json()["entitlement"] == "none"
    r = _grant(client, uid)
    assert r.status_code == 200, r.text
    assert r.json()["is_anonymous"] is True
    assert r.json()["entitlement"]["entitlement"] == "free"
    body = client.get("/v1/entitlement", headers=hdr).json()
    assert body["entitlement"] == "free" and body["is_trial"] is False


def test_the_grant_lets_the_chat_through_instead_of_the_plan_refusal(client):
    uid, hdr, _ = _anon(client)
    _grant(client, uid)
    from app.models.chat import ChatResponse
    seen = []

    async def _ok(*a, **k):
        seen.append(1)
        return ChatResponse(text="ok", input_tokens=1, output_tokens=1, model="m",
                            provider="anthropic", usage={})
    with patch(ROUTE, _ok):
        r = _chat(client, hdr)
    assert r.status_code == 200, r.text
    assert (r.json().get("feature_state") or {}).get("code") != "techrehearsal_plan_required"
    assert seen, "the model was never called"


def test_removing_the_grant_returns_the_account_to_no_plan(client, tmp_db_path):
    uid, hdr, _ = _anon(client)
    _grant(client, uid)
    r = _grant(client, uid, granted=False)
    assert r.json()["entitlement"]["entitlement"] == "none"
    assert client.get("/v1/entitlement", headers=hdr).json()["entitlement"] == "none"
    assert _q(tmp_db_path, "SELECT * FROM app_entitlements WHERE user_id = ?", (uid,)) == []


def test_a_real_purchase_wins_over_the_grant(client, monkeypatch):
    uid, hdr, _ = _anon(client)
    _grant(client, uid)
    _sign(monkeypatch)
    _buy(client, hdr)
    assert client.get("/v1/entitlement", headers=hdr).json()["entitlement"] == "paid"


def test_the_grant_never_touches_the_ss_tier(client, tmp_db_path):
    uid, _, _ = _anon(client)
    before = _q(tmp_db_path, "SELECT tier, monthly_cost_limit_usd FROM users WHERE id = ?", (uid,))
    _grant(client, uid)
    assert _q(tmp_db_path, "SELECT tier, monthly_cost_limit_usd FROM users WHERE id = ?", (uid,)) == before


def test_an_app_without_its_own_plan_and_an_unknown_account_are_refused(client):
    uid, _, _ = _anon(client)
    assert _grant(client, uid, app_id="shouldersurf").status_code == 400
    assert _grant(client, str(uuid.uuid4())).status_code == 404


def test_the_route_needs_the_admin_key(client):
    uid, _, _ = _anon(client)
    r = client.post("/webhooks/admin/app-free-grant", headers={"X-Admin-Key": "wrong"},
                    json={"user_id": uid, "app_id": "techrehearsal", "granted": True})
    assert r.status_code in (401, 403)
