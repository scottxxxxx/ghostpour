"""A generated file's name is safe to use as one path component on the
client (QA round 4, M2).

The name is model-chosen. QA sent `../../../Documents/x.xlsx` through and it
reached the wire unchanged; GP stores bytes by id, but SS's share copy
appends the name to a directory. `generated_files.stage` is the one place a
generated file's name enters the wire, so it is cleaned there, and a name
that is already safe stays byte-identical.
"""

import asyncio

import aiosqlite
import pytest

from app.services import generated_files as gf
from app.services.generated_files import FILENAME_MAX_CHARS, safe_filename


@pytest.mark.parametrize("good", [
    "Q3 Plan.xlsx", "Résumé – final.docx", "x.y.z.pptx", "a. b.pdf",
    "v1.2 notes", "会议纪要.docx", "Budget (draft) #2.xlsx",
    "Console.pdf", "COM10.docx", "Nullify.xlsx", "LPT.docx",
])
def test_a_safe_name_is_byte_identical(good):
    assert safe_filename(good) == good


@pytest.mark.parametrize("bad,want", [
    ("../../../Documents/x.xlsx", "x.xlsx"),
    ("..\\..\\Windows\\x.docx", "x.docx"),
    ("/etc/passwd", "passwd"),
    (".hidden.pdf", "hidden.pdf"),
    (".xlsx", "file.xlsx"),
    ("...docx", "file.docx"),
    ("..", "file"),
    ("dir/", "file"),
    ("", "file"),
    (None, "file"),
    ("x\n\r\t.pdf", "x.pdf"),
    ("nul\x00byte.docx", "nulbyte.docx"),
    ("report‮xcod.exe", "reportxcod.exe"),
    ("a\u200bb.pdf", "ab.pdf"),
    ("\ufeffQ3.xlsx", "Q3.xlsx"),
    ("x\u2060y\u200d.docx", "xy.docx"),
    ("CON.xlsx", "_CON.xlsx"),
    ("con", "_con"),
    ("nul.tar.gz", "_nul.tar.gz"),
    ("COM1.docx", "_COM1.docx"),
    ("LPT9.pdf", "_LPT9.pdf"),
    ("../AUX.pptx", "_AUX.pptx"),
])
def test_an_unsafe_name_is_cleaned(bad, want):
    assert safe_filename(bad) == want


def test_a_long_name_is_capped_and_keeps_its_extension():
    out = safe_filename("a" * 500 + ".xlsx")
    assert len(out) == FILENAME_MAX_CHARS and out.endswith(".xlsx")


def test_no_output_ever_carries_a_separator_or_a_leading_dot():
    nasty = ["../a", "a/../../b.pdf", "\\\\server\\share\\c.docx", ". . /x", "./.x.pdf"]
    for n in nasty:
        out = safe_filename(n)
        assert "/" not in out and "\\" not in out and not out.startswith("."), (n, out)
        assert out not in ("", ".", ".."), (n, out)


def test_stage_writes_and_returns_the_cleaned_name(tmp_path, monkeypatch):
    """The stored row and the wire payload both carry the clean name."""
    monkeypatch.setattr(gf, "STAGING_DIR", tmp_path / "staging")

    async def go():
        async with aiosqlite.connect(":memory:") as db:
            db.row_factory = aiosqlite.Row
            await db.execute(
                """CREATE TABLE generated_files (id TEXT PRIMARY KEY, user_id TEXT,
                   app_id TEXT, name TEXT, media_type TEXT, size_bytes INTEGER,
                   storage_path TEXT, created_at TEXT, expires_at TEXT,
                   acked_at TEXT)""")
            out = await gf.stage(db, user_id="u", app_id="shouldersurf",
                                 name="../../../Documents/x.xlsx",
                                 media_type="application/x", content=b"abc")
            row = await (await db.execute("SELECT name FROM generated_files")).fetchone()
            good = await gf.stage(db, user_id="u", app_id="shouldersurf",
                                  name="Q3 Plan.xlsx", media_type="application/x",
                                  content=b"abc")
            return out, row["name"], good

    out, stored, good = asyncio.run(go())
    assert out["name"] == "x.xlsx" and stored == "x.xlsx"
    assert good["name"] == "Q3 Plan.xlsx"


def test_the_download_route_cleans_a_name_staged_before_the_fix(client, pro_user, tmp_db_path, tmp_path):
    """Rows staged before stage() cleaned names still hold the raw one; the
    download's Content-Disposition is cleaned on the way out."""
    import sqlite3
    from datetime import datetime, timedelta, timezone
    blob = tmp_path / "old.bin"
    blob.write_bytes(b"PK")
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    con = sqlite3.connect(tmp_db_path)
    con.execute("INSERT INTO generated_files (id, user_id, app_id, name, media_type, size_bytes, "
                "storage_path, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("gpf_old", pro_user["user_id"], "shouldersurf", "../../../Documents/CON.xlsx",
                 "application/x", 2, str(blob), future, future))
    con.commit(); con.close()
    r = client.get("/v1/generated-files/gpf_old", headers=pro_user["headers"])
    assert r.status_code == 200, r.text
    cd = r.headers["content-disposition"]
    assert "_CON.xlsx" in cd and ".." not in cd and "/" not in cd, cd


def test_a_stored_generation_serves_cleaned_names():
    """A generation finished before the fix stored the raw wire entries;
    the poll and discovery reads clean them."""
    from app.services.generated_files import safe_file_entries
    stored = [{"file_id": "gpf_1", "name": "../x.xlsx", "size_bytes": 3},
              {"file_id": "gpf_2", "name": "Q3 Plan.xlsx"}, "not-a-dict"]
    out = safe_file_entries(stored)
    assert [e["name"] for e in out[:2]] == ["x.xlsx", "Q3 Plan.xlsx"]
    assert out[0]["file_id"] == "gpf_1" and out[2] == "not-a-dict"
    assert stored[0]["name"] == "../x.xlsx", "the stored list must not be mutated"


def test_the_generation_reads_clean_a_stored_raw_name(client, pro_user, tmp_db_path):
    """Through the real reads (poll and discovery), not the helper alone."""
    import json
    import sqlite3
    from datetime import datetime, timedelta, timezone

    from app.services import generation_turns as gt
    now = datetime.now(timezone.utc)
    con = sqlite3.connect(tmp_db_path)
    con.execute(
        "INSERT INTO generations (generation_id, user_id, app_id, status, text, error_json, "
        "files_json, started_at, completed_at, expires_at, project_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("gen-old", pro_user["user_id"], "shouldersurf", "done", "ok", None,
         json.dumps([{"file_id": "gpf_x", "name": "../../NUL.docx"}]),
         now.isoformat(), now.isoformat(), (now + timedelta(hours=1)).isoformat(), "p1"))
    con.commit(); con.close()

    async def go():
        async with aiosqlite.connect(tmp_db_path) as db:
            db.row_factory = aiosqlite.Row
            one = await gt.lookup_terminal(db, pro_user["user_id"], "gen-old")
            many = await gt.list_for_scope(db, pro_user["user_id"], project_id="p1")
            return one, many

    one, many = asyncio.run(go())
    assert one["generated_files"][0]["name"] == "_NUL.docx", one
    names = [f["name"] for e in many for f in e.get("generated_files", [])]
    assert names == ["_NUL.docx"], many
