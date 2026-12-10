"""Purchase routes for stores other than Apple.

    POST /v1/stores/{store}/verify         a signed-in client asks us to verify
                                           a purchase it just made or restored
    POST /v1/stores/{store}/notifications  the store's server-to-server push
                                           (Google RTDN via Pub/Sub, Amazon
                                           RTN via SNS)
    POST /v1/stores/{store}/ledger-lookup  a ledger app asks whether a live
                                           purchase exists for its own
                                           account token (restore); Apple
                                           and Google Play
    GET  /webhooks/admin/stores            per-store configured / disabled

Apple is NOT served here: /v1/verify-receipt and /v1/apple-notifications are
unchanged, and `store=apple` on verify and notifications answers 400 pointing
at them. ledger-lookup is the exception: it only reads app_purchases, where
Apple's ledger rows already live (store 'apple'), so it serves both.

DARK BY DEFAULT. A store with no credential answers 503 with
{"error": "store_disabled"} and reads or writes nothing, so shipping this
changes no behavior until a credential is provisioned. ledger-lookup calls no
store and needs no credential: with none, Google Play simply has no rows.
"""
from __future__ import annotations

import logging

import aiosqlite
from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import UserRecord
from app.services import stores
from app.services.stores import apply as store_apply
from app.services.stores import catalog

logger = logging.getLogger("ghostpour.routers.stores")

router = APIRouter()
admin_router = APIRouter()


class StoreVerifyRequest(BaseModel):
    # Google Play: the purchase token. Amazon: the receipt id.
    token: str
    # Google Play: the app's package name. Amazon: the app's package name too.
    package_name: str
    product_id: str | None = None
    # "subscription" (default) or "one_time".
    kind: str | None = None
    # Amazon only: the Amazon user id RVS needs beside the receipt id.
    store_user_id: str | None = None


def _disabled(store: str) -> JSONResponse:
    return JSONResponse(status_code=503, content={
        "error": "store_disabled", "store": store,
        "message": f"{store} purchases are not enabled on this server"})


def _resolve(store_param: str):
    key = stores.normalize_store(store_param)
    if key is None:
        return None, JSONResponse(status_code=404, content={
            "error": "unknown_store", "store": store_param})
    if key == stores.APPLE:
        return None, JSONResponse(status_code=400, content={
            "error": "use_apple_routes", "store": key,
            "message": "Apple purchases use /v1/verify-receipt and /v1/apple-notifications"})
    provider = stores.get_provider(key)
    if provider is None:
        return None, _disabled(key)
    return provider, None


_STATUS_FOR_REASON = {
    "missing_token": 400, "missing_product": 400, "invalid_purchase": 400,
    "unknown_package": 400, "not_found": 404, "store_auth_failed": 502,
    "store_unavailable": 503, "store_throttled": 503,
}


@router.post("/stores/{store}/verify")
async def verify_store_purchase(
    store: str,
    body: StoreVerifyRequest,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    provider, error = _resolve(store)
    if error is not None:
        return error
    if not provider.is_configured():
        return _disabled(provider.store)
    claim = stores.PurchaseClaim(
        store=provider.store, product_id=body.product_id, token=body.token,
        app_ref=body.package_name, account_ref=body.store_user_id,
        kind=("one_time" if (body.kind or "").lower() in ("one_time", "onetime", "inapp", "product")
              else "subscription"))
    try:
        purchase = await provider.verify_purchase(claim)
    except stores.StoreNotConfigured:
        return _disabled(provider.store)
    except stores.StoreError as e:
        logger.warning("store_verify_refused store=%s reason=%s user=%s",
                       provider.store, e.reason, user.id)
        return JSONResponse(status_code=_STATUS_FOR_REASON.get(e.reason, 400), content={
            "error": e.reason, "store": provider.store, "verified": False})

    app_id = catalog.app_for_store_ref(provider.store, purchase.app_ref)
    mapping = provider.map_product(purchase.product_id)
    result = await store_apply.grant_verified(
        db, user_id=user.id, purchase=purchase, mapping=mapping, app_id=app_id)
    acknowledged = purchase.acknowledged
    if result.get("granted") and hasattr(provider, "acknowledge"):
        acknowledged = await provider.acknowledge(purchase)
    if result.get("granted"):
        result["charge"] = await _record_charge(db, provider, mapping.app_id, purchase, mapping)
    ledger = bool(app_id and catalog.is_ledger_app(app_id))
    if ledger and result.get("recorded"):
        result["charge"] = await _record_ledger_price(db, provider, app_id, purchase)
    logger.info("store_verify store=%s app=%s product=%s kind=%s granted=%s reason=%s",
                provider.store, app_id, purchase.product_id, mapping.kind,
                result.get("granted"), result.get("reason"))
    out = {
        "store": provider.store,
        "verified": True,
        "app": app_id,
        "product_id": purchase.product_id,
        "mapping": {"kind": mapping.kind, "tier": mapping.tier, "app": mapping.app_id,
                    "plan": mapping.plan},
        "purchase": {k: v for k, v in purchase.as_dict().items()
                     if k not in ("account_ref",)},
        "acknowledged": acknowledged,
        **result,
    }
    if ledger:
        # Rule 4, check the echo: the account token exactly as the ledger
        # row holds it (lowercased), so the client can compare it with the
        # one it set. None when no row was written (not entitled).
        row = (await store_apply.ledger_row(db, app_id=app_id, purchase=purchase)
               if result.get("recorded") else None)
        out["app_account_token"] = (row or {}).get("app_account_token")
    return out


async def _record_charge(db, provider, app_id, purchase, mapping) -> str:
    """The charge row for a granted app plan, from what the store says was
    paid. Best effort: a store with no price API (Amazon) or a refused read
    records nothing and never fails the grant."""
    if not hasattr(provider, "order_charge"):
        return "none"
    try:
        charge = await provider.order_charge(purchase)
        return await store_apply.record_charge(
            db, app_id=app_id, purchase=purchase, mapping=mapping, charge=charge)
    except Exception:  # noqa: BLE001 (bookkeeping never fails a purchase)
        logger.exception("store_charge_record_failed store=%s app=%s", provider.store, app_id)
        return "none"


async def _record_ledger_price(db, provider, app_id, purchase) -> str:
    """The price on a ledger app's row, from the store's order. Best effort,
    like _record_charge: a refused or failed read leaves price_milli NULL
    and never fails the verify. A row that already has a price is not
    asked about again."""
    if not hasattr(provider, "order_charge"):
        return "none"
    try:
        row = await store_apply.ledger_row(db, app_id=app_id, purchase=purchase)
        if row is None or row.get("price_milli") is not None:
            return "none"
        charge = await provider.order_charge(purchase)
        return await store_apply.record_ledger_price(
            db, app_id=app_id, purchase=purchase, charge=charge)
    except Exception:  # noqa: BLE001 (bookkeeping never fails a purchase)
        logger.exception("store_ledger_price_failed store=%s app=%s", provider.store, app_id)
        return "none"


@router.post("/stores/{store}/notifications")
async def store_notification(
    store: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
):
    """A store's server push. Status codes are chosen for the sender's retry
    rules: 2xx means "handled, do not resend", which is also the answer for
    a notification about an app we do not serve (resending cannot help);
    401 for a push we cannot authenticate; 503 for disabled or for a store
    API we could not reach, so the store tries again later."""
    provider, error = _resolve(store)
    if error is not None:
        return error
    raw = await request.body()
    try:
        note = await provider.parse_notification(raw, dict(request.headers))
    except stores.StoreNotConfigured:
        return _disabled(provider.store)
    except stores.StoreError as e:
        logger.warning("store_notification_refused store=%s reason=%s detail=%s",
                       provider.store, e.reason, e)
        code = 401 if e.reason == "unauthenticated" else (
            503 if e.reason in ("store_unavailable",) else 400)
        return JSONResponse(status_code=code, content={"error": e.reason, "store": provider.store})

    if note.event == stores.base.EVENT_TEST:
        logger.info("store_notification_test store=%s app_ref=%s", provider.store, note.app_ref)
        return {"status": "received", "action": "test"}

    app_id = catalog.app_for_store_ref(provider.store, note.app_ref)
    if app_id is None:
        logger.warning("store_notification_unknown_app store=%s app_ref=%r type=%s",
                       provider.store, note.app_ref, note.raw_type)
        return {"status": "received", "action": "skipped", "reason": "unknown_app"}

    purchase = None
    can_reread = note.purchase_id and not (
        note.kind == stores.base.KIND_ONE_TIME and not note.product_id)
    if can_reread and note.event != stores.base.EVENT_REFUNDED:
        try:
            purchase = await provider.verify_purchase(stores.PurchaseClaim(
                store=provider.store, token=note.purchase_id, app_ref=note.app_ref,
                product_id=note.product_id, kind=note.kind, account_ref=note.account_ref))
        except stores.StoreError as e:
            # The store says the purchase is gone (Amazon 410 means "treat it
            # as canceled"): carry on with no purchase, which ends the plan.
            if e.reason not in ("not_found", "invalid_purchase", "receipt_canceled"):
                logger.warning("store_notification_reread_failed store=%s reason=%s",
                               provider.store, e.reason)
                return JSONResponse(status_code=503, content={
                    "error": e.reason, "store": provider.store})
    mapping = provider.map_product((purchase.product_id if purchase else None) or note.product_id)
    result = await store_apply.apply_notification(
        db, note=note, app_id=app_id, purchase=purchase, mapping=mapping)
    if (result.get("action") == "entitlement_active" and purchase is not None
            and hasattr(provider, "acknowledge")):
        await provider.acknowledge(purchase)
    if result.get("action") == "entitlement_active" and purchase is not None:
        # A renewal carries a new order id, so each charge lands once.
        await _record_charge(db, provider, app_id, purchase, mapping)
    if str(result.get("action") or "").startswith("ledger_") and purchase is not None:
        await _record_ledger_price(db, provider, app_id, purchase)
    logger.info("store_notification store=%s app=%s type=%s event=%s -> %s",
                provider.store, app_id, note.raw_type, note.event, result)
    return {"status": "received", "event": note.event, **result}


# --- ledger lookup (restore) -----------------------------------------------
#
# A ledger app's client unlocks itself, so after a reinstall it asks whether
# a purchase exists for the account token it sets on every purchase (N-400:
# a hash of the applicant's A-Number). The answer is a yes or no and the
# product, nothing else: no dates, no price, no ids, so the route cannot be
# used to learn anything about a row beyond its existence. Rate limited per
# signed-in user and per client IP, because the token space is the thing a
# caller would otherwise be free to walk. The token is never logged, and
# the live log ring redacts any body key containing "token".

LEDGER_LOOKUP_STORES = ("apple", "google_play")
LEDGER_LOOKUP_PER_USER_PER_HOUR = 10
LEDGER_LOOKUP_PER_IP_PER_HOUR = 30
_HOUR = 3600.0
_MAX_ACCOUNT_TOKEN_LEN = 256


def _lookup_rate_limited(request: Request, user_id: str) -> JSONResponse | None:
    """Per user and per IP, both looked at before a slot is taken in either
    (the Help Ask pattern), so a refused call counts against neither."""
    from app.routers.telemetry import _ip_hash
    from app.services.client_ip import client_ip
    limiter = request.app.state.rate_limiter
    limits = [(f"ledger_lookup:user:h:{user_id}", LEDGER_LOOKUP_PER_USER_PER_HOUR, "user_hour")]
    ip_h = _ip_hash(client_ip(request))
    if ip_h:
        limits.append((f"ledger_lookup:ip:h:{ip_h}", LEDGER_LOOKUP_PER_IP_PER_HOUR, "ip_hour"))
    refused = [(retry, name) for key, limit, name in limits
               for ok, retry in [limiter.peek(key, limit, _HOUR)] if not ok]
    if refused:
        retry_after, name = max(refused)
        return JSONResponse(status_code=429, headers={"Retry-After": str(retry_after)}, content={
            "error": "rate_limited", "retry_after": retry_after, "limit": name})
    for key, limit, _ in limits:
        limiter.check(key, limit, _HOUR)
    return None


@router.post("/stores/{store}/ledger-lookup")
async def ledger_lookup(
    store: str,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """{"exists": bool, "product_id": str | null} for a live (not revoked)
    purchase of the calling app, in this store, with this account token.
    The body is read by hand rather than through a model so a malformed
    body is a plain 400 that never echoes the token back."""
    from app.services.app_claim import known
    key = stores.normalize_store(store)
    if key not in LEDGER_LOOKUP_STORES:
        return JSONResponse(status_code=404, content={"error": "unknown_store", "store": store})
    app_id = known(getattr(request.state, "app_id", None))
    if not app_id or not catalog.is_ledger_app(app_id):
        return JSONResponse(status_code=404, content={"error": "not_a_ledger_app"})
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 (any unreadable body is the same 400)
        body = None
    token = body.get("app_account_token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token.strip() or len(token) > _MAX_ACCOUNT_TOKEN_LEN:
        return JSONResponse(status_code=400, content={"error": "invalid_request"})
    limited = _lookup_rate_limited(request, user.id)
    if limited is not None:
        logger.warning("ledger_lookup_rate_limited app=%s store=%s user=%s",
                       app_id, key, user.id)
        return limited
    # store is NOT NULL DEFAULT 'apple' on app_purchases, so a row written
    # before the column existed reads 'apple' and plain equality matches it.
    row = await (await db.execute(
        "SELECT product_id FROM app_purchases "
        "WHERE app_id = ? AND store = ? AND app_account_token = ? AND revoked_at IS NULL "
        "ORDER BY COALESCE(purchased_at, recorded_at) DESC LIMIT 1",
        (app_id, key, token.strip().lower()))).fetchone()
    logger.info("ledger_lookup app=%s store=%s exists=%s", app_id, key, row is not None)
    return {"exists": row is not None, "product_id": row["product_id"] if row else None}


@admin_router.get("/admin/stores")
async def admin_store_status(request: Request, x_admin_key: str = Header(...)):
    """Which stores are live on this server, and which apps each serves.
    Never returns a credential."""
    from app.routers.webhooks import _verify_admin
    _verify_admin(request, x_admin_key)
    out = []
    for s in stores.status():
        refs = catalog.store_app_refs(s["store"])
        out.append({**s, "apps": sorted(set(refs.values()))})
    return {"stores": out}
