"""Google Play as a StoreProvider. DARK until a service account is configured.

Verification asks Google, never the client. A client hands us a purchase
token, and the Google Play Developer API says what it is:

    subscriptions  GET androidpublisher/v3/applications/{packageName}
                       /purchases/subscriptionsv2/tokens/{token}
    one-time       GET androidpublisher/v3/applications/{packageName}
                       /purchases/products/{productId}/tokens/{token}
    acknowledge    POST .../purchases/products/{productId}/tokens/{token}:acknowledge
                   POST .../purchases/subscriptions/{subscriptionId}/tokens/{token}:acknowledge

https://developers.google.com/android-publisher/api-ref/rest/v3/purchases.subscriptionsv2/get
https://developers.google.com/android-publisher/api-ref/rest/v3/purchases.products/get

WHAT WAS CHARGED comes from neither resource: SubscriptionPurchaseV2's
recurringPrice is the list price ("does not take into account discounts and
does not include taxes") and ProductPurchase has no price. The charge is the
order's `total` ("the final amount paid by the customer, taking into
account discounts and taxes"), read from the Orders API by order id:

    order          GET androidpublisher/v3/applications/{packageName}/orders/{orderId}

https://developers.google.com/android-publisher/api-ref/rest/v3/orders/get
The service account needs Play Console's financial data permission for it;
without it the read is refused and no charge is recorded (the grant stands).

ACKNOWLEDGEMENT MATTERS FOR MONEY. Google refunds a purchase that is not
acknowledged within three days. So `acknowledge` is a separate step the
caller takes only AFTER it has granted something; a purchase we verify but
do not grant is left unacknowledged and the customer gets their money back,
which is the right outcome for a product nobody configured.

Auth is a service account: an RS256 JWT exchanged at oauth2.googleapis.com
for a one-hour access token with the androidpublisher scope
(https://developers.google.com/identity/protocols/oauth2/service-account).

Real-time developer notifications (RTDN) arrive as Pub/Sub push requests
(https://developer.android.com/google/play/billing/rtdn-reference). They say
only THAT something changed for a purchase token, and Google's guidance is to
call the API for the current state, so `parse_notification` decodes and
authenticates, and the router asks the API before writing anything. A push is
authenticated by the OIDC token Pub/Sub attaches
(https://cloud.google.com/pubsub/docs/authenticate-push-subscriptions): the
signature against Google's published keys, the issuer, our audience, and the
push service account's verified email. Without both the audience and the
email configured the push endpoint stays disabled.

All HTTP goes through `_client()`, so tests run against httpx.MockTransport
and nothing here ever reaches Google from the suite.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
import jwt

from app.services.stores.base import (
    EVENT_BILLING_RETRY, EVENT_CANCELED, EVENT_CHANGED, EVENT_EXPIRED, EVENT_GRACE,
    EVENT_ON_HOLD, EVENT_OTHER, EVENT_PAUSED, EVENT_PURCHASED, EVENT_RECOVERED,
    EVENT_REFUNDED, EVENT_RENEWAL_ON, EVENT_RENEWED, EVENT_REVOKED, EVENT_TEST,
    GOOGLE_PLAY, KIND_ONE_TIME, KIND_SUBSCRIPTION, PurchaseClaim, StoreError,
    StoreNotConfigured, StoreNotification, StoreProvider, VerifiedPurchase,
)

logger = logging.getLogger("ghostpour.stores.google_play")

API_BASE = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/androidpublisher"
# Google's OIDC signing keys (the jwks_uri in
# https://accounts.google.com/.well-known/openid-configuration).
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")

# Tests replace this with httpx.MockTransport.
_TRANSPORT: httpx.AsyncBaseTransport | None = None

_token_cache: dict = {}
_jwks_cache: dict = {}
_JWKS_TTL = 3600

# SubscriptionPurchaseV2.subscriptionState values that still carry the
# entitlement. CANCELED means auto-renew is off, and the customer keeps what
# they paid for until expiryTime, so it counts only while unexpired.
_ENTITLED_STATES = {"SUBSCRIPTION_STATE_ACTIVE", "SUBSCRIPTION_STATE_IN_GRACE_PERIOD"}

# RTDN subscriptionNotification.notificationType
# (https://developer.android.com/google/play/billing/rtdn-reference).
SUBSCRIPTION_TYPES = {
    1: ("SUBSCRIPTION_RECOVERED", EVENT_RECOVERED),
    2: ("SUBSCRIPTION_RENEWED", EVENT_RENEWED),
    3: ("SUBSCRIPTION_CANCELED", EVENT_CANCELED),
    4: ("SUBSCRIPTION_PURCHASED", EVENT_PURCHASED),
    5: ("SUBSCRIPTION_ON_HOLD", EVENT_ON_HOLD),
    6: ("SUBSCRIPTION_IN_GRACE_PERIOD", EVENT_GRACE),
    7: ("SUBSCRIPTION_RESTARTED", EVENT_RENEWAL_ON),
    8: ("SUBSCRIPTION_PRICE_CHANGE_CONFIRMED", EVENT_OTHER),
    9: ("SUBSCRIPTION_DEFERRED", EVENT_CHANGED),
    10: ("SUBSCRIPTION_PAUSED", EVENT_PAUSED),
    11: ("SUBSCRIPTION_PAUSE_SCHEDULE_CHANGED", EVENT_OTHER),
    12: ("SUBSCRIPTION_REVOKED", EVENT_REVOKED),
    13: ("SUBSCRIPTION_EXPIRED", EVENT_EXPIRED),
    17: ("SUBSCRIPTION_ITEMS_CHANGED", EVENT_CHANGED),
    18: ("SUBSCRIPTION_CANCELLATION_SCHEDULED", EVENT_OTHER),
    19: ("SUBSCRIPTION_PRICE_CHANGE_UPDATED", EVENT_OTHER),
    20: ("SUBSCRIPTION_PENDING_PURCHASE_CANCELED", EVENT_OTHER),
    21: ("SUBSCRIPTION_PLAN_TRANSITION_UPDATED", EVENT_OTHER),
    22: ("SUBSCRIPTION_PRICE_STEP_UP_CONSENT_UPDATED", EVENT_OTHER),
}
ONE_TIME_TYPES = {
    1: ("ONE_TIME_PRODUCT_PURCHASED", EVENT_PURCHASED),
    2: ("ONE_TIME_PRODUCT_CANCELED", EVENT_REVOKED),
}
_ = EVENT_BILLING_RETRY  # Google reports billing trouble as grace / on hold


def _settings():
    from app.config import get_settings
    return get_settings()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15.0, transport=_TRANSPORT)


def _service_account() -> dict | None:
    raw = (_settings().google_play_service_account_json_b64 or "").strip()
    if not raw:
        return None
    try:
        info = json.loads(base64.b64decode(raw))
    except (binascii.Error, ValueError) as e:
        logger.error("google_play_service_account_unreadable error=%s", type(e).__name__)
        return None
    if not isinstance(info, dict) or not info.get("client_email") or not info.get("private_key"):
        logger.error("google_play_service_account_incomplete")
        return None
    return info


def _iso(ts) -> str | None:
    """RFC 3339 (subscriptionsv2) or epoch milliseconds (products) to ISO UTC."""
    if ts in (None, ""):
        return None
    if isinstance(ts, (int, float)) or (isinstance(ts, str) and ts.isascii() and ts.isdigit()):
        try:
            return datetime.fromtimestamp(int(ts) / 1000, tz=timezone.utc).isoformat()
        except (ValueError, OSError):
            return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(
            timezone.utc).isoformat()
    except ValueError:
        return None


def subscription_purchase(body: dict, *, token: str, package: str) -> VerifiedPurchase:
    """A SubscriptionPurchaseV2 as a VerifiedPurchase."""
    items = [li for li in (body.get("lineItems") or []) if isinstance(li, dict)]
    # The line item that runs longest describes the plan (add-ons ride along).
    item = max(items, key=lambda li: _iso(li.get("expiryTime")) or "", default={})
    expires = _iso(item.get("expiryTime"))
    state = body.get("subscriptionState") or ""
    now = datetime.now(timezone.utc).isoformat()
    entitled = (state in _ENTITLED_STATES
                or (state == "SUBSCRIPTION_STATE_CANCELED" and bool(expires) and expires > now))
    plan = item.get("autoRenewingPlan")
    ack = body.get("acknowledgementState")
    return VerifiedPurchase(
        store=GOOGLE_PLAY,
        product_id=item.get("productId"),
        purchase_id=token,
        transaction_id=item.get("latestSuccessfulOrderId") or body.get("latestOrderId") or token,
        kind=KIND_SUBSCRIPTION,
        entitled=entitled,
        environment="Sandbox" if "testPurchase" in body else "Production",
        expires_at=expires,
        purchased_at=_iso(body.get("startTime")),
        auto_renew=(bool(plan.get("autoRenewEnabled")) if isinstance(plan, dict) else None),
        is_trial=False,   # Google does not say so on this resource; see the PR notes
        is_test="testPurchase" in body,
        price_paid=None,  # recurringPrice is the LIST price, never what was charged
        currency=None,
        app_ref=package,
        account_ref=((body.get("externalAccountIdentifiers") or {})
                     .get("obfuscatedExternalAccountId") or None),
        acknowledged=(None if ack is None else ack == "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED"),
        status=state or None,
        raw=body,
    )


def product_purchase(body: dict, *, token: str, package: str,
                     product_id: str) -> VerifiedPurchase:
    """A ProductPurchase as a VerifiedPurchase. purchaseState 0 purchased,
    1 canceled, 2 pending; purchaseType 0 is a license-test purchase."""
    state = body.get("purchaseState")
    ack = body.get("acknowledgementState")
    return VerifiedPurchase(
        store=GOOGLE_PLAY,
        product_id=body.get("productId") or product_id,
        purchase_id=token,
        transaction_id=body.get("orderId") or token,
        kind=KIND_ONE_TIME,
        entitled=state == 0,
        environment="Sandbox" if body.get("purchaseType") == 0 else "Production",
        purchased_at=_iso(body.get("purchaseTimeMillis")),
        is_test=body.get("purchaseType") == 0,
        app_ref=package,
        account_ref=body.get("obfuscatedExternalAccountId") or None,
        acknowledged=(None if ack is None else ack == 1),
        status={0: "purchased", 1: "canceled", 2: "pending"}.get(state),
        raw=body,
    )


class GooglePlayProvider(StoreProvider):
    store = GOOGLE_PLAY

    def is_configured(self) -> bool:
        return _service_account() is not None

    def notifications_configured(self) -> bool:
        s = _settings()
        return (self.is_configured() and bool((s.google_play_rtdn_audience or "").strip())
                and bool((s.google_play_rtdn_service_account or "").strip()))

    def status(self) -> dict:
        return {"store": GOOGLE_PLAY, "configured": self.is_configured(),
                "notifications_configured": self.notifications_configured()}

    # --- auth ------------------------------------------------------------

    async def _access_token(self) -> str:
        info = _service_account()
        if info is None:
            raise StoreNotConfigured(GOOGLE_PLAY)
        cached = _token_cache.get(info["client_email"])
        if cached and cached[1] - 60 > time.time():
            return cached[0]
        now = int(time.time())
        assertion = jwt.encode(
            {"iss": info["client_email"], "scope": SCOPE,
             "aud": info.get("token_uri") or TOKEN_URL, "iat": now, "exp": now + 3600},
            info["private_key"], algorithm="RS256",
            headers={"kid": info.get("private_key_id")} if info.get("private_key_id") else None)
        try:
            async with _client() as c:
                r = await c.post(info.get("token_uri") or TOKEN_URL, data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion})
        except httpx.HTTPError as e:
            raise StoreError("store_unavailable", f"token exchange failed: {type(e).__name__}") from e
        if r.status_code != 200:
            raise StoreError("store_auth_failed", f"token exchange {r.status_code}")
        body = r.json()
        token = body.get("access_token")
        if not token:
            raise StoreError("store_auth_failed", "no access_token")
        _token_cache[info["client_email"]] = (token, now + int(body.get("expires_in") or 3600))
        return token

    async def _api(self, method: str, path: str, json_body: dict | None = None) -> dict:
        token = await self._access_token()
        try:
            async with _client() as c:
                r = await c.request(method, f"{API_BASE}/{path}", json=json_body,
                                    headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as e:
            raise StoreError("store_unavailable", type(e).__name__) from e
        if r.status_code in (404, 410):
            raise StoreError("not_found", f"Google has no purchase for this token ({r.status_code})")
        if r.status_code == 400:
            raise StoreError("invalid_purchase", r.text[:200])
        if r.status_code in (401, 403):
            raise StoreError("store_auth_failed", f"Google refused our credential ({r.status_code})")
        if r.status_code >= 300:
            raise StoreError("store_unavailable", f"Google answered {r.status_code}")
        if not r.content:
            return {}
        try:
            return r.json()
        except ValueError as e:
            raise StoreError("store_unavailable", "Google answered with no JSON") from e

    # --- the contract ----------------------------------------------------

    async def verify_purchase(self, claim: PurchaseClaim) -> VerifiedPurchase:
        if not self.is_configured():
            raise StoreNotConfigured(GOOGLE_PLAY)
        package, token = (claim.app_ref or "").strip(), (claim.token or "").strip()
        if not package or not token:
            raise StoreError("missing_token", "package name and purchase token are required")
        from app.services.stores import catalog
        if catalog.app_for_store_ref(GOOGLE_PLAY, package) is None:
            raise StoreError("unknown_package", f"{package!r} is not a registered Google Play app")
        pkg, tok = quote(package, safe=""), quote(token, safe="")
        if claim.kind == KIND_ONE_TIME:
            if not claim.product_id:
                raise StoreError("missing_product", "a one-time product needs its product id")
            body = await self._api(
                "GET", f"{pkg}/purchases/products/{quote(claim.product_id, safe='')}/tokens/{tok}")
            vp = product_purchase(body, token=token, package=package, product_id=claim.product_id)
        else:
            body = await self._api("GET", f"{pkg}/purchases/subscriptionsv2/tokens/{tok}")
            vp = subscription_purchase(body, token=token, package=package)
        if claim.product_id and vp.product_id and claim.product_id != vp.product_id:
            logger.warning("google_play_product_mismatch claimed=%s google=%s",
                           claim.product_id, vp.product_id)
        return vp

    async def acknowledge(self, purchase: VerifiedPurchase) -> bool:
        """Acknowledge a purchase we granted. True when Google accepted it or
        it was already acknowledged. Never raises: a failed acknowledgement
        is retried by the next verify or notification, and the 3-day window
        is long enough for that."""
        if purchase.acknowledged:
            return True
        pkg = quote(purchase.app_ref or "", safe="")
        tok = quote(purchase.purchase_id or "", safe="")
        pid = quote(purchase.product_id or "", safe="")
        kind = "products" if purchase.kind == KIND_ONE_TIME else "subscriptions"
        try:
            await self._api("POST", f"{pkg}/purchases/{kind}/{pid}/tokens/{tok}:acknowledge", {})
            return True
        except StoreError as e:
            logger.warning("google_play_acknowledge_failed reason=%s", e.reason)
            return False

    async def order_charge(self, purchase: VerifiedPurchase) -> dict | None:
        """What Google says the customer paid for this purchase's latest
        order: {"price_milli", "currency", "charged_at"}, or None when there
        is no order id, the read fails, or the answer has no total. Never
        raises: the charge is bookkeeping and must not fail a grant."""
        order_id = purchase.transaction_id
        if not order_id or order_id == purchase.purchase_id:
            return None   # no order id: transaction_id fell back to the token
        pkg = quote(purchase.app_ref or "", safe="")
        try:
            body = await self._api("GET", f"{pkg}/orders/{quote(order_id, safe='')}")
        except StoreError as e:
            logger.warning("google_play_order_read_failed reason=%s", e.reason)
            return None
        total = body.get("total") if isinstance(body, dict) else None
        if not isinstance(total, dict) or not total.get("currencyCode"):
            return None
        try:
            # google.type.Money: units is an int64 (a string in JSON), nanos
            # the 10^-9 part. price_milli matches Apple's milli-units.
            milli = int(total.get("units") or 0) * 1000 + int(total.get("nanos") or 0) // 1_000_000
        except (TypeError, ValueError):
            return None
        return {"price_milli": milli, "currency": str(total["currencyCode"]),
                "charged_at": _iso(body.get("createTime"))}

    async def _google_keys(self) -> dict:
        if _jwks_cache.get("exp", 0) > time.time():
            return _jwks_cache["keys"]
        try:
            async with _client() as c:
                r = await c.get(GOOGLE_JWKS_URL)
            r.raise_for_status()
            keys = {k["kid"]: k for k in r.json().get("keys", []) if k.get("kid")}
        except Exception as e:
            raise StoreError("store_unavailable", f"could not fetch Google keys: {type(e).__name__}") from e
        _jwks_cache.update(keys=keys, exp=time.time() + _JWKS_TTL)
        return keys

    async def authenticate_push(self, authorization: str | None) -> dict:
        """Check the OIDC token on a Pub/Sub push. Returns its claims."""
        if not self.notifications_configured():
            raise StoreNotConfigured(GOOGLE_PLAY)
        s = _settings()
        if not authorization or not authorization.lower().startswith("bearer "):
            raise StoreError("unauthenticated", "no bearer token on the push")
        token = authorization.split(None, 1)[1].strip()
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as e:
            raise StoreError("unauthenticated", "malformed token") from e
        jwk = (await self._google_keys()).get(kid)
        if jwk is None:
            raise StoreError("unauthenticated", "token signed by an unknown key")
        try:
            claims = jwt.decode(
                token, jwt.PyJWK(jwk).key, algorithms=["RS256"],
                audience=s.google_play_rtdn_audience.strip(),
                options={"require": ["exp", "iat", "iss", "aud"]})
        except jwt.PyJWTError as e:
            raise StoreError("unauthenticated", f"token refused: {type(e).__name__}") from e
        if claims.get("iss") not in GOOGLE_ISSUERS:
            raise StoreError("unauthenticated", "wrong issuer")
        if claims.get("email") != s.google_play_rtdn_service_account.strip():
            raise StoreError("unauthenticated", "push is not from our service account")
        if claims.get("email_verified") not in (True, "true"):
            raise StoreError("unauthenticated", "email not verified")
        return claims

    async def parse_notification(self, body: bytes | dict, headers: dict | None = None
                                 ) -> StoreNotification:
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        await self.authenticate_push(headers.get("authorization"))
        if isinstance(body, (bytes, str)):
            try:
                body = json.loads(body)
            except ValueError as e:
                raise StoreError("bad_body", "push body is not JSON") from e
        message = (body or {}).get("message") if isinstance(body, dict) else None
        data = (message or {}).get("data") if isinstance(message, dict) else None
        if not isinstance(data, str):
            raise StoreError("bad_body", "no message.data")
        try:
            dev = json.loads(base64.b64decode(data))
        except (binascii.Error, ValueError) as e:
            raise StoreError("bad_body", "message.data is not base64 JSON") from e
        if not isinstance(dev, dict):
            raise StoreError("bad_body", "DeveloperNotification is not an object")
        return developer_notification(dev)


def developer_notification(dev: dict) -> StoreNotification:
    """A decoded DeveloperNotification as a StoreNotification."""
    package = dev.get("packageName")
    when = _iso(dev.get("eventTimeMillis"))
    if isinstance(dev.get("subscriptionNotification"), dict):
        n = dev["subscriptionNotification"]
        name, event = SUBSCRIPTION_TYPES.get(n.get("notificationType"), (
            f"SUBSCRIPTION_{n.get('notificationType')}", EVENT_OTHER))
        return StoreNotification(store=GOOGLE_PLAY, event=event, raw_type=name,
                                 app_ref=package, purchase_id=n.get("purchaseToken"),
                                 product_id=n.get("subscriptionId"), kind=KIND_SUBSCRIPTION,
                                 event_time=when, raw=dev)
    if isinstance(dev.get("oneTimeProductNotification"), dict):
        n = dev["oneTimeProductNotification"]
        name, event = ONE_TIME_TYPES.get(n.get("notificationType"), (
            f"ONE_TIME_{n.get('notificationType')}", EVENT_OTHER))
        return StoreNotification(store=GOOGLE_PLAY, event=event, raw_type=name,
                                 app_ref=package, purchase_id=n.get("purchaseToken"),
                                 product_id=n.get("sku"), kind=KIND_ONE_TIME,
                                 event_time=when, raw=dev)
    if isinstance(dev.get("voidedPurchaseNotification"), dict):
        n = dev["voidedPurchaseNotification"]
        kind = {1: KIND_SUBSCRIPTION, 2: KIND_ONE_TIME}.get(n.get("productType"))
        return StoreNotification(store=GOOGLE_PLAY, event=EVENT_REFUNDED,
                                 raw_type="VOIDED_PURCHASE",
                                 subtype={1: "FULL_REFUND", 2: "PARTIAL_REFUND"}.get(n.get("refundType")),
                                 app_ref=package, purchase_id=n.get("purchaseToken"),
                                 kind=kind, event_time=when,
                                 voided_at=_iso(n.get("voidedTimeMillis")), raw=dev)
    if "testNotification" in dev:
        return StoreNotification(store=GOOGLE_PLAY, event=EVENT_TEST, raw_type="TEST",
                                 app_ref=package, event_time=when, is_test=True, raw=dev)
    return StoreNotification(store=GOOGLE_PLAY, event=EVENT_OTHER, raw_type="UNKNOWN",
                             app_ref=package, event_time=when, raw=dev)


def _reset_for_tests() -> None:
    _token_cache.clear()
    _jwks_cache.clear()
