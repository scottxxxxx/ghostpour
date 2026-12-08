"""A JWKS cache an unauthenticated caller cannot turn into a stall
(QA r5, 2026-12-08). Shared by Sign in with Apple and Google Sign-In.

PyJWKClient refetches the key set on every unknown `kid`, synchronously,
before any signature is checked. Called from a request handler, a stream of
forged tokens with made-up kids meant one blocking fetch per request on the
event loop. Here:

- the header is checked first: RS256 with a kid, or refused with no fetch;
- keys are cached; a fetch happens at most once per `refetch_min_seconds`
  whatever kids arrive, and an unknown kid inside that window is refused
  without fetching;
- the fetch has a short timeout;
- callers verify through `asyncio.to_thread`, so even a permitted fetch
  never runs on the loop.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request

import jwt

FETCH_TIMEOUT_SECONDS = 5
REFETCH_MIN_SECONDS = 60
KEYS_MAX_AGE_SECONDS = 6 * 3600


class JWKSCache:
    def __init__(self, url: str, *, refetch_min_seconds: float = REFETCH_MIN_SECONDS,
                 max_age_seconds: float = KEYS_MAX_AGE_SECONDS,
                 timeout_seconds: float = FETCH_TIMEOUT_SECONDS):
        self.url = url
        self.refetch_min_seconds = refetch_min_seconds
        self.max_age_seconds = max_age_seconds
        self.timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._keys: dict[str, object] = {}
        self._fetched_at = 0.0

    def reset(self) -> None:
        with self._lock:
            self._keys, self._fetched_at = {}, 0.0

    def _fetch(self) -> dict[str, object]:
        with urllib.request.urlopen(self.url, timeout=self.timeout_seconds) as resp:
            data = json.loads(resp.read())
        out = {}
        for jwk in data.get("keys") or []:
            if isinstance(jwk, dict) and jwk.get("kid") and jwk.get("kty") == "RSA":
                out[jwk["kid"]] = jwt.PyJWK(jwk, algorithm="RS256").key
        return out

    def key_for(self, kid: str):
        with self._lock:
            now = time.monotonic()
            fresh = self._fetched_at and now - self._fetched_at < self.max_age_seconds
            if kid in self._keys and fresh:
                return self._keys[kid]
            if self._fetched_at and now - self._fetched_at < self.refetch_min_seconds:
                raise jwt.InvalidTokenError("unknown key id")
            self._fetched_at = now          # set first: a failed fetch also waits
            self._keys = self._fetch()
            if kid not in self._keys:
                raise jwt.InvalidTokenError("unknown key id")
            return self._keys[kid]

    def signing_key(self, token: str):
        """The key for this token's kid, refusing anything that is not
        RS256 with a kid before any fetch."""
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
            raise jwt.InvalidTokenError("not an RS256 token with a key id")
        return self.key_for(kid)
