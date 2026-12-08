"""Orphaned meeting share sidecars: count them, and remove them only on ask.

Before 2026-12-08 two roads left a share's derived files on disk after the
share was gone (QA round 4): revoke() unlinked the archive and blanked
storage_path before purge could glob beside it, and account deletion
unlinked only the archive. The page player's audio (`<id>.bin.audio{n}.m4a`)
and the unfurl card (`<id>.bin.card.v{N}.png`) stayed behind, with no row
left that could ever find them.

An orphan here is a file named `<id>.bin.<suffix>` in the share directory
whose `<id>.bin` archive no longer exists. Every live share keeps its
archive until it is revoked, purged or deleted, so a sidecar without one
belongs to no share.

Nothing calls this on startup or deploy. Count first, read only:

    python -m app.services.share_orphans            # dry run: count and bytes
    python -m app.services.share_orphans --delete   # remove what it counted
"""

import argparse
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

_SIDECAR = re.compile(r"^(?P<base>[0-9a-f]+\.bin)\.(?P<suffix>.+)$")


def find_orphan_sidecars(share_dir: Path | None = None, *, delete: bool = False) -> dict:
    """Sidecars whose archive is gone. Read only unless `delete` is True.

    Returns {"files": [names], "count": n, "bytes": total, "deleted": k}.
    """
    if share_dir is None:
        from app.services.meeting_shares import SHARE_DIR
        share_dir = SHARE_DIR
    share_dir = Path(share_dir)
    out = {"dir": str(share_dir), "files": [], "count": 0, "bytes": 0, "deleted": 0}
    if not share_dir.is_dir():
        return out
    for path in sorted(share_dir.iterdir()):
        m = _SIDECAR.match(path.name)
        if not m or not path.is_file() or (share_dir / m.group("base")).exists():
            continue
        out["files"].append(path.name)
        out["count"] += 1
        try:
            out["bytes"] += path.stat().st_size
        except OSError:
            pass
        if delete:
            try:
                path.unlink(missing_ok=True)
                out["deleted"] += 1
            except OSError as e:
                logger.warning("share_orphans: could not delete %s: %s", path, e)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dir", default=None, help="share directory (default: SHARE_DIR)")
    ap.add_argument("--delete", action="store_true",
                    help="remove the orphans found (default: count only)")
    args = ap.parse_args(argv)
    r = find_orphan_sidecars(Path(args.dir) if args.dir else None, delete=args.delete)
    print(f"dir={r['dir']} orphans={r['count']} bytes={r['bytes']} deleted={r['deleted']}"
          f" mode={'delete' if args.delete else 'dry-run'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
