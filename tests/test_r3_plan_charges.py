"""R3 on #1319: race between ASSN and verify-receipt, refunds, SS untouched,
and the purchased_at that wins the race."""
import asyncio
import sqlite3

import aiosqlite

from app.services import app_purchases as ap

TXN = "2000001299990077"


def _rows(path):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute("SELECT * FROM app_purchases ORDER BY transaction_id")]
    finally:
        c.close()


def _assn_info(txn=TXN, price=9990, purchase_ms=1_780_000_000_000):
    return {"transactionId": txn, "originalTransactionId": "2000001299990001",
            "productId": "com.weirtech.techrehearsal.sub.monthly", "price": price,
            "currency": "USD", "purchaseDate": purchase_ms, "environment": "Production"}


def test_concurrent_assn_and_verify_receipt_record_one_row(client, tmp_db_path):
    async def go():
        dbs = [await aiosqlite.connect(tmp_db_path, timeout=30) for _ in range(8)]
        try:
            jobs = []
            for i, db in enumerate(dbs):
                if i % 2:
                    jobs.append(ap.record_plan_notification(
                        db, app_id="techrehearsal", bundle_id="com.weirtech.techrehearsal",
                        notification_type="SUBSCRIBED", transaction_info=_assn_info(),
                        environment="Production"))
                else:
                    jobs.append(ap.record_plan_charge(
                        db, app_id="techrehearsal", bundle_id=None, transaction_id=TXN,
                        original_transaction_id="2000001299990001",
                        product_id="com.weirtech.techrehearsal.sub.monthly", price_milli=9990,
                        currency="USD", purchased_at="2026-12-08T10:00:00+00:00",
                        environment="Production"))
            return await asyncio.gather(*jobs)
        finally:
            for db in dbs:
                await db.close()
    out = asyncio.run(go())
    assert sorted(out).count("recorded") == 1 and len(_rows(tmp_db_path)) == 1, out


def test_refund_marks_only_its_transaction_and_reversal_restores_it(client, tmp_db_path):
    async def go():
        async with aiosqlite.connect(tmp_db_path) as db:
            for t in ("2000001299990010", "2000001299990011", "2000001299990012"):
                await ap.record_plan_notification(
                    db, app_id="techrehearsal", bundle_id="b", notification_type="DID_RENEW",
                    transaction_info=_assn_info(txn=t), environment="Production")
            r1 = await ap.record_plan_notification(
                db, app_id="techrehearsal", bundle_id="b", notification_type="REFUND",
                transaction_info={**_assn_info(txn="2000001299990011"),
                                  "revocationDate": 1_781_000_000_000}, environment="Production")
            before = _rows(tmp_db_path)
            r2 = await ap.record_plan_notification(
                db, app_id="techrehearsal", bundle_id="b", notification_type="REFUND_REVERSED",
                transaction_info=_assn_info(txn="2000001299990011"), environment="Production")
            return r1, before, r2
    r1, before, r2 = asyncio.run(go())
    assert r1 == "revoked" and r2 == "restored"
    assert [r["transaction_id"] for r in before if r["revoked_at"]] == ["2000001299990011"]
    assert not any(r["revoked_at"] for r in _rows(tmp_db_path))


def test_a_refund_for_an_unrecorded_transaction_touches_nothing(client, tmp_db_path):
    async def go():
        async with aiosqlite.connect(tmp_db_path) as db:
            await ap.record_plan_notification(
                db, app_id="techrehearsal", bundle_id="b", notification_type="SUBSCRIBED",
                transaction_info=_assn_info(), environment="Production")
            return await ap.record_plan_notification(
                db, app_id="techrehearsal", bundle_id="b", notification_type="REFUND",
                transaction_info=_assn_info(txn="2000009999999999"), environment="Production")
    assert asyncio.run(go()) == "none"
    assert not any(r["revoked_at"] for r in _rows(tmp_db_path))


def test_verify_receipt_first_dates_an_old_charge_today(client, tmp_db_path):
    """verify-receipt has no purchase date (TransactionIdentity carries none)
    and passes now(); if it wins the race, ASSN's real purchaseDate is
    IGNORED. A restore or launch-time check of a charge made weeks ago
    lands its money on today."""
    async def go():
        async with aiosqlite.connect(tmp_db_path) as db:
            await ap.record_plan_charge(
                db, app_id="techrehearsal", bundle_id=None, transaction_id=TXN,
                original_transaction_id="x", product_id="p", price_milli=9990, currency="USD",
                purchased_at="2026-12-08T10:00:00+00:00", environment="Production")
            await ap.record_plan_notification(
                db, app_id="techrehearsal", bundle_id="b", notification_type="DID_RENEW",
                transaction_info=_assn_info(purchase_ms=1_762_000_000_000),   # 2025-11-01
                environment="Production")
    asyncio.run(go())
    assert _rows(tmp_db_path)[0]["purchased_at"].startswith("2025-11"), _rows(tmp_db_path)[0]
