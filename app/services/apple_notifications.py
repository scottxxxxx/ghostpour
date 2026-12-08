"""Apple App Store Server Notifications V2 — JWS verification and decoding.

Apple sends a signed JWS payload to our webhook. The JWS header contains an
x5c certificate chain (leaf → intermediate → root). We verify:
  1. The root cert in x5c matches Apple Root CA - G3
  2. Each cert in the chain was signed by the next
  3. The JWS signature is valid against the leaf cert's public key
  4. The payload is decoded and returned

Nested JWS fields (signedTransactionInfo, signedRenewalInfo) are verified
and decoded the same way.

See: https://developer.apple.com/documentation/appstoreservernotifications
"""

import base64
import datetime
import json
import logging
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

logger = logging.getLogger("ghostpour.apple_notifications")

# Apple Root CA - G3, shipped with the image
_ROOT_CA_PATH = Path(__file__).parent.parent.parent / "config" / "AppleRootCA-G3.pem"
_apple_root_ca: x509.Certificate | None = None


def _get_apple_root_ca() -> x509.Certificate:
    """Load and cache the Apple Root CA - G3 certificate."""
    global _apple_root_ca
    if _apple_root_ca is None:
        _apple_root_ca = x509.load_pem_x509_certificate(_ROOT_CA_PATH.read_bytes())
    return _apple_root_ca


class AppleJWSError(Exception):
    """Raised when JWS verification fails."""


def _b64url_decode(data: str) -> bytes:
    """Decode base64url without padding."""
    padding = 4 - len(data) % 4
    if padding != 4:
        data += "=" * padding
    return base64.urlsafe_b64decode(data)


# Apple's own markers (QA D3, 2026-12-08). Apple's App Store Server Library
# (signed_data_verifier.py) requires exactly three certificates, this OID on
# the leaf and the second one on the intermediate, and verifies the chain
# with OpenSSL, which also refuses an issuer that is not a CA and any
# certificate outside its validity window. Without them, any end-entity
# certificate chaining to Apple Root CA G3 could sign "Apple" payloads.
APPLE_LEAF_OID = x509.ObjectIdentifier("1.2.840.113635.100.6.11.1")
APPLE_INTERMEDIATE_OID = x509.ObjectIdentifier("1.2.840.113635.100.6.2.1")


def _is_ca(cert: x509.Certificate) -> bool:
    try:
        return bool(cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
    except x509.ExtensionNotFound:
        return False


def _has_oid(cert: x509.Certificate, oid: x509.ObjectIdentifier) -> bool:
    try:
        cert.extensions.get_extension_for_oid(oid)
        return True
    except x509.ExtensionNotFound:
        return False


def _effective_time(payload_b64: str) -> datetime.datetime:
    """When the chain must have been valid: the payload's signedDate, as
    Apple's library does without online checks, so a transaction a device
    has held for a year still verifies after its leaf rolled over. The
    date is under the leaf's own signature, which is checked right after.
    Now, when the payload names no date."""
    try:
        payload = json.loads(_b64url_decode(payload_b64))
        ms = payload.get("signedDate")
        if ms is None:
            ms = payload.get("receiptCreationDate")
        if ms is not None:
            return datetime.datetime.fromtimestamp(int(ms) / 1000, tz=datetime.timezone.utc)
    except Exception:
        pass
    return datetime.datetime.now(datetime.timezone.utc)


def _verify_x5c_chain(x5c: list[str], bundle_id: str,
                      at: datetime.datetime | None = None) -> x509.Certificate:
    """Verify the x5c certificate chain and return the leaf certificate.

    Validates:
    - Chain is exactly 3 certificates (leaf, intermediate, root)
    - Root certificate matches Apple Root CA - G3
    - Each certificate is signed by the next in the chain
    - Every issuer is a CA (basicConstraints)
    - The leaf carries Apple's receipt signing OID, the intermediate
      Apple's intermediate OID
    - Every certificate was valid at `at` (default now)
    """
    if len(x5c) < 3:
        raise AppleJWSError(f"x5c chain too short: {len(x5c)} certs (need >= 3)")
    if len(x5c) > 3:
        raise AppleJWSError(f"x5c chain too long: {len(x5c)} certs (need exactly 3)")

    # Parse all certs
    certs = []
    for i, cert_b64 in enumerate(x5c):
        try:
            cert_der = base64.b64decode(cert_b64)
            cert = x509.load_der_x509_certificate(cert_der)
            certs.append(cert)
        except Exception as e:
            raise AppleJWSError(f"Failed to parse x5c cert [{i}]: {e}")

    # Verify root matches Apple Root CA - G3
    apple_root = _get_apple_root_ca()
    root_cert = certs[-1]
    if root_cert.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ) != apple_root.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ):
        raise AppleJWSError("Root certificate does not match Apple Root CA - G3")

    # Verify chain: each cert[i] should be signed by cert[i+1]
    for i in range(len(certs) - 1):
        try:
            issuer_public_key = certs[i + 1].public_key()
            issuer_public_key.verify(
                certs[i].signature,
                certs[i].tbs_certificate_bytes,
                ec.ECDSA(certs[i].signature_hash_algorithm),
            )
        except InvalidSignature:
            raise AppleJWSError(f"Certificate chain broken at index {i}")
        except Exception as e:
            raise AppleJWSError(f"Chain verification error at index {i}: {e}")

    for i in range(1, len(certs)):
        if not _is_ca(certs[i]):
            raise AppleJWSError(f"Certificate at index {i} is not a CA")
    if not _has_oid(certs[0], APPLE_LEAF_OID):
        raise AppleJWSError("Leaf certificate lacks Apple's receipt signing OID")
    if not _has_oid(certs[1], APPLE_INTERMEDIATE_OID):
        raise AppleJWSError("Intermediate certificate lacks Apple's intermediate OID")

    when = at or datetime.datetime.now(datetime.timezone.utc)
    for i, cert in enumerate(certs):
        if not (cert.not_valid_before_utc <= when <= cert.not_valid_after_utc):
            raise AppleJWSError(f"Certificate at index {i} was not valid at {when.isoformat()}")

    return certs[0]  # leaf


def split_jws(signed_payload: str) -> tuple[dict, str, str, str]:
    """Split a compact JWS and decode its header.

    Returns (header, header_b64, payload_b64, signature_b64). Checks the
    three things every verifier here needs before it looks at a
    certificate: three parts, an ES256 `alg`, and an `x5c` list. It
    proves nothing about who signed; that is the caller's next step.
    """
    parts = signed_payload.split(".")
    if len(parts) != 3:
        raise AppleJWSError(f"Invalid JWS format: expected 3 parts, got {len(parts)}")

    header_b64, payload_b64, signature_b64 = parts

    # Decode header to get x5c chain
    try:
        header = json.loads(_b64url_decode(header_b64))
    except Exception as e:
        raise AppleJWSError(f"Failed to decode JWS header: {e}")

    if header.get("alg") != "ES256":
        raise AppleJWSError(f"Unexpected algorithm: {header.get('alg')}")

    x5c = header.get("x5c")
    if not x5c or not isinstance(x5c, list):
        raise AppleJWSError("Missing x5c certificate chain in JWS header")

    return header, header_b64, payload_b64, signature_b64


def verify_es256_signature(cert: x509.Certificate, header_b64: str,
                           payload_b64: str, signature_b64: str) -> None:
    """Raise AppleJWSError unless `cert`'s key signed header.payload (ES256)."""
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = _b64url_decode(signature_b64)

    # ES256 signature is r||s (64 bytes), convert to DER for cryptography lib
    if len(signature) == 64:
        r = int.from_bytes(signature[:32], "big")
        s = int.from_bytes(signature[32:], "big")
        signature = utils.encode_dss_signature(r, s)

    try:
        cert.public_key().verify(
            signature,
            signing_input,
            ec.ECDSA(hashes.SHA256()),
        )
    except InvalidSignature:
        raise AppleJWSError("JWS signature verification failed")


def decode_jws_payload(payload_b64: str) -> dict:
    try:
        return json.loads(_b64url_decode(payload_b64))
    except Exception as e:
        raise AppleJWSError(f"Failed to decode JWS payload: {e}")


def decode_and_verify_jws(signed_payload: str, bundle_id: str) -> dict:
    """Decode and verify an Apple JWS payload.

    Returns the decoded JSON payload.
    Raises AppleJWSError on verification failure.

    WHAT THIS DOES NOT DO, and the caller must: it never checks the
    payload's `bundleId`. `bundle_id` is threaded through to
    `_verify_x5c_chain`, which does not read it either. So a successful
    return proves "Apple signed this", NEVER "Apple signed this for one
    of OUR apps".

    That gap cost us twice, found together on 2026-08-28. On
    `/v1/verify-receipt` the JWS arrives from a client, so without a
    caller-side check a signed transaction from any App Store app would
    have bought its holder a subscription. On `/v1/apple-notifications`,
    which is unauthenticated because Apple posts to it, a third-party
    developer could set `appAccountToken` to one of our user ids in
    their own app and relay a genuine EXPIRED to strip that user's
    entitlement.

    Both call sites now compare against `settings.apple_bundle_id`
    (comma-joined; this gateway serves several apps). Any NEW caller
    must do the same. The parameter is kept rather than deleted because
    removing it would silently change four call sites' signatures during
    the same change that closed the holes; it is documented as inert
    instead, which is the honest state.
    """
    header, header_b64, payload_b64, signature_b64 = split_jws(signed_payload)

    # Verify certificate chain
    leaf_cert = _verify_x5c_chain(header["x5c"], bundle_id, at=_effective_time(payload_b64))

    verify_es256_signature(leaf_cert, header_b64, payload_b64, signature_b64)
    return decode_jws_payload(payload_b64)


def decode_notification(signed_payload: str, bundle_id: str) -> dict:
    """Decode a full Apple Server Notification V2 payload.

    Verifies the outer JWS and any nested signed fields
    (signedTransactionInfo, signedRenewalInfo).

    Returns the notification dict with nested signed fields decoded inline.
    """
    notification = decode_and_verify_jws(signed_payload, bundle_id)

    # Decode nested signed fields in the data object
    data = notification.get("data", {})
    for field in ("signedTransactionInfo", "signedRenewalInfo"):
        if field in data and isinstance(data[field], str):
            try:
                data[field] = decode_and_verify_jws(data[field], bundle_id)
            except AppleJWSError as e:
                logger.warning("Failed to verify nested %s: %s", field, e)
                # Keep the raw string; caller can decide what to do

    return notification
