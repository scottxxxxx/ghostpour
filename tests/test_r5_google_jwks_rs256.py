"""R5 on #1328: an UNSIGNED token with a made-up `kid` makes PyJWKClient
refetch Google's JWKS with a synchronous urllib call, on the event loop,
once per request, before any signature is checked."""
import copy
import threading
import time

import jwt
import pytest

from app.routers import config as config_router
from app.services import google_auth

from cryptography.hazmat.primitives.asymmetric import rsa
import json as _json
from jwt.algorithms import RSAAlgorithm
_k = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
_jwk = _json.loads(RSAAlgorithm.to_jwk(_k)); _jwk.update(kid="google-real", use="sig", alg="RS256")
JWKS = _json.dumps({"keys": [_jwk]}).encode()
_ATT = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CLIENT = "1234-abc.apps.googleusercontent.com"


@pytest.fixture
def google_on_real_client(monkeypatch):
    real = config_router.load_apps

    def patched(force=False):
        reg = copy.deepcopy(real())
        reg["apps"]["n400"]["sign_in"] = {"google": {"client_ids": [CLIENT]}}
        return reg
    monkeypatch.setattr(config_router, "load_apps", patched)
    # Adapted (dev-platform): the module's cache is a JWKSCache now, and
    # setting it to None would make every token fail before the fetch path,
    # so the test would pass for the wrong reason. Reset it instead.
    google_auth._jwks.reset()


def test_random_kid_forces_a_blocking_fetch_per_request(client, google_on_real_client, monkeypatch):
    calls = []
    loop_threads = set()

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, *a): return JWKS

    def fake_urlopen(*a, **k):
        calls.append(threading.current_thread().name)
        time.sleep(0.2)          # a slow Google
        return _Resp()
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("jwt.jwks_client.urllib.request.urlopen", fake_urlopen, raising=False)
    n = 4
    for i in range(n):
        forged = jwt.encode({"sub": "x"}, _ATT, algorithm="RS256", headers={"kid": f"made-up-{i}"})
        r = client.post("/auth/google", json={"id_token": forged}, headers={"X-App-ID": "n400"})
        assert r.status_code == 401
    print("fetches:", len(calls), "threads:", set(calls))
    assert len(calls) <= 1, f"{len(calls)} synchronous JWKS fetches for {n} forged tokens"
