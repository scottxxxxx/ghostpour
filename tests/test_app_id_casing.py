"""X-App-ID casing / whitespace variants vs per-app gates (QA D4, 2026-12-08).

Written by qa-backend as repros; they fail on main and pass once the
middleware normalises the id (app/request_context.normalize_app_id).

budget_config()/app_entry() normalise the id (strip + lower) but
would_exceed_flat_budget() sums usage_log by the RAW header, and the strict
app-claim check compares raw strings. So the same N-400 lane is reachable
under several ids, each with its own spend bucket.
"""
import pytest

from tests.test_app_budget import _seed_spend, _chat_body, _served_n400_cap


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["N400", "n400 ", " N400"])
async def test_over_cap_n400_user_is_stopped_under_any_casing(client, free_user, tmp_db_path, variant):
    # User is over the n400 cap under the canonical id
    _seed_spend(tmp_db_path, free_user["user_id"], "n400", 99.0)
    with _served_n400_cap(client, 50.0):
        canon = client.post("/v1/chat", json=_chat_body(),
                            headers={**free_user["headers"], "X-App-ID": "n400"})
        r = client.post("/v1/chat", json=_chat_body(),
                        headers={**free_user["headers"], "X-App-ID": variant})
    assert canon.json()["feature_state"]["budget_exhausted"] is True  # control
    fs = (r.json() or {}).get("feature_state") or {}
    assert fs.get("budget_exhausted") is True, (variant, r.status_code, r.text[:300])


def test_strict_app_claim_compares_raw_strings():
    from app.services.app_claim import refuse_reason
    # An SS-scoped token calling the n400 lane via a casing variant
    assert refuse_reason("shouldersurf", "n400") is not None  # control
    assert refuse_reason("shouldersurf", "N400") is not None
    assert refuse_reason("unscoped", "N400") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["techrehearsal", "TechRehearsal", "techrehearsal "])
async def test_over_cap_tr_user_is_stopped_under_any_casing(client, free_user, tmp_db_path, variant):
    """TR free cap is $5. User has $99 of TR spend this month. The TR gate in
    chat.py runs only when app_id == "techrehearsal" (raw string)."""
    _seed_spend(tmp_db_path, free_user["user_id"], "techrehearsal", 99.0)
    _seed_spend(tmp_db_path, free_user["user_id"], variant, 99.0)
    r = client.post("/v1/chat", json=_chat_body(),
                    headers={**free_user["headers"], "X-App-ID": variant})
    body = r.json() or {}
    fs = body.get("feature_state") or {}
    assert fs.get("budget_exhausted") is True or body.get("text", "x") == "", \
        (variant, r.status_code, r.text[:300])


def test_casing_variant_still_leaves_the_shared_meter():
    """Shows the other half: the variant is treated as TR/N-400 for metering
    (spend NOT added to the SS account row) even though the per-app gate is
    skipped or bucketed separately."""
    from app.routers.config import load_apps
    from app.services.app_budget import meters_on_its_own
    assert meters_on_its_own(load_apps(), "TechRehearsal") is True
    assert meters_on_its_own(load_apps(), "N400") is True


def test_normalize_app_id_maps_variants_to_the_registered_spelling():
    from app.request_context import normalize_app_id
    assert normalize_app_id("TechRehearsal") == "techrehearsal"
    assert normalize_app_id(" N400 ") == "n400"
    assert normalize_app_id("i765\t") == "i765"
    assert normalize_app_id(None) == "unknown"
    assert normalize_app_id("   ") == "unknown"
    # Unregistered ids are folded but kept, so logs still show what came in.
    assert normalize_app_id(" SomeNewApp ") == "somenewapp"


def test_a_claim_minted_from_a_raw_spelling_still_matches_its_app():
    """A token minted before normalisation may carry "N400"; it names the
    same app and must not be refused on the strict-claim check."""
    from app.services.app_claim import mint_claim, refuse_reason
    assert refuse_reason("N400", "n400") is None
    assert mint_claim(" N400") == "n400"


def test_usage_rows_record_the_canonical_id(client, free_user, tmp_db_path):
    import sqlite3
    r = client.post("/v1/chat", json=_chat_body(),
                    headers={**free_user["headers"], "X-App-ID": " TechRehearsal "})
    assert r.status_code == 200
    conn = sqlite3.connect(tmp_db_path)
    ids = {row[0] for row in conn.execute("SELECT app_id FROM usage_log")}
    conn.close()
    assert ids <= {"techrehearsal"}, ids
