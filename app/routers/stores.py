"""Purchase routes for stores other than Apple.

    POST /v1/stores/{store}/verify         a signed-in client asks us to verify
                                           a purchase it just made or restored
    POST /v1/stores/{store}/notifications  the store's server-to-server push
                                           (Google RTDN via Pub/Sub, Amazon
                                           RTN via SNS)
    GET  /webhooks/admin/stores            per-store configured / disabled

Apple is NOT served here: /v1/verify-receipt and /v1/apple-notifications are
unchanged, and `store=apple` on these routes answers 400 pointing at them.

DARK BY DEFAULT. A store with no credential answers 503 with
{"error": "store_disabled"} and reads or writes nothing, so shipping this
changes no behavior until a credential is provisioned.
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
    logger.info("store_verify store=%s app=%s product=%s kind=%s granted=%s reason=%s",
                provider.store, app_id, purchase.product_id, mapping.kind,
                result.get("granted"), result.get("reason"))
    return {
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
    logger.info("store_notification store=%s app=%s type=%s event=%s -> %s",
                provider.store, app_id, note.raw_type, note.event, result)
    return {"status": "received", "event": note.event, **result}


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
