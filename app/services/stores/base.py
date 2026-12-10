"""The store-agnostic purchase contract.

GhostPour sold through one store (Apple) for its whole life, so "a purchase"
meant "an Apple transaction" everywhere: the column names, the webhook, the
verify-receipt body. This module is the seam that lets a second store plug in
without touching those Apple paths. A store provider does three jobs and no
others:

    verify_purchase      ask the store (or check its signature) whether a
                         purchase the client names is real, and normalise it
    parse_notification   authenticate and decode the store's server-to-server
                         notification, and normalise it
    map_product          say what a store product id buys here (a tier, an
                         unlock, an app's own plan, or a ledger row)

Everything a provider returns is one of the dataclasses below, so a caller
never branches on which store it is talking to except to pick the provider.

Store ids are the strings written to the `store` column on purchase and
subscription rows. They are permanent once a row carries them, so they are
spelled once, here.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

APPLE = "apple"
GOOGLE_PLAY = "google_play"
AMAZON = "amazon"
STORES = (APPLE, GOOGLE_PLAY, AMAZON)

# What the `store` column holds on a row written before the column existed.
# Every such row is Apple's, because Apple was the only store.
DEFAULT_STORE = APPLE

# Normalised lifecycle events. Each provider maps its store's own vocabulary
# onto these; the raw value always rides along in `raw_type`.
EVENT_PURCHASED = "purchased"          # first purchase of a subscription or one-time product
EVENT_RENEWED = "renewed"
EVENT_RECOVERED = "recovered"          # back to active after a billing problem
EVENT_CANCELED = "canceled"            # auto-renew turned off; still entitled until expiry
EVENT_RENEWAL_ON = "renewal_on"
EVENT_BILLING_RETRY = "billing_retry"
EVENT_GRACE = "grace_period"
EVENT_ON_HOLD = "on_hold"
EVENT_PAUSED = "paused"
EVENT_EXPIRED = "expired"
EVENT_REVOKED = "revoked"
EVENT_REFUNDED = "refunded"
EVENT_CHANGED = "changed"              # plan / product change
EVENT_TEST = "test"
EVENT_OTHER = "other"

# Product kinds as the store sees them.
KIND_SUBSCRIPTION = "subscription"
KIND_ONE_TIME = "one_time"


class StoreError(Exception):
    """A store refused, or could not be asked. `reason` is a short stable
    code safe to return to a client or log; the message may carry detail."""

    def __init__(self, reason: str, message: str | None = None):
        super().__init__(message or reason)
        self.reason = reason


class StoreNotConfigured(StoreError):
    """The provider has no credential. Callers answer with a clear disabled
    response and change nothing."""

    def __init__(self, store: str):
        super().__init__("store_not_configured", f"{store} is not configured on this server")
        self.store = store


def normalize_store(value: object) -> str | None:
    """A known store id, or None. Case and surrounding space are ignored,
    and the common spellings a client might send are accepted."""
    if not isinstance(value, str):
        return None
    v = value.strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "apple": APPLE, "app_store": APPLE, "appstore": APPLE, "ios": APPLE,
        "google_play": GOOGLE_PLAY, "google": GOOGLE_PLAY, "play": GOOGLE_PLAY,
        "googleplay": GOOGLE_PLAY, "android": GOOGLE_PLAY,
        "amazon": AMAZON, "amazon_appstore": AMAZON, "fire_tv": AMAZON,
        "firetv": AMAZON, "kindle": AMAZON,
    }
    return aliases.get(v)


@dataclass(frozen=True)
class PurchaseClaim:
    """What a client hands us about a purchase. Which fields matter depends
    on the store:

        apple        token = the signed transaction (JWS), or
                     purchase_id = an original transaction id for a lookup
        google_play  token = the purchase token, app_ref = package name,
                     product_id required for a one-time product
        amazon       token = the receipt id, account_ref = the Amazon user id
    """

    store: str
    product_id: str | None = None
    token: str | None = None
    purchase_id: str | None = None
    app_ref: str | None = None
    account_ref: str | None = None
    kind: str | None = None


@dataclass(frozen=True)
class VerifiedPurchase:
    """A purchase as the STORE describes it, never as the client did.

    `purchase_id` is the id that is stable across renewals and that server
    notifications are matched on: Apple's originalTransactionId, Google's
    purchase token, Amazon's receipt id. `transaction_id` is the current
    period's id where the store has one (Apple transactionId, Google order
    id), else the same as `purchase_id`.
    """

    store: str
    product_id: str | None
    purchase_id: str | None
    transaction_id: str | None = None
    kind: str | None = None
    entitled: bool = False
    environment: str | None = None
    expires_at: str | None = None
    purchased_at: str | None = None
    auto_renew: bool | None = None
    is_trial: bool = False
    is_test: bool = False
    price_paid: float | None = None
    currency: str | None = None
    app_ref: str | None = None          # bundle id / package name / Amazon package
    account_ref: str | None = None      # appAccountToken / obfuscatedExternalAccountId / Amazon user id
    acknowledged: bool | None = None    # Google only: unacknowledged purchases are refunded after 3 days
    status: str | None = None           # the store's own state word, for the dashboard
    raw: dict = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d = {k: getattr(self, k) for k in self.__dataclass_fields__ if k != "raw"}
        return d


@dataclass(frozen=True)
class StoreNotification:
    """One server-to-server notification, authenticated and decoded."""

    store: str
    event: str
    raw_type: str
    subtype: str | None = None
    app_ref: str | None = None
    purchase_id: str | None = None      # the token / receipt / original id it is about
    product_id: str | None = None
    account_ref: str | None = None
    kind: str | None = None
    event_time: str | None = None
    # When the store says a refunded or voided purchase was voided (Google
    # voidedTimeMillis), ISO UTC. None when the store did not say.
    voided_at: str | None = None
    is_test: bool = False
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ProductMapping:
    """What one store product id buys on this gateway.

    kind:
        tier        moves users.tier (Shoulder Surf's subscription)
        unlock      a one-time unlock (config/unlocks.yml)
        app_plan    an app's own plan (apps.yml entitlement_products)
        ledger      recorded only (apps.yml purchase_ledger apps)
        unknown     nothing; the caller records and does not grant
    """

    store: str
    product_id: str
    canonical_product_id: str
    kind: str
    tier: str | None = None
    app_id: str | None = None
    plan: str | None = None
    grants: tuple[str, ...] = ()


class StoreProvider(ABC):
    """One store. Implementations must be safe to construct with no
    credentials: `is_configured()` is False and every network method raises
    StoreNotConfigured without doing any I/O."""

    store: str = ""

    @abstractmethod
    def is_configured(self) -> bool: ...

    @abstractmethod
    async def verify_purchase(self, claim: PurchaseClaim) -> VerifiedPurchase:
        """Raise StoreError (or StoreNotConfigured) when the store does not
        vouch for the claim. Never returns an unverified purchase."""

    @abstractmethod
    async def parse_notification(self, body: bytes | dict, headers: dict | None = None
                                 ) -> StoreNotification:
        """Authenticate and decode. Raise StoreError on anything that is not
        provably from the store."""

    def map_product(self, product_id: str | None, *, tier_config=None,
                    apps_registry: dict | None = None) -> ProductMapping:
        from app.services.stores import catalog
        return catalog.map_product(self.store, product_id, tier_config=tier_config,
                                   apps_registry=apps_registry)

    def status(self) -> dict:
        """What the admin dashboard shows for this store. No secrets."""
        return {"store": self.store, "configured": self.is_configured()}
