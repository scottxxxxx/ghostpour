"""Idle tips by build (Scott, 2026-12-02).

1.20 added the three pills under the orb, cue cards, Fix a Word and Names and
Words. Tips naming them go only to builds that have them: SS read the commits,
Names and Words (the latest of the four) landed at 2622 and 1.19 shipped as
2258, so `build-lte-2621/shouldersurf/idle-tips*` holds the list without them.

The pinned file's version stays BELOW the full one in every locale, so a phone
that updates from 1.19 to 1.20 sees a newer version and refetches the full
list instead of answering "not changed" with the short one cached.
"""
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "config" / "remote"
PIN = ROOT / "build-lte-2621" / "shouldersurf"
LOCALES = ["", ".es", ".fr", ".ja", ".pt"]
START = {"": "Tap the orb to start recording", ".es": "Toca el orbe para empezar a grabar",
         ".fr": "Touchez l'orbe pour lancer l'enregistrement", ".ja": "オーブをタップして録音を開始",
         ".pt": "Toque no orbe para começar a gravar"}
# One 1.20-only feature named per locale, as the screen labels it.
ONLY_120 = {"": "Fix a Word", ".es": "Corregir una palabra", ".fr": "Corriger un mot",
            ".ja": "単語を修正", ".pt": "Corrigir uma palavra"}


def _load(p: Path) -> dict:
    return json.loads(p.read_text())


@pytest.mark.parametrize("loc", LOCALES)
def test_pinned_list_is_older_and_names_no_120_feature(loc):
    full = _load(ROOT / f"idle-tips{loc}.json")
    short = _load(PIN / f"idle-tips{loc}.json")
    assert short["version"] < full["version"]
    assert not any(ONLY_120[loc] in t for t in short["tips"])
    assert any(ONLY_120[loc] in t for t in full["tips"])


@pytest.mark.parametrize("loc", LOCALES)
def test_start_tip_repeats_every_fifth_line(loc):
    for p in (ROOT / f"idle-tips{loc}.json", PIN / f"idle-tips{loc}.json"):
        tips = _load(p)["tips"]
        at = [i for i, t in enumerate(tips) if t == START[loc]]
        assert at and at[0] == 1 and all(b - a == 5 for a, b in zip(at, at[1:])), (p, at)
        assert len(tips) - 1 - at[-1] < 5


@pytest.mark.parametrize("loc", LOCALES)
def test_no_dash_punctuation(loc):
    for p in (ROOT / f"idle-tips{loc}.json", PIN / f"idle-tips{loc}.json"):
        for t in _load(p)["tips"]:
            assert "—" not in t and "–" not in t and " - " not in t, t


@pytest.mark.parametrize("build,short", [("2258", True), ("2621", True),
                                         ("2622", False), ("2680", False)])
def test_served_by_build(client, build, short):
    from app.routers.config import load_remote_configs
    import shutil
    from app.routers.config import CONFIG_DIR
    dst = CONFIG_DIR / "build-lte-2621" / "shouldersurf"
    dst.mkdir(parents=True, exist_ok=True)
    for f in PIN.glob("*.json"):
        shutil.copy(f, dst / f.name)
    shutil.copy(ROOT / "idle-tips.json", CONFIG_DIR / "idle-tips.json")
    client.app.state.remote_configs = load_remote_configs()
    r = client.get("/v1/config/idle-tips",
                   headers={"X-App-ID": "shouldersurf", "X-App-Build": build})
    tips = r.json()["tips"]
    assert (not any("Fix a Word" in t for t in tips)) is short
    if not short:
        assert r.headers["x-config-resolved"] == "idle-tips"
    # Timing rides on the served copy too, whichever file answered.
    assert r.json()["displayDuration"] == 15


@pytest.mark.parametrize("loc", LOCALES)
def test_tips_stay_up_long_enough_to_read(loc):
    """Scott, 2026-12-03: tips changed before he could read them. The app
    reads initialDelay, displayDuration and pauseDuration from this file and
    falls back to 8, 10 and 6 s when they are absent, which they always were.
    Each tip now stays up 15 s; every file states all three so no phone falls
    back to the built-in numbers."""
    for p in (ROOT / f"idle-tips{loc}.json", PIN / f"idle-tips{loc}.json"):
        d = _load(p)
        assert d["displayDuration"] == 15 and d["pauseDuration"] == 6 and d["initialDelay"] == 8, p
        assert all(isinstance(d[k], (int, float)) for k in ("initialDelay", "displayDuration", "pauseDuration"))
