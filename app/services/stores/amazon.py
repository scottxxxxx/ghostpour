"""Amazon Appstore (Fire TV, Fire tablets) as a StoreProvider. DARK until the
RVS shared secret is configured.

Verification asks Amazon's Receipt Verification Service, never the client
(https://developer.amazon.com/docs/in-app-purchasing/iap-rvs-for-android-apps.html):

    GET https://appstore-sdk.amazon.com[/sandbox]/version/1.0/verifyReceiptId
        /developer/{sharedSecret}/user/{userId}/receiptId/{receiptId}

    200 valid   400 no such receipt   410 no longer valid, treat as canceled
    429 throttled   496 bad shared secret   497 bad user id   500 Amazon error

The shared secret rides in the URL PATH, so no URL built here is ever logged.

Real-Time Notifications arrive as Amazon SNS HTTPS messages
(https://developer.amazon.com/docs/in-app-purchasing/real-time-notifications.html,
https://developer.amazon.com/docs/in-app-purchasing/use-rtn). Each is
authenticated the way AWS's own SNS message validators do it
(github.com/aws/aws-js-sns-message-validator index.js and
aws-php-sns-message-validator MessageValidator.php, both read for this):

    the signing certificate URL is https, has no credentials, query or
    fragment, ends in .pem, and its host matches
    ^sns\\.[a-zA-Z0-9\\-]{3,}\\.amazonaws\\.com(\\.cn)?$
    the string to sign is "Key\\nValue\\n" for, in this order,
      Notification:              Message MessageId Subject(if present) Timestamp TopicArn Type
      Subscription/Unsubscribe:  Message MessageId SubscribeURL Timestamp Token TopicArn Type
    SignatureVersion "1" is RSA SHA-1, "2" is RSA SHA-256

and on top of that the TopicArn must be one we configured, or anyone with an
AWS account could sign a perfectly valid SNS message from their own topic.

Amazon's notification names a receipt and an Amazon user, and nothing about
the new state, so the router re-reads the receipt from RVS before writing.

A SubscriptionConfirmation is not followed automatically: Amazon's flow is to
paste its Token into the Developer Console (use-rtn), so the token is logged
for the operator and the endpoint answers 200.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import httpx
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from app.services.stores.base import (
    AMAZON, EVENT_CANCELED, EVENT_CHANGED, EVENT_EXPIRED, EVENT_GRACE, EVENT_OTHER,
    EVENT_PURCHASED, EVENT_RENEWAL_ON, EVENT_RENEWED, EVENT_REVOKED, EVENT_TEST,
    KIND_ONE_TIME, KIND_SUBSCRIPTION, PurchaseClaim, StoreError, StoreNotConfigured,
    StoreNotification, StoreProvider, VerifiedPurchase,
)

logger = logging.getLogger("ghostpour.stores.amazon")

RVS_HOST = "https://appstore-sdk.amazon.com"
_CERT_HOST = re.compile(r"^sns\.[a-zA-Z0-9\-]{3,}\.amazonaws\.com(\.cn)?$")
_SIGNED_KEYS = {
    "Notification": ("Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type"),
    "SubscriptionConfirmation": ("Message", "MessageId", "SubscribeURL", "Timestamp",
                                 "Token", "TopicArn", "Type"),
    "UnsubscribeConfirmation": ("Message", "MessageId", "SubscribeURL", "Timestamp",
                                "Token", "TopicArn", "Type"),
}

# Tests replace this with httpx.MockTransport.
_TRANSPORT: httpx.AsyncBaseTransport | None = None
_cert_cache: dict[str, tuple[x509.Certificate, float]] = {}
_CERT_TTL = 3600

NOTIFICATION_TYPES = {
    "SUBSCRIPTION_PURCHASED": EVENT_PURCHASED,
    "ENTITLEMENT_PURCHASED": EVENT_PURCHASED,
    "CONSUMABLE_PURCHASED": EVENT_PURCHASED,
    "SUBSCRIPTION_RENEWED": EVENT_RENEWED,
    "SUBSCRIPTION_CONVERTED_FREE_TRIAL_TO_PAID": EVENT_RENEWED,
    "SUBSCRIPTION_AUTO_RENEWAL_OFF": EVENT_CANCELED,
    "SUBSCRIPTION_AUTO_RENEWAL_ON": EVENT_RENEWAL_ON,
    "SUBSCRIPTION_IN_GRACE_PERIOD": EVENT_GRACE,
    "SUBSCRIPTION_OUT_OF_GRACE_PERIOD": EVENT_EXPIRED,
    "SUBSCRIPTION_EXPIRED": EVENT_EXPIRED,
    "SUBSCRIPTION_CANCELLED": EVENT_REVOKED,
    "ENTITLEMENT_CANCELLED": EVENT_REVOKED,
    "CONSUMABLE_CANCELLED": EVENT_REVOKED,
    "SUBSCRIPTION_MODIFIED_DEFERRED": EVENT_CHANGED,
    "SUBSCRIPTION_MODIFIED_IMMEDIATE": EVENT_CHANGED,
    "SUBSCRIPTION_SCHEDULED_TO_END": EVENT_OTHER,
}


def _settings():
    from app.config import get_settings
    return get_settings()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15.0, transport=_TRANSPORT)


def _secret() -> str:
    return (_settings().amazon_rvs_shared_secret or "").strip()


def _topics() -> set[str]:
    raw = _settings().amazon_rtn_topic_arns or ""
    return {t.strip() for t in raw.split(",") if t.strip()}


def _iso(ms) -> str | None:
    if ms in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def receipt_purchase(body: dict, *, package: str, user_id: str | None,
                     sandbox: bool) -> VerifiedPurchase:
    """An RVS receipt as a VerifiedPurchase.

    A subscription whose customer turned auto-renew off carries a FUTURE
    cancelDate (the renewal that will not happen), and is still paid for
    until then, so entitlement is "no cancelDate, or one still ahead".
    """
    now = datetime.now(timezone.utc).isoformat()
    ptype = body.get("productType")
    kind = KIND_SUBSCRIPTION if ptype == "SUBSCRIPTION" else (
        KIND_ONE_TIME if ptype in ("ENTITLED", "CONSUMABLE") else None)
    cancel = _iso(body.get("cancelDate"))
    entitled = cancel is None or (kind == KIND_SUBSCRIPTION and cancel > now)
    trial_end = _iso(body.get("freeTrialEndDate"))
    expires = (cancel or _iso(body.get("renewalDate"))) if kind == KIND_SUBSCRIPTION else None
    test = bool(body.get("testTransaction") or body.get("betaProduct"))
    return VerifiedPurchase(
        store=AMAZON,
        product_id=body.get("productId"),
        purchase_id=body.get("receiptId"),
        transaction_id=body.get("receiptId"),
        kind=kind,
        entitled=entitled,
        environment="Sandbox" if (sandbox or test) else "Production",
        expires_at=expires,
        purchased_at=_iso(body.get("purchaseDate")),
        auto_renew=(None if kind != KIND_SUBSCRIPTION else bool(body.get("autoRenewing"))),
        is_trial=bool(trial_end and trial_end > now),
        is_test=test,
        app_ref=package,
        # Amazon's user id is Amazon's, not a GP account and not something
        # the client chose (unlike Google's obfuscatedExternalAccountId), so
        # it is never offered as an account reference or stored.
        account_ref=None,
        status=("canceled" if cancel and not entitled else "active" if entitled else None),
        raw=body,
    )


class AmazonProvider(StoreProvider):
    store = AMAZON

    def is_configured(self) -> bool:
        return bool(_secret())

    def notifications_configured(self) -> bool:
        return self.is_configured() and bool(_topics())

    def status(self) -> dict:
        return {"store": AMAZON, "configured": self.is_configured(),
                "notifications_configured": self.notifications_configured(),
                "sandbox": bool(_settings().amazon_rvs_sandbox)}

    async def verify_purchase(self, claim: PurchaseClaim) -> VerifiedPurchase:
        if not self.is_configured():
            raise StoreNotConfigured(AMAZON)
        package = (claim.app_ref or "").strip()
        receipt, user_id = (claim.token or "").strip(), (claim.account_ref or "").strip()
        if not package or not receipt or not user_id:
            raise StoreError("missing_token", "package name, receipt id and Amazon user id are required")
        from app.services.stores import catalog
        if catalog.app_for_store_ref(AMAZON, package) is None:
            raise StoreError("unknown_package", f"{package!r} is not a registered Amazon app")
        sandbox = bool(_settings().amazon_rvs_sandbox)
        url = (f"{RVS_HOST}{'/sandbox' if sandbox else ''}/version/1.0/verifyReceiptId"
               f"/developer/{quote(_secret(), safe='')}/user/{quote(user_id, safe='')}"
               f"/receiptId/{quote(receipt, safe='')}")
        try:
            async with _client() as c:
                r = await c.get(url)
        except httpx.HTTPError as e:
            # Never the URL: the shared secret is in it.
            raise StoreError("store_unavailable", type(e).__name__) from None
        code = r.status_code
        if code == 200:
            try:
                body = r.json()
            except ValueError:
                raise StoreError("store_unavailable", "RVS answered with no JSON") from None
            vp = receipt_purchase(body, package=package, user_id=user_id, sandbox=sandbox)
            if claim.product_id and vp.product_id and claim.product_id != vp.product_id:
                logger.warning("amazon_product_mismatch claimed=%s amazon=%s",
                               claim.product_id, vp.product_id)
            return vp
        reason = {400: "invalid_purchase", 410: "receipt_canceled", 429: "store_throttled",
                  496: "store_auth_failed", 497: "invalid_purchase"}.get(code, "store_unavailable")
        raise StoreError(reason, f"RVS answered {code}")

    # --- SNS ---------------------------------------------------------------

    async def _signing_cert(self, url: str) -> x509.Certificate:
        cached = _cert_cache.get(url)
        if cached and cached[1] > time.time():
            return cached[0]
        try:
            async with _client() as c:
                r = await c.get(url)
            r.raise_for_status()
            cert = x509.load_pem_x509_certificate(r.content)
        except Exception as e:
            raise StoreError("store_unavailable", f"signing certificate: {type(e).__name__}") from e
        _cert_cache[url] = (cert, time.time() + _CERT_TTL)
        return cert

    async def authenticate_sns(self, msg: dict) -> None:
        mtype = msg.get("Type")
        keys = _SIGNED_KEYS.get(mtype)
        if keys is None:
            raise StoreError("bad_body", f"not an SNS message type: {mtype!r}")
        if msg.get("TopicArn") not in _topics():
            raise StoreError("unauthenticated", "message is not from our topic")
        version = msg.get("SignatureVersion")
        if version not in ("1", "2"):
            raise StoreError("unauthenticated", "unsupported SignatureVersion")
        cert_url = msg.get("SigningCertURL") or ""
        parts = urlsplit(cert_url)
        if (parts.scheme != "https" or parts.username or parts.password or parts.query
                or parts.fragment or not parts.path.endswith(".pem")
                or not _CERT_HOST.match(parts.netloc or "")):
            raise StoreError("unauthenticated", "signing certificate URL is not Amazon SNS")
        lines = []
        for k in keys:
            if k not in msg or msg[k] is None:
                if k == "Subject":
                    continue
                raise StoreError("unauthenticated", f"missing {k}")
            v = str(msg[k])
            if k not in ("Message", "Subject") and ("\n" in v or "\r" in v):
                raise StoreError("unauthenticated", f"newline in {k}")
            lines.append(f"{k}\n{v}\n")
        try:
            signature = base64.b64decode(msg.get("Signature") or "", validate=True)
        except Exception:
            raise StoreError("unauthenticated", "signature is not base64") from None
        cert = await self._signing_cert(cert_url)
        algo = hashes.SHA1() if version == "1" else hashes.SHA256()  # noqa: S303 (SNS v1 is SHA-1)
        try:
            cert.public_key().verify(signature, "".join(lines).encode(), padding.PKCS1v15(), algo)
        except InvalidSignature:
            raise StoreError("unauthenticated", "SNS signature does not verify") from None

    async def parse_notification(self, body: bytes | dict, headers: dict | None = None
                                 ) -> StoreNotification:
        if not self.notifications_configured():
            raise StoreNotConfigured(AMAZON)
        if isinstance(body, (bytes, str)):
            try:
                body = json.loads(body)
            except ValueError:
                raise StoreError("bad_body", "SNS body is not JSON") from None
        if not isinstance(body, dict):
            raise StoreError("bad_body", "SNS body is not an object")
        await self.authenticate_sns(body)
        mtype = body["Type"]
        if mtype != "Notification":
            if mtype == "SubscriptionConfirmation":
                # Amazon's console wants this token pasted in (use-rtn). It
                # confirms OUR endpoint to OUR topic and is single use.
                logger.warning("amazon_rtn_subscription_confirmation topic=%s token=%s "
                               "(paste the token into the Developer Console within 48 hours)",
                               body.get("TopicArn"), body.get("Token"))
            return StoreNotification(store=AMAZON, event=EVENT_TEST, raw_type=mtype,
                                     is_test=True, raw={"Type": mtype})
        try:
            m = json.loads(body.get("Message") or "")
        except ValueError:
            raise StoreError("bad_body", "Message is not JSON") from None
        if not isinstance(m, dict):
            raise StoreError("bad_body", "Message is not an object")
        ntype = m.get("notificationType") or ""
        return StoreNotification(
            store=AMAZON,
            event=NOTIFICATION_TYPES.get(ntype, EVENT_OTHER),
            raw_type=ntype,
            app_ref=m.get("appPackageName"),
            purchase_id=m.get("receiptId"),
            account_ref=m.get("appUserId"),
            # One-time receipts are re-read without a product id, so the kind
            # is left to RVS (it says ENTITLED or CONSUMABLE).
            kind=KIND_SUBSCRIPTION if ntype.startswith("SUBSCRIPTION_") else None,
            event_time=_iso(m.get("timestamp")),
            is_test=bool(m.get("betaProductTransaction")),
            raw=m,
        )


def _reset_for_tests() -> None:
    _cert_cache.clear()
