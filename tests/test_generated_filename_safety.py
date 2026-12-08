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
