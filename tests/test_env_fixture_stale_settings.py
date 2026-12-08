"""R6 on #1348: the autouse fixture promises every test 'starts and ends with
the same os.environ and cold caches'. It clears the caches only when env
differs at ITS teardown, which runs after monkeypatch has already restored
env. So a Settings built from monkeypatched env stays cached."""
from app.config import get_settings


def test_a_sets_env_through_monkeypatch_and_reads_settings(monkeypatch):
    monkeypatch.setenv("CZ_CQ_RECALL_TIMEOUT_MS", "4321")
    get_settings.cache_clear()
    assert get_settings().cq_recall_timeout_ms == 4321


def test_b_next_test_must_not_see_test_a_settings():
    assert get_settings().cq_recall_timeout_ms != 4321, "stale Settings from the previous test"
