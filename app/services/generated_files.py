"""Staging store for generated documents (phase 2a, design:
docs/design/documents-phase2-returned-files.md §4).

NOT a file store: SS downloads the artifact the moment the response lands
and persists it client-side (meeting record / save-as-Reference). GP holds
bytes only for the fetch window — 6h expiry, 50MB live cap per user, purge
sweep at startup and hourly. The serve endpoint authenticates and checks
ownership; a purged or expired id is a plain 404 (the client's copy is the
durable one, so a dead staging entry costs nothing).
"""

from __future__ import annotations

import logging
import os
import time
import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite

logger = logging.getLogger("ghostpour.generated_files")

STAGING_DIR = Path(os.environ.get("CZ_DATA_DIR", "data")) / "generated_files"
EXPIRY_HOURS = 6
PER_USER_LIVE_CAP_BYTES = 50 * 1024 * 1024


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- the filename that reaches the wire ---------------------------------------

FILENAME_MAX_CHARS = 120
DEFAULT_FILENAME_STEM = "file"
# Bidi controls that can make "report\u202excod.exe" read as "report.docx",
# and the zero-width and format characters that make two names look alike
# (U+200B to U+200F, U+2060 word joiner, U+FEFF byte order mark).
_BIDI = {"\u200b", "\u200c", "\u200d", "\u200e", "\u200f",
         "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
         "\u2060", "\u2066", "\u2067", "\u2068", "\u2069", "\ufeff"}
# Device names Windows refuses as a file stem whatever the extension.
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL",
                     *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_filename(name: object) -> str:
    """The display name a staged file carries on the wire, made safe to use
    as a single path component on the client.

    The name is model-chosen (the sandbox's own filename, or the plan's
    `filename`), and QA round 4 sent `../../../Documents/x.xlsx` straight
    through. GP stores bytes by id, so the server never used it as a path,
    but a client that appends it to a directory would. So: basename only
    (either separator), control, bidi, zero-width and format characters
    removed, no leading dots or spaces, at most FILENAME_MAX_CHARS with the
    extension kept, a Windows device name (CON, NUL, COM1...) prefixed with
    `_`, and `file<ext>` when nothing usable is left. A name that is already safe
    comes back byte-identical."""
    raw = name if isinstance(name, str) else ""
    base = raw.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base
                   if ch not in _BIDI and ch >= " " and not ("\x7f" <= ch <= "\x9f"))
    base = base.rstrip(" ")
    stem, dot, ext = base.rpartition(".")
    if not dot or not ext.isalnum() or len(ext) > 10:
        stem, ext = base, ""
    stem = stem.lstrip(". ")
    ext = f".{ext}" if ext else ""
    if not stem.strip(". "):
        return DEFAULT_FILENAME_STEM + ext
    if len(stem) + len(ext) > FILENAME_MAX_CHARS:
        stem = stem[: FILENAME_MAX_CHARS - len(ext)].rstrip(" .") or DEFAULT_FILENAME_STEM
    if stem.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED:
        stem = "_" + stem
    return stem + ext


def safe_file_entries(entries: list) -> list:
    """A stored list of staged-file wire entries with each name made safe.
    Rows staged before safe_filename existed (2026-12-08) still carry the
    model's raw name; this cleans them when they are served again."""
    out = []
    for e in entries or []:
        if isinstance(e, dict) and "name" in e:
            e = {**e, "name": safe_filename(e["name"])}
        out.append(e)
    return out


async def live_bytes_for_user(db: aiosqlite.Connection, user_id: str) -> int:
    row = await (await db.execute(
        "SELECT COALESCE(SUM(size_bytes), 0) AS n FROM generated_files "
        "WHERE user_id = ? AND expires_at > ?",
        (user_id, _now().isoformat()),
    )).fetchone()
    return int(row["n"] if row else 0)


async def stage(
    db: aiosqlite.Connection,
    *,
    user_id: str,
    app_id: str | None,
    name: str,
    media_type: str,
    content: bytes,
) -> dict | None:
    """Write one artifact into staging. Returns the row dict for the wire
    payload, or None when the per-user live cap would be exceeded (the
    generation's text answer still returns — files are best-effort)."""
    # The one place a generated file's name enters the wire (both
    # generation lanes and the template renderer stage through here).
    safe = safe_filename(name)
    if safe != name:
        logger.warning("generated_files: unsafe filename rewritten %r -> %r", name, safe)
        name = safe
    if await live_bytes_for_user(db, user_id) + len(content) > PER_USER_LIVE_CAP_BYTES:
        # Discovery keeps done files for 7 days, so a busy week can reach the
        # cap. Files the client has already ACKED (presented and ingested)
        # go first, oldest first; only when nothing acked is left is the
        # new file refused.
        await purge_oldest_acked_for_user(
            db, user_id, len(content) - (PER_USER_LIVE_CAP_BYTES - await live_bytes_for_user(db, user_id)))
    if await live_bytes_for_user(db, user_id) + len(content) > PER_USER_LIVE_CAP_BYTES:
        logger.warning("generated_files: user %s over live cap — dropping %r", user_id[:8], name)
        return None

    fid = "gpf_" + uuid.uuid4().hex
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    path = STAGING_DIR / fid
    path.write_bytes(content)

    created = _now()
    expires = created + timedelta(hours=EXPIRY_HOURS)
    await db.execute(
        """INSERT INTO generated_files
           (id, user_id, app_id, name, media_type, size_bytes, storage_path, created_at, expires_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (fid, user_id, app_id, name, media_type, len(content), str(path),
         created.isoformat(), expires.isoformat()),
    )
    await db.commit()
    return {
        "file_id": fid,
        "name": name,
        "media_type": media_type,
        "size_bytes": len(content),
        # SS renders the transcript card from this entry while the bytes
        # download behind it; sha256 lets the client verify the download
        # against what was staged (SS ask, 2026-07-11).
        "sha256": hashlib.sha256(content).hexdigest(),
        "url": f"/v1/generated-files/{fid}",
        "expires_at": expires.isoformat(),
    }


async def fetch(db: aiosqlite.Connection, file_id: str, user_id: str) -> dict | None:
    """Row for a live, owned staging entry — None for missing, expired, or
    someone else's file (all indistinguishable 404s at the endpoint)."""
    row = await (await db.execute(
        "SELECT * FROM generated_files WHERE id = ? AND user_id = ? AND expires_at > ?",
        (file_id, user_id, _now().isoformat()),
    )).fetchone()
    return dict(row) if row else None


async def purge_expired(db: aiosqlite.Connection) -> int:
    """Delete expired rows and their bytes. Called at startup and hourly."""
    now = _now().isoformat()
    rows = await (await db.execute(
        "SELECT id, storage_path FROM generated_files WHERE expires_at <= ?",
        (now,),
    )).fetchall()
    # Unlink only a path NOTHING ELSE still points at. `stage()` gives every
    # file id its own path (STAGING_DIR / fid), so today nothing can share
    # one; that invariant lives in a single function, is written down
    # nowhere, and on 2026-09-06 a test violated it by hand and lost a live
    # file's bytes to an expired row's purge. This makes the invariant a
    # check instead, so a future re-stage, copy or restore that reuses a
    # path cannot delete a file somebody is still entitled to fetch.
    for r in rows:
        others = await (await db.execute(
            "SELECT COUNT(*) AS n FROM generated_files "
            "WHERE storage_path = ? AND id != ? AND expires_at > ?",
            (r["storage_path"], r["id"], now),
        )).fetchone()
        if others and int(others["n"]):
            logger.info(
                "generated_files purge: keeping bytes at %s, %d live row(s) still reference it",
                r["storage_path"], int(others["n"]))
            continue
        try:
            Path(r["storage_path"]).unlink(missing_ok=True)
        except OSError as e:
            logger.warning("generated_files purge: could not delete %s: %s", r["storage_path"], e)
    if rows:
        await db.execute(
            f"DELETE FROM generated_files WHERE id IN ({','.join('?' * len(rows))})",
            [r["id"] for r in rows],
        )
        await db.commit()
        logger.info("generated_files: purged %d expired artifact(s)", len(rows))
    return len(rows)


async def extend_expiry(db: aiosqlite.Connection, file_ids: list[str], expires_at: str) -> int:
    """Move staged files onto their generation's clock (7 days for done)."""
    if not file_ids:
        return 0
    cur = await db.execute(
        f"UPDATE generated_files SET expires_at = ? WHERE id IN ({','.join('?' * len(file_ids))})",
        [expires_at, *file_ids],
    )
    await db.commit()
    return cur.rowcount or 0


async def acked_file_ids_for_user(db: aiosqlite.Connection, user_id: str) -> list[tuple[str, str]]:
    """(file_id, acked_at) for every file of an acked generation, oldest ack first."""
    import json as _json
    try:
        rows = await (await db.execute(
            "SELECT files_json, acked_at FROM generations WHERE user_id = ? AND acked_at IS NOT NULL "
            "ORDER BY acked_at ASC", (user_id,),
        )).fetchall()
    except Exception as e:  # noqa: BLE001
        # A database without the generations table (a test's synthetic
        # schema) has nothing acked. On prod the table always exists, so
        # this is logged rather than swallowed silently.
        logger.warning("generated_files: could not read acked generations for %s: %s", user_id[:8], e)
        return []
    out = []
    for r in rows:
        for f in _json.loads(r["files_json"] or "[]"):
            if f.get("file_id"):
                out.append((f["file_id"], r["acked_at"]))
    return out


async def purge_oldest_acked_for_user(db: aiosqlite.Connection, user_id: str, needed_bytes: int) -> int:
    """Free at least `needed_bytes` by deleting this user's acked files,
    oldest ack first. Returns bytes freed. Never touches an unacked file."""
    freed = 0
    if needed_bytes <= 0:
        return 0
    for fid, _ in await acked_file_ids_for_user(db, user_id):
        row = await (await db.execute(
            "SELECT id, size_bytes, storage_path FROM generated_files WHERE id = ? AND user_id = ?",
            (fid, user_id))).fetchone()
        if not row:
            continue
        try:
            Path(row["storage_path"]).unlink(missing_ok=True)
        except OSError as e:
            logger.warning("generated_files: could not delete %s: %s", row["storage_path"], e)
        await db.execute("DELETE FROM generated_files WHERE id = ?", (row["id"],))
        freed += int(row["size_bytes"] or 0)
        if freed >= needed_bytes:
            break
    await db.commit()
    if freed:
        logger.info("generated_files: freed %d bytes of acked files for %s", freed, user_id[:8])
    return freed
