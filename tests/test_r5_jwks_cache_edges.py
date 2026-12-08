"""R5 on #1332: JWKSCache behaviours that decide whether real Apple sign-ins
get locked out. Fake clock and fake fetch; no network."""
import pytest
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from app.services import jwks_cache
from app.services.jwks_cache import JWKSCache

K1 = rsa.generate_private_key(public_exponent=65537, key_size=2048)
K2 = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _tok(kid, key):
    return jwt.encode({"sub": "s"}, key, algorithm="RS256", headers={"kid": kid})


class World:
    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.keys = {"k1": K1.public_key()}
        self.fail = False
        self.fetches = 0
        monkeypatch.setattr(jwks_cache.time, "monotonic", lambda: self.now)

    def fetch(self):
        self.fetches += 1
        if self.fail:
            raise TimeoutError("apple slow")
        return dict(self.keys)


@pytest.fixture
def w(monkeypatch):
    world = World(monkeypatch)
    return world


def _cache(w):
    c = JWKSCache("https://example.invalid/keys")
    c._fetch = w.fetch
    return c


def test_rotation_new_kid_after_window_fetches_and_succeeds(w):
    c = _cache(w)
    assert c.signing_key(_tok("k1", K1)) is not None
    w.now += 61
    w.keys["k2"] = K2.public_key()
    assert c.signing_key(_tok("k2", K2)) is not None and w.fetches == 2


def test_rotation_new_kid_inside_window_is_refused_for_up_to_60s(w):
    """Apple starts signing with k2 seconds after a fetch that did not have it."""
    c = _cache(w)
    c.signing_key(_tok("k1", K1))
    w.keys["k2"] = K2.public_key()
    w.now += 30
    with pytest.raises(jwt.InvalidTokenError):
        c.signing_key(_tok("k2", K2))
    w.now += 31
    assert c.signing_key(_tok("k2", K2)) is not None


def test_stale_keys_and_a_failed_refetch_keep_serving_the_cached_key(w):
    c = _cache(w)
    c.signing_key(_tok("k1", K1))
    w.now += 6 * 3600 + 1
    w.fail = True
    # stale-if-error: Apple's endpoint is down, k1 is still Apple's key
    assert c.signing_key(_tok("k1", K1)) is not None


def test_cold_start_fetch_failure_locks_everyone_out_for_the_window(w):
    c = _cache(w)
    w.fail = True
    with pytest.raises(Exception):
        c.signing_key(_tok("k1", K1))
    w.fail = False
    w.now += 5                     # Apple recovered 5 s later
    c.signing_key(_tok("k1", K1))  # a real sign-in: refused until 60 s pass?


def test_a_dropped_key_stops_working_within_max_age(w):
    c = _cache(w)
    c.signing_key(_tok("k1", K1))
    del w.keys["k1"]
    w.keys["k2"] = K2.public_key()
    w.now += 6 * 3600 + 1
    with pytest.raises(jwt.InvalidTokenError):
        c.signing_key(_tok("k1", K1))
