"""QA (qa-backend, round 3) on #1314: many recall dumps at once on worker
threads keep the ring and never raise. Only this test catches a bare
unlink() (two threads pruning the same oldest file)."""
import asyncio
import logging

from app import database
from app.services import context_quilt as cq


def test_concurrent_dumps_keep_the_ring_and_never_raise(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(database, "_db_path", str(tmp_path / "gp.db"), raising=False)

    async def go():
        loop = asyncio.get_running_loop()
        futs = [loop.run_in_executor(None, cq._debug_dump_recall, {"i": i}, {"r": i})
                for i in range(40)]
        await asyncio.gather(*futs)
    with caplog.at_level(logging.WARNING):
        asyncio.run(go())
    files = list((tmp_path / "cq_recall_debug").glob("recall-*.json"))
    assert 1 <= len(files) <= 5 + 8, len(files)
    failed = [r for r in caplog.records if r.getMessage() == "cq_recall_debug_dump_failed"]
    assert failed == [], [getattr(r, "error", "") for r in failed]
