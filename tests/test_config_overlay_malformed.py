"""One malformed config overlay never stops GP from booting (QA r6, MED).

Before: seed, hydrate, drift and load ran in the lifespan with no guard, and
an overlay with invalid UTF-8, a null or text `version`, or a null or numeric
root raised (config.py read_text, int(version), `"version" in data`), so a
single bad file on the data volume took every app down at the next deploy.
Now each step skips the bad file, the slug is served from the image's
bundled copy with an ERROR line naming it, and the overlay file is left
exactly as it was for ops to repair.
"""
import json
import logging

import pytest

from app.routers import config as cfg

SHAPES = [
    ("truncated_json", b'{"version": 3, "a": '),
    ("invalid_utf8", b'{"version": 3, "a": "\xff\xfe"}'),
    ("version_null", b'{"version": null, "a": 1}'),
    ("version_text", b'{"version": "v3", "a": 1}'),
    ("version_bool", b'{"version": true, "a": 1}'),
    ("root_null", b'null'),
    ("root_number", b'42'),
    ("root_list", b'[1, 2]'),
    ("empty_file", b''),
    ("torn_utf8_write", '{"version": 3, "a": "会議の要約'.encode()[:-1]),
]


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    b, o = tmp_path / "bundle", tmp_path / "overlay"
    b.mkdir(); o.mkdir()
    monkeypatch.setattr(cfg, "_BUNDLED_DIR", b)
    monkeypatch.setattr(cfg, "CONFIG_DIR", o)
    (b / "good.json").write_text(json.dumps({"version": 3, "a": 1, "new": 2}))
    (o / "good.json").write_text(json.dumps({"version": 3, "a": 1}))
    return b, o


def _boot():
    cfg.seed_remote_configs()
    cfg.hydrate_overlay_additions()
    cfg.split_drift(cfg.detect_overlay_drift())
    return cfg.load_remote_configs()


@pytest.mark.parametrize("label,overlay", SHAPES, ids=[s[0] for s in SHAPES])
def test_a_bad_overlay_is_skipped_loudly_and_the_bundle_is_served(dirs, label, overlay, caplog):
    b, o = dirs
    (b / "bad.json").write_text(json.dumps({"version": 3, "a": 1, "added": True}))
    (o / "bad.json").write_bytes(overlay)
    with caplog.at_level(logging.ERROR, logger=cfg.logger.name):
        loaded = _boot()
    assert loaded["good"] == {"version": 4, "a": 1, "new": 2}, label   # good slugs unaffected
    assert loaded["bad"] == {"version": 3, "a": 1, "added": True}, label  # the bundle, not nothing
    assert any("config_overlay_malformed slug=bad" in r.getMessage()
               and "serving_bundle" in r.getMessage() for r in caplog.records), label
    assert (o / "bad.json").read_bytes() == overlay, "the bad overlay must be left for ops, untouched"


def test_a_bad_overlay_with_no_bundled_copy_is_skipped_not_fatal(dirs, caplog):
    _, o = dirs
    (o / "orphan.json").write_bytes(b'{"version": null}')
    with caplog.at_level(logging.ERROR, logger=cfg.logger.name):
        loaded = _boot()
    assert "orphan" not in loaded and loaded["good"]["new"] == 2
    assert any("config_overlay_malformed slug=orphan" in r.getMessage() for r in caplog.records)


def test_good_overlays_load_exactly_as_before(dirs):
    _, o = dirs
    (o / "nested").mkdir()
    (o / "nested" / "x.json").write_text(json.dumps({"version": 7, "k": [1, {"z": "会議"}]}))
    loaded = _boot()
    assert loaded["nested/x"] == {"version": 7, "k": [1, {"z": "会議"}]}


def test_a_malformed_intentional_overrides_sidecar_is_ignored(dirs):
    _, o = dirs
    (o / "_intentional_overrides.json").write_bytes(b'{"good": ["/a"], "x": "\xff"}')
    assert cfg.intentional_overrides() == {}


@pytest.mark.parametrize("label,overlay", [SHAPES[1], SHAPES[2], SHAPES[6]],
                         ids=["invalid_utf8", "version_null", "root_number"])
def test_the_app_boots_with_a_bad_overlay(app_env, tmp_path, monkeypatch, label, overlay):
    """Through the real lifespan, the shapes that used to raise at boot."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.routers import config as cfg_mod
    o = tmp_path / "live-overlay"
    o.mkdir()
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", o)
    bundled = next(p for p in sorted(cfg_mod._BUNDLED_DIR.glob("*.json")) if not p.name.startswith("_"))
    (o / bundled.name).write_bytes(overlay)
    with TestClient(app) as c:
        served = c.app.state.remote_configs[bundled.stem]
        assert served == json.loads(bundled.read_text()), label


def test_the_boot_guard_keeps_going_if_a_config_step_still_raises(app_env, monkeypatch, caplog):
    """The second line of defence in main.py: an unforeseen exception in a
    config step is logged and boot still serves the configs that load."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.routers import config as cfg_mod

    def unforeseen():
        raise RuntimeError("a shape nobody listed")
    monkeypatch.setattr(cfg_mod, "hydrate_overlay_additions", unforeseen)
    with caplog.at_level(logging.ERROR, logger="app.main"):
        with TestClient(app) as c:
            assert c.app.state.remote_configs, "boot went on but served no configs"
    assert any("config_boot_failed" in r.getMessage() for r in caplog.records)


def test_an_overlay_missing_its_version_is_not_hydrated_into_serving(dirs, caplog):
    """QA on #1352: hydrate used to rewrite a version-less overlay to
    version 1, and that rewritten overlay then served instead of the bundle."""
    b, o = dirs
    (b / "nover.json").write_text(json.dumps({"version": 3, "a": 1, "added": True}))
    raw = json.dumps({"a": 1}).encode()
    (o / "nover.json").write_bytes(raw)
    with caplog.at_level(logging.ERROR, logger=cfg.logger.name):
        loaded = _boot()
    assert (o / "nover.json").read_bytes() == raw, "hydrate rewrote the bad overlay"
    assert loaded["nover"] == {"version": 3, "a": 1, "added": True}
    assert any("config_overlay_malformed slug=nover" in r.getMessage() for r in caplog.records)
