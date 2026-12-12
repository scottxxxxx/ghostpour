"""Pro meeting reports run on Sonnet 5 with thinking off (Scott, 2026-12-11,
after an 8-call A/B on four real reports: about twice as fast, about 25%
cheaper, accuracy even). Plus and free stay on Haiku. Request side, at the
route: the model and thinking setting the provider router actually receives."""
from __future__ import annotations

from tests.test_report_language_on_generate import _post, _seed, _wire


def test_a_pro_report_goes_to_sonnet_5_with_thinking_off(client, pro_user, tmp_db_path, monkeypatch):
    calls = _wire(monkeypatch)
    r = _post(client, pro_user, _seed(tmp_db_path, pro_user["user_id"]))
    assert r.status_code == 200, r.text
    assert calls[-1].model == "claude-sonnet-5"
    assert calls[-1].thinking == "disabled"


def test_a_plus_report_stays_on_haiku(client, plus_user, tmp_db_path, monkeypatch):
    calls = _wire(monkeypatch)
    r = _post(client, plus_user, _seed(tmp_db_path, plus_user["user_id"]))
    assert r.status_code == 200, r.text
    assert calls[-1].model.startswith("claude-haiku-4-5")
