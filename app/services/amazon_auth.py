"""Login with Amazon for Fire TV apps (2026-12-08): verify an LWA access token.

Following Amazon's backend guide
(https://developer.amazon.com/docs/login-with-amazon/obtain-customer-profile.html,
read 2026-12-08):

1. Verify the token at https://api.amazon.com/auth/o2/tokeninfo and refuse
   it unless `aud` is this app's client id ("the access token does not
   belong to us" otherwise). Amazon's samples pass the token URL-encoded as
   the `access_token` query parameter.
2. Read the customer at https://api.amazon.com/user/profile with the token
   as a bearer header, which returns `user_id` (and `email`, `name` when the
   app asked for the `profile` scope).

The account key is the profile's `user_id`. When tokeninfo also names a
user_id they must agree. An expired, revoked or malformed token is a 400
`invalid_token` from Amazon, and is refused here.

No keys are fetched, so there is no JWKS to bound; the two calls are async,
with a short timeout, and never on a thread that holds the loop.

The tokeninfo URL carries the access token. app/log_hygiene.py redacts
`access_token=` app-wide once it is on main; until then `_QuietTokenInfo`
drops httpx's request line for that one URL so the token never reaches a
log, whichever lands first.
"""
from __future__ import annotations

import logging

import httpx

TOKENINFO_URL = "https://api.amazon.com/auth/o2/tokeninfo"
PROFILE_URL = "https://api.amazon.com/user/profile"
TIMEOUT_SECONDS = 5.0

# Tests swap this for an httpx.MockTransport.
_TRANSPORT: httpx.AsyncBaseTransport | None = None


class AmazonTokenError(Exception):
    """The token was refused, with a short reason that never holds the token."""


class _QuietTokenInfo(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            return "/auth/o2/tokeninfo" not in record.getMessage()
        except Exception:  # noqa: BLE001
            return True


_quiet = _QuietTokenInfo()
for _name in ("httpx", "httpcore"):
    _lg = logging.getLogger(_name)
    if not any(isinstance(f, _QuietTokenInfo) for f in _lg.filters):
        _lg.addFilter(_quiet)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT_SECONDS, transport=_TRANSPORT)


def _json_or_error(resp: httpx.Response, what: str):
    """The body as JSON, or AmazonTokenError. A 200 that is not JSON (a proxy
    page, a truncated body) is a failed check, so the caller answers 401
    rather than 500. The body itself never goes in the message: tokeninfo's
    URL, which a proxy page may echo, carries the token."""
    if not resp.content:
        return {}
    try:
        return resp.json()
    except ValueError:
        raise AmazonTokenError(f"{what} answered with a body that is not JSON") from None


async def verify_access_token(token: str, client_ids: tuple[str, ...]) -> dict:
    """{"user_id", "email", "name"} for a token issued to one of
    `client_ids`, or AmazonTokenError."""
    if not client_ids:
        raise AmazonTokenError("no client ids configured")
    if not token or not isinstance(token, str):
        raise AmazonTokenError("no token")
    async with _client() as http:
        try:
            info = await http.get(TOKENINFO_URL, params={"access_token": token})
        except httpx.HTTPError as e:
            raise AmazonTokenError(f"tokeninfo unreachable: {type(e).__name__}") from None
        if info.status_code != 200:
            raise AmazonTokenError(f"tokeninfo {info.status_code}")
        data = _json_or_error(info, "tokeninfo")
        if not isinstance(data, dict) or data.get("aud") not in client_ids:
            raise AmazonTokenError("token was not issued to this app")
        try:
            prof = await http.get(PROFILE_URL, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as e:
            raise AmazonTokenError(f"profile unreachable: {type(e).__name__}") from None
        if prof.status_code != 200:
            raise AmazonTokenError(f"profile {prof.status_code}")
        p = _json_or_error(prof, "profile")
    user_id = p.get("user_id") if isinstance(p, dict) else None
    if not isinstance(user_id, str) or not user_id:
        raise AmazonTokenError("profile names no user")
    if data.get("user_id") and data["user_id"] != user_id:
        raise AmazonTokenError("tokeninfo and profile disagree on the user")
    return {"user_id": user_id, "email": p.get("email") or None, "name": p.get("name") or None}
