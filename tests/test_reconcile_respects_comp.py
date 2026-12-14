"""The six-hour sweep never lowers a comped account (Steven, 2026-12-12 to 14:
his comp held through the DB trigger, but the sweep logged a fake pro->free
"reconciled" event every six hours, ten in two days). Run through sweep(), so
the real SELECT is what carries comp_tier."""
from __future__ import annotations

import aiosqlite
import pytest

from tests.test_reconcile_newer_purchase import OLD_OTID, _one, _set, lapsed_apple  # noqa: F401
from tests.conftest import _insert_user


async def _sweep(db_path):
    from app.services import subscription_reconcile as recon
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        res = await recon.sweep(db)
        await db.commit()
        return res


def _lapsed_pro(db_path, user_id, comp):
    _insert_user(db_path, user_id=user_id, tier="pro")
    _set(db_path, "UPDATE users SET original_transaction_id = ?, comp_tier = ? WHERE id = ?",
         (OLD_OTID, comp, user_id))


@pytest.mark.asyncio
async def test_a_comped_lapsed_account_is_left_alone(client, tmp_db_path, lapsed_apple):
    u = "1bb4501d-0000-4000-8000-000000000001"
    _lapsed_pro(tmp_db_path, u, "pro")
    res = await _sweep(tmp_db_path)
    assert res["fixes"] == []
    assert _one(tmp_db_path, "SELECT tier FROM users WHERE id = ?", (u,))[0] == "pro"
    assert _one(tmp_db_path, "SELECT COUNT(*) FROM subscription_events WHERE user_id = ? "
                "AND event_type = 'reconciled'", (u,))[0] == 0


@pytest.mark.asyncio
async def test_an_uncomped_lapsed_account_is_still_lowered(client, tmp_db_path, lapsed_apple):
    u = "1bb4501d-0000-4000-8000-000000000002"
    _lapsed_pro(tmp_db_path, u, None)
    res = await _sweep(tmp_db_path)
    assert res["fixes"] == [{"user_id": u, "change": "pro->free"}]
    assert _one(tmp_db_path, "SELECT tier FROM users WHERE id = ?", (u,))[0] == "free"
