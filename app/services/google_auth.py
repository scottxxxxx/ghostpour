"""Google Sign-In for Android apps (2026-12-08): verify a Google ID token.

The checks are exactly the ones Google lists for a backend
(https://developers.google.com/identity/gsi/web/guides/verify-google-id-token,
read 2026-12-08):

- signed by Google, keys from https://www.googleapis.com/oauth2/v3/certs,
  through the shared JWKSCache (app/services/jwks_cache.py, QA r5): header
  gate before any fetch, at most one fetch a minute, 5 s timeout, and
  `averify_id_token` runs off the event loop;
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

import asyncio

import jwt

from app.services.jwks_cache import JWKSCache

GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")

_jwks = JWKSCache(GOOGLE_JWKS_URL)


def verify_id_token(token: str, client_ids: tuple[str, ...]) -> dict:
    """The verified claims, or jwt.InvalidTokenError. `client_ids` empty is
    refused here too, so a caller can never verify against no audience.
    Blocking when keys must be fetched: request handlers use
    `averify_id_token`."""
    if not client_ids:
        raise jwt.InvalidAudienceError("no client ids configured")
    claims = jwt.decode(
        token, _jwks.signing_key(token), algorithms=["RS256"], audience=list(client_ids),
        options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise jwt.InvalidIssuerError("issuer is not Google")
    if not claims.get("sub"):
        raise jwt.InvalidTokenError("no subject")
    return claims


async def averify_id_token(token: str, client_ids: tuple[str, ...]) -> dict:
    return await asyncio.to_thread(verify_id_token, token, client_ids)
