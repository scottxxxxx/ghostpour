"""Apple as a StoreProvider: a wrapper over the code that already works.

Nothing here re-implements Apple. Verification is
`receipt_verification.verify_signed_transaction` (chain to Apple Root CA G3
plus the bundle id check that `decode_and_verify_jws` does not do), the
lookup is `app_store_server_api.get_subscription_state`, and notifications
are `apple_notifications.decode_notification`. This module only translates
their output into the store-agnostic shapes in `stores.base`, so the Apple
routes (/v1/verify-receipt, /webhooks/apple-notifications) keep calling the
same functions they always did and behave exactly as before.

`parse_notification` proves "Apple signed this". It does NOT decide whether
the bundle is one of ours: the Apple webhook makes that call itself because
it routes client-gated apps (N-400) to a ledger and everything else to the
tier paths. A new caller must check `app_ref` the same way.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from app.services.stores.base import (
    APPLE, EVENT_BILLING_RETRY, EVENT_CANCELED, EVENT_CHANGED, EVENT_EXPIRED,
    EVENT_GRACE, EVENT_OTHER, EVENT_PURCHASED, EVENT_RECOVERED, EVENT_REFUNDED,
    EVENT_RENEWAL_ON, EVENT_RENEWED, EVENT_REVOKED, EVENT_TEST, KIND_ONE_TIME,
    KIND_SUBSCRIPTION, PurchaseClaim, StoreError, StoreNotification, StoreProvider,
    VerifiedPurchase,
)


def _ms_to_iso(ms) -> str | None:
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def apple_event(notification_type: str | None, subtype: str | None) -> str:
    """Apple's notificationType (+ subtype) as a normalised event."""
    t, s = (notification_type or "").upper(), (subtype or "").upper()
    if t == "SUBSCRIBED" or t == "ONE_TIME_CHARGE" or t == "OFFER_REDEEMED":
        return EVENT_PURCHASED
    if t == "DID_RENEW":
        return EVENT_RECOVERED if s == "BILLING_RECOVERY" else EVENT_RENEWED
    if t == "DID_CHANGE_RENEWAL_STATUS":
        return EVENT_CANCELED if s == "AUTO_RENEW_DISABLED" else EVENT_RENEWAL_ON
    if t == "DID_FAIL_TO_RENEW":
        return EVENT_GRACE if s == "GRACE_PERIOD" else EVENT_BILLING_RETRY
    if t in ("EXPIRED", "GRACE_PERIOD_EXPIRED"):
        return EVENT_EXPIRED
    if t == "REVOKE":
        return EVENT_REVOKED
    if t == "REFUND":
        return EVENT_REFUNDED
    if t == "DID_CHANGE_RENEWAL_PREF":
        return EVENT_CHANGED
    if t == "TEST":
        return EVENT_TEST
    return EVENT_OTHER


def _kind(payload: dict) -> str | None:
    t = (payload.get("type") or "").lower()
    if "subscription" in t:
        return KIND_SUBSCRIPTION
    if t in ("consumable", "non-consumable"):
        return KIND_ONE_TIME
    return None


def purchase_from_transaction(payload: dict, renewal: dict | None = None,
                              *, entitled: bool | None = None,
                              status: str | None = None) -> VerifiedPurchase:
    """A decoded Apple JWSTransactionDecodedPayload as a VerifiedPurchase."""
    from app.services.subscriptions import money_fields_from_apple
    money = money_fields_from_apple(payload, renewal)
    expires = _ms_to_iso(payload.get("expiresDate"))
    if entitled is None:
        revoked = payload.get("revocationDate") is not None
        if expires:
            entitled = not revoked and expires > datetime.now(timezone.utc).isoformat()
        else:
            entitled = not revoked
    ars = money.get("auto_renew_status")
    return VerifiedPurchase(
        store=APPLE,
        product_id=payload.get("productId"),
        purchase_id=payload.get("originalTransactionId"),
        transaction_id=payload.get("transactionId"),
        kind=_kind(payload),
        entitled=bool(entitled),
        environment=payload.get("environment"),
        expires_at=expires,
        purchased_at=_ms_to_iso(payload.get("purchaseDate")),
        auto_renew=None if ars is None else bool(ars),
        is_trial=money.get("offer_discount_type") == "FREE_TRIAL",
        is_test=payload.get("environment") not in (None, "Production"),
        price_paid=money.get("price_paid"),
        currency=money.get("currency"),
        app_ref=payload.get("bundleId"),
        account_ref=(payload.get("appAccountToken") or None),
        status=status,
        raw=payload,
    )


class AppleProvider(StoreProvider):
    store = APPLE

    def is_configured(self) -> bool:
        # A JWS verifies against the bundled Apple root with no credential,
        # so Apple is always on. The Server API lookup has its own switch.
        return True

    def lookup_configured(self) -> bool:
        from app.services import app_store_server_api
        return app_store_server_api.is_configured()

    async def verify_purchase(self, claim: PurchaseClaim) -> VerifiedPurchase:
        from app.config import get_settings
        from app.services import receipt_verification as rv
        settings = get_settings()
        if claim.token:
            try:
                payload = rv.verify_signed_transaction(
                    claim.token, rv.allowed_bundle_ids(settings))
            except Exception as e:  # AppleJWSError and anything the decoder raises
                raise StoreError("signature_rejected", str(e)) from e
            return purchase_from_transaction(payload)
        if claim.purchase_id:
            if not self.lookup_configured():
                raise StoreError("lookup_not_configured",
                                 "App Store Server API is not provisioned")
            from app.services import app_store_server_api
            state = await app_store_server_api.get_subscription_state(claim.purchase_id)
            if not state:
                raise StoreError("not_found", "Apple has no active record for this id")
            if state.get("bundle_id") not in rv.allowed_bundle_ids(settings):
                raise StoreError("foreign_bundle", f"bundle {state.get('bundle_id')!r}")
            return VerifiedPurchase(
                store=APPLE,
                product_id=state.get("product_id"),
                purchase_id=state.get("original_transaction_id"),
                transaction_id=state.get("transaction_id"),
                kind=KIND_SUBSCRIPTION,
                entitled=bool(state.get("entitled")),
                environment=state.get("environment"),
                expires_at=state.get("expires_at"),
                purchased_at=state.get("original_purchase_date"),
                auto_renew=(None if state.get("auto_renew_status") is None
                            else bool(state.get("auto_renew_status"))),
                is_trial=state.get("offer_discount_type") == "FREE_TRIAL",
                is_test=state.get("environment") != "Production",
                price_paid=state.get("price_paid"),
                currency=state.get("currency"),
                app_ref=state.get("bundle_id"),
                status=str(state.get("status")),
                raw={k: v for k, v in state.items() if k != "transactions"},
            )
        raise StoreError("missing_token", "neither a signed transaction nor an id")

    async def parse_notification(self, body: bytes | dict, headers: dict | None = None
                                 ) -> StoreNotification:
        from app.config import get_settings
        from app.services.apple_notifications import AppleJWSError, decode_notification
        if isinstance(body, (bytes, str)):
            try:
                body = json.loads(body)
            except Exception as e:
                raise StoreError("bad_body", str(e)) from e
        signed = (body or {}).get("signedPayload") if isinstance(body, dict) else None
        if not isinstance(signed, str):
            raise StoreError("bad_body", "no signedPayload")
        try:
            n = decode_notification(signed, get_settings().apple_bundle_id)
        except AppleJWSError as e:
            raise StoreError("signature_rejected", str(e)) from e
        data = n.get("data") or {}
        txn = data.get("signedTransactionInfo")
        txn = txn if isinstance(txn, dict) else {}
        return StoreNotification(
            store=APPLE,
            event=apple_event(n.get("notificationType"), n.get("subtype")),
            raw_type=n.get("notificationType") or "",
            subtype=n.get("subtype") or None,
            app_ref=data.get("bundleId"),
            purchase_id=txn.get("originalTransactionId"),
            product_id=txn.get("productId"),
            account_ref=txn.get("appAccountToken") or None,
            kind=_kind(txn),
            event_time=_ms_to_iso(n.get("signedDate")),
            is_test=data.get("environment") not in (None, "Production"),
            raw=n,
        )

    def status(self) -> dict:
        return {"store": APPLE, "configured": True,
                "lookup_configured": self.lookup_configured()}
