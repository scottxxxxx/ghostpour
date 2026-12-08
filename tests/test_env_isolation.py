"""Tests cannot leak environment into each other (QA, 2026-12-08).

Run after a known leaker in the same process (the order inside this file is
fixed): the first test makes get_settings() write every Secret Manager
mapped var into os.environ, exactly as test_settings_sm_fallback's
test_env_value_wins_over_sm did; the second asserts none of them survived.
"""

import os
from unittest.mock import patch

from app.config import _SECRET_MANAGER_MAPPINGS, get_settings

_UNSET_AT_START = {k for k in _SECRET_MANAGER_MAPPINGS if not os.environ.get(k)}


def test_1_a_test_that_fills_every_secret_into_the_environment():
    get_settings.cache_clear()
    with patch("app.secrets.get_secret", return_value="leaked-value"):
        get_settings()
    filled = {k for k in _UNSET_AT_START if os.environ.get(k) == "leaked-value"}
    assert filled, "the leaker must actually write env, or the next test proves nothing"


def test_2_the_next_test_sees_none_of_it():
    leaked = sorted(k for k in _UNSET_AT_START if os.environ.get(k))
    assert leaked == [], f"{len(leaked)} env vars leaked from the previous test: {leaked}"
    assert get_settings().anthropic_api_key != "leaked-value"
