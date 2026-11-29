"""A dated hold keeps one app's usage_log rows whole past both retention
windows (Scott, 2026-11-16: Steven's N-400 run is the only N-400 session from
a production install). Rows outside the window, or of another app, still go."""
import json

import pytest

from app.services import retention
from tests.test_usage_log_expiry import ANON, _ids, _iso, _row, db  # noqa: F401


def _hold(lo, hi, app="n400"):
    return ((app, _iso(hi)[:19], _iso(lo)[:19]),)


@pytest.mark.asyncio
async def test_held_rows_are_not_expired_and_not_carried(db):  # noqa: F811
    await _row(db, "held", ANON, "n400", 100, 2.0)
    await _row(db, "gone", ANON, "n400", 130, 1.0)
    await _row(db, "other_app", ANON, "i765", 100, 1.0)
    await db.commit()
    n = await retention.expire_old_usage_rows(db, holds=_hold(95, 105))
    assert n == 2 and await _ids(db) == {"held"}
    carry = (await (await db.execute(
        "SELECT lifetime_usd FROM anonymous_spend_carry WHERE app_id = 'n400'")).fetchone())[0]
    assert carry == pytest.approx(1.0)  # only the expired row, never the held one


def test_the_steven_hold_is_one_day_and_nothing_else():
    """Narrowed 2026-11-28: his run is all on 2026-11-14. The earlier window
    (11-09 to 11-17) also held two other accounts' rows."""
    assert retention.HOLD_USAGE_WINDOWS == (
        ("n400", "2026-11-14T00:00:00", "2026-11-15T00:00:00"),)


@pytest.mark.asyncio
async def test_the_configured_hold_keeps_the_14th_and_lets_the_9th_and_13th_go(db):  # noqa: F811
    """The three days that had rows in the old window, at an age past both
    retention windows: only the 14th survives, raw request and all."""
    meta = json.dumps({"raw_request": {"x": 1}, "raw_response": "r"})
    days = {"nov09": "2026-11-09T19:24:00", "nov13": "2026-11-13T19:10:00",
            "nov14": "2026-11-14T04:20:00", "nov14_last": "2026-11-14T23:59:59",
            "nov15": "2026-11-15T00:00:00"}
    for rid in days:
        await _row(db, rid, ANON, "n400", 1, 0.1)
        await db.execute("UPDATE usage_log SET metadata = ?, request_timestamp = ? WHERE id = ?",
                         (meta, days[rid], rid))
    await db.commit()
    # retention_days=0: every row is past the window, whatever today is.
    await retention.strip_old_raw_requests(db, retention_days=0)
    got = {r[0]: json.loads(r[1]) for r in await (await db.execute(
        "SELECT id, metadata FROM usage_log")).fetchall()}
    assert {k for k, v in got.items() if "raw_request" in v} == {"nov14", "nov14_last"}
    await retention.expire_old_usage_rows(db, retention_days=0)
    assert await _ids(db) == {"nov14", "nov14_last"}


@pytest.mark.asyncio
async def test_held_rows_keep_raw_request(db):  # noqa: F811
    meta = json.dumps({"raw_request": {"x": 1}, "raw_response": "r"})
    for rid, days in (("held", 40), ("stripped", 60)):
        await _row(db, rid, ANON, "n400", days, 0.1)
        await db.execute("UPDATE usage_log SET metadata = ? WHERE id = ?", (meta, rid))
    await db.commit()
    await retention.strip_old_raw_requests(db, holds=_hold(35, 45))
    got = {r[0]: json.loads(r[1]) for r in await (await db.execute(
        "SELECT id, metadata FROM usage_log")).fetchall()}
    assert "raw_request" in got["held"] and "raw_request" not in got["stripped"]


@pytest.mark.asyncio
async def test_delete_all_my_data_erases_a_held_row(db):  # noqa: F811
    """A hold only stops the retention sweeps. A person's own deletion
    request removes their rows whether or not a hold covers them."""
    from app.services.account_deletion import delete_user_data

    await _row(db, "held", ANON, "n400", 1, 0.1)
    await db.execute("UPDATE usage_log SET request_timestamp = '2026-11-14T04:20:00' WHERE id = 'held'")
    await db.commit()
    await retention.expire_old_usage_rows(db, retention_days=0)
    assert await _ids(db) == {"held"}, "the sweep leaves it"
    await delete_user_data(db, ANON, "n400")
    assert await _ids(db) == set(), "the person's own request does not"
