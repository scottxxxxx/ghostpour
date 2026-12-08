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
- a failed fetch never locks anyone out (QA r5 edges): a cached kid keeps
  being served (stale-if-error), the key age does not move, and the next
  try comes after a short backoff, not a full window, even on a cold start;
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
FAILURE_BACKOFF_SECONDS = 5
KEYS_MAX_AGE_SECONDS = 6 * 3600


class JWKSCache:
    def __init__(self, url: str, *, refetch_min_seconds: float = REFETCH_MIN_SECONDS,
                 max_age_seconds: float = KEYS_MAX_AGE_SECONDS,
                 timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
                 failure_backoff_seconds: float = FAILURE_BACKOFF_SECONDS):
        self.url = url
        self.refetch_min_seconds = refetch_min_seconds
        self.max_age_seconds = max_age_seconds
        self.timeout_seconds = timeout_seconds
        self.failure_backoff_seconds = failure_backoff_seconds
        self._lock = threading.Lock()
        self._keys: dict[str, object] = {}
        self._keys_at = 0.0          # last SUCCESSFUL fetch: the key age
        self._attempt_at = 0.0       # last attempt, successful or not
        self._last_failed = False

    def reset(self) -> None:
        with self._lock:
            self._keys, self._keys_at, self._attempt_at = {}, 0.0, 0.0
            self._last_failed = False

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
            cached = self._keys.get(kid)
            fresh = self._keys_at and now - self._keys_at < self.max_age_seconds
            if cached is not None and fresh:
                return cached
            wait = self.failure_backoff_seconds if self._last_failed else self.refetch_min_seconds
            if self._attempt_at and now - self._attempt_at < wait:
                # Too soon to fetch again. A cached key (even an old one) is
                # still the provider's key until a fetch says otherwise.
                if cached is not None:
                    return cached
                raise jwt.InvalidTokenError("unknown key id")
            self._attempt_at = now
            try:
                keys = self._fetch()
            except Exception as e:  # noqa: BLE001: any fetch failure
                self._last_failed = True
                if cached is not None:
                    return cached                      # stale-if-error
                raise jwt.InvalidTokenError(
                    f"key set unavailable: {type(e).__name__}") from None
            self._keys, self._keys_at, self._last_failed = keys, now, False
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
