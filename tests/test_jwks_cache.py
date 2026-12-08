"""Bounded JWKS fetching for Sign in with Apple (QA r5, 2026-12-08).

Forged tokens must not make GP fetch keys on the event loop. Every fetch is
mocked at urllib.request.urlopen; nothing leaves the test."""
import asyncio
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from app.services import jwks_cache

BUNDLE = "com.test.app"          # conftest's CZ_APPLE_BUNDLE_ID
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = json.loads(RSAAlgorithm.to_jwk(_KEY.public_key()))
_JWK.update(kid="apple-real", use="sig", alg="RS256")
JWKS = json.dumps({"keys": [_JWK]}).encode()


class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, *a):
        return JWKS


@pytest.fixture
def fetches(monkeypatch):
    """Every key fetch, with whether it ran on a thread with a running loop."""
    seen = []

    def fake_urlopen(url, timeout=None, **k):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        seen.append({"url": url, "timeout": timeout, "on_loop": on_loop})
        return _Resp()
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return seen


@pytest.fixture
def fresh_cache(client):
    client.app.state.apple_verifier._jwks.reset()
    return client.app.state.apple_verifier._jwks


def _apple_token(kid="apple-real", key=_KEY, **over):
    now = int(time.time())
    claims = {"iss": "https://appleid.apple.com", "aud": BUNDLE, "sub": "001234.abcd.0001",
              "email": "x@privaterelay.appleid.com", "iat": now, "exp": now + 600}
    claims.update(over)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def test_forged_hs256_tokens_never_fetch(client, fresh_cache, fetches):
    for i in range(4):
        forged = jwt.encode({"sub": "x"}, "k", algorithm="HS256", headers={"kid": f"made-up-{i}"})
        assert client.post("/auth/apple", json={"identity_token": forged}).status_code == 401
    assert fetches == []


def test_four_unknown_kids_fetch_once_and_never_on_the_loop(client, fresh_cache, fetches):
    for i in range(4):
        r = client.post("/auth/apple", json={"identity_token": _apple_token(kid=f"made-up-{i}")})
        assert r.status_code == 401
    assert len(fetches) == 1
    assert fetches[0]["on_loop"] is False
    assert fetches[0]["timeout"] == jwks_cache.FETCH_TIMEOUT_SECONDS


def test_a_valid_apple_token_gives_the_same_claims_as_before(client, fresh_cache, fetches):
    """The old path (PyJWKClient + jwt.decode) and the new one agree exactly."""
    tok = _apple_token()
    new = client.app.state.apple_verifier.verify_identity_token(tok)
    from jwt import PyJWKClient
    old_key = PyJWKClient("https://appleid.apple.com/auth/keys").get_signing_key_from_jwt(tok)
    old = jwt.decode(tok, old_key.key, algorithms=["RS256"], audience=BUNDLE,
                     issuer="https://appleid.apple.com")
    assert json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True)
    r = client.post("/auth/apple", json={"identity_token": tok})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["email"] == "x@privaterelay.appleid.com"


def test_a_known_kid_is_served_from_cache(client, fresh_cache, fetches):
    for _ in range(3):
        assert client.post("/auth/apple", json={"identity_token": _apple_token()}).status_code == 200
    assert len(fetches) == 1


def test_an_unknown_kid_refetches_only_after_the_window(fetches, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(jwks_cache.time, "monotonic", lambda: now[0])
    cache = jwks_cache.JWKSCache("https://example.test/keys")
    for _ in range(3):
        with pytest.raises(jwt.InvalidTokenError):
            cache.key_for("rotated-in")
    assert len(fetches) == 1
    now[0] += jwks_cache.REFETCH_MIN_SECONDS + 1
    with pytest.raises(jwt.InvalidTokenError):
        cache.key_for("rotated-in")
    assert len(fetches) == 2


def test_a_wrong_audience_or_signature_is_still_refused(client, fresh_cache, fetches):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert client.post("/auth/apple", json={"identity_token": _apple_token(aud="com.evil")}
                       ).status_code == 401
    assert client.post("/auth/apple", json={"identity_token": _apple_token(key=other)}
                       ).status_code == 401


def test_a_failed_fetch_retries_after_the_backoff_not_the_window(monkeypatch):
    """QA r5 edges: a cold-start failure must not lock sign-in out for 60 s,
    and a failure must not make old keys look fresh."""
    now = [1000.0]
    monkeypatch.setattr(jwks_cache.time, "monotonic", lambda: now[0])
    fail = [True]
    calls = []

    def fetch():
        calls.append(now[0])
        if fail[0]:
            raise TimeoutError("slow")
        return {"k1": object()}
    cache = jwks_cache.JWKSCache("https://example.test/keys")
    cache._fetch = fetch
    with pytest.raises(jwt.InvalidTokenError):
        cache.key_for("k1")
    now[0] += 1
    with pytest.raises(jwt.InvalidTokenError):      # inside the backoff: no fetch
        cache.key_for("k1")
    assert len(calls) == 1
    fail[0] = False
    now[0] += jwks_cache.FAILURE_BACKOFF_SECONDS
    assert cache.key_for("k1") is not None and len(calls) == 2
    # Old keys plus a failing refetch: served, and the age does not move.
    now[0] += jwks_cache.KEYS_MAX_AGE_SECONDS + 1
    fail[0] = True
    assert cache.key_for("k1") is not None and len(calls) == 3
    now[0] += jwks_cache.FAILURE_BACKOFF_SECONDS
    assert cache.key_for("k1") is not None and len(calls) == 4   # still stale: tries again
