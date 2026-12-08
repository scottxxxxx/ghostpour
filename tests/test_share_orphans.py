"""Share sidecars go with their share, and the leftovers can be counted.

QA round 4: a share's derived files (page audio `<archive>.audio{n}.m4a`,
unfurl card `<archive>.card.v{N}.png`) outlived revoke and account deletion.
`sidecars_of` / `remove_share_files` are the one place that finds them, and
`find_orphan_sidecars` counts the ones already orphaned, read only unless
asked to delete.
"""

from pathlib import Path

from app.services.meeting_shares import remove_share_files, sidecars_of
from app.services.share_orphans import find_orphan_sidecars, main


def _share_files(d: Path, share_id: str, archive: bool = True) -> list[Path]:
    names = [f"{share_id}.bin.audio0.m4a", f"{share_id}.bin.audio1.m4a",
             f"{share_id}.bin.card.v8.png", f"{share_id}.bin.audio2.m4a.part"]
    if archive:
        (d / f"{share_id}.bin").write_bytes(b"zip")
    for n in names:
        (d / n).write_bytes(b"12345")
    return [d / n for n in names]


def test_sidecars_of_finds_every_derived_file_and_nothing_else(tmp_path):
    mine = _share_files(tmp_path, "ab12")
    _share_files(tmp_path, "ab123")                    # a share whose id extends this one
    (tmp_path / "ab12.binx").write_bytes(b"")          # not `<archive>.`
    assert sorted(sidecars_of(str(tmp_path / "ab12.bin"))) == sorted(mine)
    assert sidecars_of("") == []


def test_remove_share_files_takes_the_archive_and_every_sidecar(tmp_path):
    side = _share_files(tmp_path, "cd34")
    other = _share_files(tmp_path, "cd345")
    n = remove_share_files(str(tmp_path / "cd34.bin"))
    assert n == 5
    assert not (tmp_path / "cd34.bin").exists()
    assert [p for p in side if p.exists()] == []
    assert all(p.exists() for p in other), "another share's files were touched"


def test_orphan_count_is_read_only_by_default(tmp_path):
    orphans = _share_files(tmp_path, "ef56", archive=False)
    live = _share_files(tmp_path, "aa99")               # archive present: not orphans
    (tmp_path / "notes.txt").write_text("unrelated")

    r = find_orphan_sidecars(tmp_path)
    assert r["count"] == 4 and r["bytes"] == 20 and r["deleted"] == 0
    assert sorted(r["files"]) == sorted(p.name for p in orphans)
    assert all(p.exists() for p in orphans + live), "a dry run deleted something"

    r = find_orphan_sidecars(tmp_path, delete=True)
    assert r["deleted"] == 4
    assert not any(p.exists() for p in orphans)
    assert all(p.exists() for p in live) and (tmp_path / "notes.txt").exists()


def test_the_cli_defaults_to_a_dry_run(tmp_path, capsys):
    orphans = _share_files(tmp_path, "0f0f", archive=False)
    assert main(["--dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "orphans=4" in out and "mode=dry-run" in out and "deleted=0" in out
    assert all(p.exists() for p in orphans)


def test_a_missing_share_dir_counts_zero(tmp_path):
    assert find_orphan_sidecars(tmp_path / "nope")["count"] == 0


def test_nothing_runs_the_orphan_sweep_on_its_own():
    """Deleting on deploy is ruled out: only a person runs this module."""
    import re
    root = Path(__file__).resolve().parents[1] / "app"
    call = re.compile(r"share_orphans import|import share_orphans|find_orphan_sidecars\(")
    hits = [str(p.relative_to(root)) for p in root.rglob("*.py")
            if p.name != "share_orphans.py" and call.search(p.read_text())]
    assert hits == [], hits
