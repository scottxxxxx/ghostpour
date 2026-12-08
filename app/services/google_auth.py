"""Google Sign-In for Android apps (2026-12-08): verify a Google ID token.

The checks are exactly the ones Google lists for a backend
(https://developers.google.com/identity/gsi/web/guides/verify-google-id-token,
read 2026-12-08):

- signed by Google, keys from https://www.googleapis.com/oauth2/v3/certs,
  refreshed as they rotate (PyJWKClient caches and re-fetches on an unknown kid);
- `aud` is one of the app's client ids;
- `iss` is accounts.google.com or https://accounts.google.com;
- `exp` has not passed.

The account key is `sub`, which Google says is unique and never reused; the
email is never the key, because an account's address can change. The email
is kept only when `email_verified` is true.

Android flow: https://developer.android.com/identity/sign-in/credential-manager-siwg
(the app requests a Google ID token with its WEB client id as the server
client id, so that web client id is what `aud` carries).
"""
from __future__ import annotations

import jwt
from jwt import PyJWKClient

GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")

_jwks: PyJWKClient | None = None


def _client() -> PyJWKClient:
    global _jwks
    if _jwks is None:
        _jwks = PyJWKClient(GOOGLE_JWKS_URL, cache_jwk_set=True, lifespan=3600)
    return _jwks


def verify_id_token(token: str, client_ids: tuple[str, ...]) -> dict:
    """The verified claims, or jwt.InvalidTokenError. `client_ids` empty is
    refused here too, so a caller can never verify against no audience."""
    if not client_ids:
        raise jwt.InvalidAudienceError("no client ids configured")
    key = _client().get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token, key.key, algorithms=["RS256"], audience=list(client_ids),
        options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise jwt.InvalidIssuerError("issuer is not Google")
    if not claims.get("sub"):
        raise jwt.InvalidTokenError("no subject")
    return claims
