"""QA (qa-backend, round 4): a REVOKED share's extracted audio sidecar and card PNG are never
deleted. revoke() unlinks only the archive and blanks storage_path, and
purge_expired() finds the sidecars by globbing beside storage_path, which
is now ''. The meeting audio outlives the share on disk."""
import asyncio
import sqlite3
from pathlib import Path

import aiosqlite

from app.services import meeting_shares
from tests.test_share_audio import _bundle, _share


def test_revoked_share_leaves_no_sidecars_after_purge(client, pro_user, tmp_db_path):
    token = _share(client, pro_user, _bundle())
    assert client.get(f"/s/{token}/audio/0").status_code == 200
    client.get(f"/s/{token}/card.png")
    c = sqlite3.connect(tmp_db_path)
    share_id, archive = c.execute(
        "SELECT id, storage_path FROM meeting_shares WHERE token = ?", (token,)).fetchone()
    c.close()
    sidecars = [p for p in Path(archive).parent.glob(Path(archive).name + ".*")]
    assert any(".audio" in p.name for p in sidecars), sidecars
    r = client.delete(f"/v1/shares/{share_id}", headers=pro_user["headers"])
    assert r.status_code == 200
    assert client.get(f"/s/{token}/audio/0").status_code == 410   # route gate holds

    async def purge():
        async with aiosqlite.connect(tmp_db_path) as db:
            db.row_factory = aiosqlite.Row
            return await meeting_shares.purge_expired(db)
    assert asyncio.run(purge()) >= 1
    left = [p.name for p in sidecars if p.exists()]
    assert left == [], f"orphaned after revoke + purge: {left}"
