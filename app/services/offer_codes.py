"""Subscription offer-code minting (App Store Connect API, JWT-signed).

GP owns minting offer codes (Scott 2026-06-27): the app only presents Apple's
redeem sheet; GP generates the codes programmatically. "Minting" = generating
one-time-use code STRINGS against an offer that already exists. The offer itself
(the discount, eligibility, duration) is configured ONCE by hand in App Store
Connect — Apple has no API to create the offer config, only to mint codes for it.

DISTINCT from app_store_server_api.py: that client uses an In-App Purchase key to
PULL subscription state from the Server API. This one uses an App Store CONNECT
API key (team key, Admin/App Manager role) to call the Connect API and mint codes.
The two keys are different types and not interchangeable.

DORMANT by default: `is_configured()` is False until the Connect issuer id / key
id / .p8 are provisioned, so nothing here runs or fails on an un-provisioned deploy.

Flow:
  1. POST /v1/subscriptionOfferCodeOneTimeUseCodes  (batch: numberOfCodes 10-10000,
     expirationDate ISO-8601 date, active) related to a subscriptionOfferCodes id
     → returns the created batch resource id.
  2. GET  /v1/subscriptionOfferCodeOneTimeUseCodes/{id}/values  → CSV of the actual
     redeemable code strings.

Docs: https://developer.apple.com/documentation/appstoreconnectapi/subscription-offer-codes
"""

from __future__ import annotations

import base64
import logging
import time

import httpx
import jwt

from app.config import get_settings

logger = logging.getLogger("ghostpour.offer_codes")

_BASE = "https://api.appstoreconnect.apple.com"

# Apple's batch bounds for one-time-use codes.
MIN_CODES = 10
MAX_CODES = 10000


class OfferCodeError(Exception):
    """Minting failed (not configured, Apple rejected, or values unavailable)."""


def is_configured() -> bool:
    s = get_settings()
    return bool(
        s.asc_connect_issuer_id
        and s.asc_connect_key_id
        and s.asc_connect_private_key_b64
    )


def _private_key_pem() -> bytes:
    """The .p8 is stored base64-encoded; decode to the PEM bytes PyJWT wants."""
    return base64.b64decode(get_settings().asc_connect_private_key_b64.strip())


def _signed_jwt() -> str:
    """ES256 bearer token for the App Store Connect API (valid ~20 min).

    Unlike the Server API token there is NO `bid` claim — the Connect API is
    account-scoped, not bundle-scoped. A team key needs no `scope`.
    """
    s = get_settings()
    now = int(time.time())
    headers = {"alg": "ES256", "kid": s.asc_connect_key_id, "typ": "JWT"}
    payload = {
        "iss": s.asc_connect_issuer_id,
        "iat": now,
        "exp": now + 1200,
        "aud": "appstoreconnect-v1",
    }
    return jwt.encode(payload, _private_key_pem(), algorithm="ES256", headers=headers)


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {_signed_jwt()}"}


async def mint_one_time_use_codes(
    offer_code_id: str, number_of_codes: int, expiration_date: str,
    environment: str | None = None,
) -> str:
    """Create a batch of one-time-use codes for an existing offer.

    Args:
      offer_code_id: id of the configured `subscriptionOfferCodes` resource.
      number_of_codes: 10..10000 client-side bound; Apple additionally
        enforces a PRODUCTION minimum of 500 per batch (live-probed
        2026-07-27: 10/25/100 rejected "Invalid number of codes", 500+
        accepted; SANDBOX accepts 10).
      expiration_date: ISO-8601 date "YYYY-MM-DD" (codes expire 12:00am PT that
        day; max 6 months out).
      environment: optional "PRODUCTION" | "SANDBOX" (Apple default is
        production). Sandbox batch creation via API is new since our
        June build, which predates the attribute.

    Returns the created batch resource id (pass to fetch_code_values).
    Raises OfferCodeError on misconfig or a non-2xx Apple response.
    """
    if not is_configured():
        raise OfferCodeError("App Store Connect API key not provisioned")
    if not (MIN_CODES <= number_of_codes <= MAX_CODES):
        raise OfferCodeError(
            f"number_of_codes must be {MIN_CODES}-{MAX_CODES} (got {number_of_codes})"
        )
    # No "active" attribute: Apple rejects it on CREATE since at least
    # 2026-07 (ENTITY_ERROR.ATTRIBUTE.NOT_ALLOWED); batches are born
    # active and deactivated via PATCH.
    attributes: dict = {
        "numberOfCodes": number_of_codes,
        "expirationDate": expiration_date,
    }
    if environment:
        attributes["environment"] = environment
    body = {
        "data": {
            "type": "subscriptionOfferCodeOneTimeUseCodes",
            "attributes": attributes,
            "relationships": {
                "offerCode": {
                    "data": {"type": "subscriptionOfferCodes", "id": offer_code_id}
                }
            },
        }
    }
    url = f"{_BASE}/v1/subscriptionOfferCodeOneTimeUseCodes"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, json=body, headers=_auth_headers())
    except Exception as e:
        raise OfferCodeError(f"Connect API request failed: {e}") from e
    if resp.status_code not in (200, 201):
        raise OfferCodeError(f"Apple rejected mint ({resp.status_code}): {resp.text[:300]}")
    batch_id = (resp.json().get("data") or {}).get("id")
    if not batch_id:
        raise OfferCodeError("mint response missing data.id")
    return batch_id


async def fetch_code_values(batch_id: str) -> list[str]:
    """Download the actual redeemable code strings for a minted batch.

    Apple returns the values as CSV; the codes are the non-empty lines after an
    optional header row. Raises OfferCodeError on a non-2xx response.
    """
    if not is_configured():
        raise OfferCodeError("App Store Connect API key not provisioned")
    url = f"{_BASE}/v1/subscriptionOfferCodeOneTimeUseCodes/{batch_id}/values"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url, headers=_auth_headers())
    except Exception as e:
        raise OfferCodeError(f"Connect API request failed: {e}") from e
    if resp.status_code != 200:
        raise OfferCodeError(f"Apple values fetch failed ({resp.status_code}): {resp.text[:300]}")
    return _parse_codes_csv(resp.text)


def expiry_iso(expiration_date: str | None) -> str | None:
    """Apple's batch `expirationDate` ("YYYY-MM-DD"; codes stop working at
    12:00am Pacific that day) as an ISO-8601 UTC instant, or None."""
    if not expiration_date:
        return None
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        day = datetime.strptime(str(expiration_date)[:10], "%Y-%m-%d")
    except ValueError:
        return None
    return day.replace(tzinfo=ZoneInfo("America/Los_Angeles")).astimezone(
        ZoneInfo("UTC")).isoformat()


async def fetch_batch_expiration(batch_id: str) -> str | None:
    """The batch's `expirationDate` attribute, or None when Apple does not
    say or the read fails. Best effort: loading a pool never fails on it."""
    if not is_configured():
        return None
    url = f"{_BASE}/v1/subscriptionOfferCodeOneTimeUseCodes/{batch_id}"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url, headers=_auth_headers())
        if resp.status_code != 200:
            return None
        return ((resp.json().get("data") or {}).get("attributes") or {}).get("expirationDate")
    except Exception as e:  # noqa: BLE001
        logger.warning("offer codes: batch expiry read failed: %s", type(e).__name__)
        return None


def _parse_codes_csv(text: str) -> list[str]:
    """Pull code strings from Apple's CSV. Drops a header row and blank lines.

    The CSV grew a second column since our June build: rows are now
    "CODE,https://apps.apple.com/redeem?..." (observed live 2026-07-27),
    where they used to be the bare code. Take the first column either way."""
    codes: list[str] = []
    for line in text.splitlines():
        tok = line.strip().split(",")[0].strip().strip('"')
        if not tok or tok.lower() == "code":
            continue
        codes.append(tok)
    return codes


async def mint_and_fetch(
    offer_code_id: str, number_of_codes: int, expiration_date: str
) -> dict:
    """Convenience for the admin path: mint a batch and return its codes.

    Returns {"batch_id": str, "codes": [str, ...], "count": int}.
    """
    batch_id = await mint_one_time_use_codes(offer_code_id, number_of_codes, expiration_date)
    codes = await fetch_code_values(batch_id)
    return {"batch_id": batch_id, "codes": codes, "count": len(codes)}
