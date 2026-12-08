"""Google Play purchases: verification, RTDN, and staying dark.

Every HTTP call goes to an httpx.MockTransport that answers as Google's API
does (shapes from the Play Developer API reference pages cited in
app/services/stores/google_play.py) and records what it was asked, so the
tests can assert on what we SENT Google as well as on what we stored.
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import time
from contextlib import contextmanager

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.services.stores import google_play as gp

PKG = "com.weirtech.n400helper.android"
TR_PKG = "com.weirtech.techrehearsal.android"
SA_EMAIL = "play-verifier@example-project.iam.gserviceaccount.com"
PUSH_EMAIL = "rtdn-push@example-project.iam.gserviceaccount.com"
AUDIENCE = "https://gp.example.test/v1/stores/google_play/notifications"
TOKEN = "gp-purchase-token-1"

REGISTRY = {"default_app": "shouldersurf", "apps": {
    "shouldersurf": {"dir": "shouldersurf", "bundle_id": "com.test.app"},
    "techrehearsal": {
        "dir": "techrehearsal", "bundle_id": "com.weirtech.techrehearsal",
        "entitlement_products": {"com.weirtech.techrehearsal.sub.monthly": "paid"},
        "stores": {"google_play": {"package_name": TR_PKG, "products": {
            "tr_monthly": "com.weirtech.techrehearsal.sub.monthly",
            "ss_pro_on_play": "com.weirtech.shouldersurf.sub.pro.monthly"}}}},
    "n400": {"dir": "n400", "bundle_id": "com.weirtech.n400helper", "purchase_ledger": True,
             "stores": {"google_play": {"package_name": PKG}}},
}}


def _rsa():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SA_KEY = _rsa()
PUSH_KEY = _rsa()
SA_PEM = SA_KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode()
SA_JSON_B64 = base64.b64encode(json.dumps({
    "type": "service_account", "client_email": SA_EMAIL, "private_key": SA_PEM,
    "private_key_id": "sa-kid", "token_uri": gp.TOKEN_URL}).encode()).decode()
_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(PUSH_KEY.public_key()))
JWKS = {"keys": [{**_jwk, "kid": "push-kid", "alg": "RS256", "use": "sig"}]}


class FakeGoogle:
    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.subscriptions: dict[str, dict] = {}
        self.products: dict[tuple[str, str], dict] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        url = str(request.url)
        if url == gp.TOKEN_URL:
            return httpx.Response(200, json={"access_token": "ya29.test", "expires_in": 3600,
                                             "token_type": "Bearer"})
        if url == gp.GOOGLE_JWKS_URL:
            return httpx.Response(200, json=JWKS)
        assert request.headers.get("authorization") == "Bearer ya29.test"
        path = request.url.path
        if path.endswith(":acknowledge"):
            return httpx.Response(200, content=b"")
        if "/purchases/subscriptionsv2/tokens/" in path:
            tok = path.rsplit("/", 1)[1]
            body = self.subscriptions.get(tok)
            return httpx.Response(200, json=body) if body else httpx.Response(404, json={})
        if "/purchases/products/" in path:
            parts = path.split("/")
            pid, tok = parts[-3], parts[-1]
            body = self.products.get((pid, tok))
            return httpx.Response(200, json=body) if body else httpx.Response(404, json={})
        return httpx.Response(500)

    def paths(self):
        return [(r.method, r.url.path) for r in self.calls
                if r.url.host == "androidpublisher.googleapis.com"]


@contextmanager
def _env(**values):
    from app.config import get_settings
    old = {k: os.environ.get(k) for k in values}
    os.environ.update({k: v for k, v in values.items()})
    get_settings.cache_clear()
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()


@pytest.fixture
def google(monkeypatch):
    from app.routers import config as config_router
    from app.services import stores
    fake = FakeGoogle()
    monkeypatch.setattr(gp, "_TRANSPORT", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(config_router, "_apps_cache", REGISTRY)
    gp._reset_for_tests()
    stores._reset_for_tests()
    yield fake
    gp._reset_for_tests()


@pytest.fixture
def configured(client, google):
    with _env(CZ_GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_B64=SA_JSON_B64,
              CZ_GOOGLE_PLAY_RTDN_AUDIENCE=AUDIENCE,
              CZ_GOOGLE_PLAY_RTDN_SERVICE_ACCOUNT=PUSH_EMAIL):
        yield google


def _future(days=30):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + days * 86400))


def _sub(product="tr_monthly", state="SUBSCRIPTION_STATE_ACTIVE", expiry=None, account=None,
         ack="ACKNOWLEDGEMENT_STATE_PENDING", **extra):
    body = {"kind": "androidpublisher#subscriptionPurchaseV2", "regionCode": "US",
            "startTime": "2026-12-01T00:00:00Z", "subscriptionState": state,
            "acknowledgementState": ack,
            "lineItems": [{"productId": product, "expiryTime": expiry or _future(),
                           "autoRenewingPlan": {"autoRenewEnabled": True},
                           "latestSuccessfulOrderId": "GPA.1234-5678-9012-34567"}]}
    if account:
        body["externalAccountIdentifiers"] = {"obfuscatedExternalAccountId": account}
    body.update(extra)
    return body


def _rows(db_path, sql, args=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def _verify(client, user, **body):
    payload = {"token": TOKEN, "package_name": TR_PKG, **body}
    return client.post("/v1/stores/google_play/verify", json=payload, headers=user["headers"])


def _push_token(aud=AUDIENCE, email=PUSH_EMAIL, iss="https://accounts.google.com",
                key=PUSH_KEY, verified=True):
    now = int(time.time())
    return jwt.encode({"iss": iss, "aud": aud, "email": email, "email_verified": verified,
                       "iat": now, "exp": now + 600, "sub": "1"},
                      key, algorithm="RS256", headers={"kid": "push-kid"})


def _push(client, dev: dict, token: str | None = "default"):
    body = {"message": {"data": base64.b64encode(json.dumps(dev).encode()).decode(),
                        "messageId": "m1"},
            "subscription": "projects/p/subscriptions/play-rtdn"}
    headers = {}
    if token == "default":
        token = _push_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return client.post("/v1/stores/google_play/notifications", json=body, headers=headers)


def _sub_note(ntype, token=TOKEN, pkg=TR_PKG):
    return {"version": "1.0", "packageName": pkg, "eventTimeMillis": str(int(time.time() * 1000)),
            "subscriptionNotification": {"version": "1.0", "notificationType": ntype,
                                         "purchaseToken": token}}


# --- dark by default -------------------------------------------------------

def test_without_a_credential_everything_is_disabled_and_nothing_is_called(
        client, google, free_user, tmp_db_path):
    r = _verify(client, free_user)
    assert r.status_code == 503 and r.json()["error"] == "store_disabled"
    r = _push(client, _sub_note(4))
    assert r.status_code == 503 and r.json()["error"] == "store_disabled"
    assert google.calls == []
    assert _rows(tmp_db_path, "SELECT * FROM app_entitlements") == []
    st = client.get("/webhooks/admin/stores", headers={"X-Admin-Key": "test-admin-key"}).json()
    gp_status = next(s for s in st["stores"] if s["store"] == "google_play")
    assert gp_status["configured"] is False and gp_status["notifications_configured"] is False


def test_a_key_without_push_auth_keeps_the_push_endpoint_disabled(client, google, free_user):
    with _env(CZ_GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_B64=SA_JSON_B64):
        r = _push(client, _sub_note(4))
    assert r.status_code == 503 and r.json()["error"] == "store_disabled"
    assert google.calls == []


def test_apple_and_unknown_stores_are_not_served_here(client, free_user):
    r = client.post("/v1/stores/apple/verify", json={"token": "t", "package_name": "p"},
                    headers=free_user["headers"])
    assert r.status_code == 400 and r.json()["error"] == "use_apple_routes"
    r = client.post("/v1/stores/steam/verify", json={"token": "t", "package_name": "p"},
                    headers=free_user["headers"])
    assert r.status_code == 404


# --- verify ----------------------------------------------------------------

def test_an_active_app_plan_is_granted_and_acknowledged(configured, client, free_user,
                                                        tmp_db_path):
    configured.subscriptions[TOKEN] = _sub()
    r = _verify(client, free_user, product_id="tr_monthly")
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["verified"], j["granted"], j["app"], j["acknowledged"]) == (
        True, True, "techrehearsal", True)
    assert j["entitlement"]["entitlement"] == "paid"
    rows = _rows(tmp_db_path, "SELECT * FROM app_entitlements")
    assert len(rows) == 1
    row = rows[0]
    assert (row["store"], row["app_id"], row["user_id"], row["original_transaction_id"],
            row["product_id"], row["status"], row["transaction_id"]) == (
        "google_play", "techrehearsal", free_user["user_id"], TOKEN,
        "com.weirtech.techrehearsal.sub.monthly", "active", "GPA.1234-5678-9012-34567")
    assert configured.paths() == [
        ("GET", f"/androidpublisher/v3/applications/{TR_PKG}/purchases/subscriptionsv2/tokens/{TOKEN}"),
        ("POST", f"/androidpublisher/v3/applications/{TR_PKG}/purchases/subscriptions/tr_monthly/tokens/{TOKEN}:acknowledge"),
        # The charge read (test_store_plan_charges.py); this fake has no orders.
        ("GET", f"/androidpublisher/v3/applications/{TR_PKG}/orders/GPA.1234-5678-9012-34567"),
    ]
    assert j["charge"] == "none"


def test_the_token_exchange_is_a_signed_service_account_jwt(configured, client, free_user):
    configured.subscriptions[TOKEN] = _sub()
    _verify(client, free_user)
    exch = next(r for r in configured.calls if str(r.url) == gp.TOKEN_URL)
    form = dict(x.split("=", 1) for x in exch.content.decode().split("&"))
    assert form["grant_type"] == "urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer"
    claims = jwt.decode(form["assertion"], SA_KEY.public_key(), algorithms=["RS256"],
                        audience=gp.TOKEN_URL)
    assert claims["iss"] == SA_EMAIL and claims["scope"] == gp.SCOPE
    assert claims["exp"] - claims["iat"] <= 3600


def test_an_unregistered_package_is_refused_before_asking_google(configured, client, free_user):
    r = _verify(client, free_user, package_name="com.someone.else")
    assert r.status_code == 400 and r.json()["error"] == "unknown_package"
    assert configured.paths() == []


def test_a_tier_product_is_verified_but_never_granted_or_acknowledged(
        configured, client, free_user, tmp_db_path):
    configured.subscriptions[TOKEN] = _sub(product="ss_pro_on_play")
    j = _verify(client, free_user).json()
    assert (j["verified"], j["granted"], j["reason"], j["mapping"]["tier"]) == (
        True, False, "tier_not_enabled_for_store", "pro")
    assert _rows(tmp_db_path, "SELECT tier FROM users WHERE id = ?",
                 (free_user["user_id"],))[0]["tier"] == "free"
    assert not any(p.endswith(":acknowledge") for _, p in configured.paths())


def test_an_unmapped_product_grants_nothing(configured, client, free_user, tmp_db_path):
    configured.subscriptions[TOKEN] = _sub(product="com.weirtech.techrehearsal.sub.monthly")
    j = _verify(client, free_user).json()
    assert (j["granted"], j["reason"]) == (False, "unknown_product")
    assert _rows(tmp_db_path, "SELECT * FROM app_entitlements") == []


@pytest.mark.parametrize("state,expiry,entitled", [
    ("SUBSCRIPTION_STATE_EXPIRED", "2020-01-01T00:00:00Z", False),
    ("SUBSCRIPTION_STATE_ON_HOLD", None, False),
    ("SUBSCRIPTION_STATE_PENDING", None, False),
    ("SUBSCRIPTION_STATE_CANCELED", None, True),               # paid through expiry
    ("SUBSCRIPTION_STATE_CANCELED", "2020-01-01T00:00:00Z", False),
    ("SUBSCRIPTION_STATE_IN_GRACE_PERIOD", None, True),
])
def test_entitlement_by_subscription_state(state, expiry, entitled):
    vp = gp.subscription_purchase(_sub(state=state, expiry=expiry), token=TOKEN, package=TR_PKG)
    assert vp.entitled is entitled


def test_an_expired_subscription_is_not_granted(configured, client, free_user, tmp_db_path):
    configured.subscriptions[TOKEN] = _sub(state="SUBSCRIPTION_STATE_EXPIRED",
                                           expiry="2020-01-01T00:00:00Z")
    j = _verify(client, free_user).json()
    assert (j["granted"], j["reason"]) == (False, "not_entitled")
    assert _rows(tmp_db_path, "SELECT * FROM app_entitlements") == []


def test_a_token_google_does_not_know_is_404(configured, client, free_user):
    r = _verify(client, free_user)
    assert r.status_code == 404 and r.json()["error"] == "not_found"


def test_a_ledger_app_one_time_purchase_is_recorded_not_granted(
        configured, client, free_user, tmp_db_path):
    configured.products[("com.weirtech.n400helper.application", TOKEN)] = {
        "kind": "androidpublisher#productPurchase", "purchaseTimeMillis": "1764547200000",
        "purchaseState": 0, "consumptionState": 0, "orderId": "GPA.9", "purchaseType": 0,
        "acknowledgementState": 0, "productId": "com.weirtech.n400helper.application"}
    j = _verify(client, free_user, package_name=PKG, kind="one_time",
                product_id="com.weirtech.n400helper.application").json()
    assert (j["granted"], j["recorded"], j["app"]) == (False, "recorded", "n400")
    rows = _rows(tmp_db_path, "SELECT * FROM app_purchases")
    assert [(r["store"], r["app_id"], r["transaction_id"], r["environment"]) for r in rows] == [
        ("google_play", "n400", "GPA.9", "Sandbox")]
    assert not any(p.endswith(":acknowledge") for _, p in configured.paths())


def test_an_upgrade_ends_the_linked_plan(configured, client, free_user, tmp_db_path):
    configured.subscriptions["old-token"] = _sub()
    _verify(client, free_user, token="old-token")
    configured.subscriptions[TOKEN] = _sub(linkedPurchaseToken="old-token")
    _verify(client, free_user)
    got = {r["original_transaction_id"]: r["status"]
           for r in _rows(tmp_db_path, "SELECT * FROM app_entitlements")}
    assert got == {"old-token": "expired", TOKEN: "active"}


# --- RTDN ------------------------------------------------------------------

@pytest.mark.parametrize("token", [
    None,
    "not-a-jwt",
    "wrong-aud",
    "wrong-email",
    "wrong-iss",
    "unverified",
    "wrong-key",
])
def test_a_push_we_cannot_authenticate_is_refused(configured, client, tmp_db_path, token):
    tokens = {
        "wrong-aud": _push_token(aud="https://elsewhere.test"),
        "wrong-email": _push_token(email="someone@else.iam.gserviceaccount.com"),
        "wrong-iss": _push_token(iss="https://evil.test"),
        "unverified": _push_token(verified=False),
        "wrong-key": _push_token(key=_rsa()),
    }
    configured.subscriptions[TOKEN] = _sub(account="test-free-user")
    r = _push(client, _sub_note(4), token=tokens.get(token, token))
    assert r.status_code == 401, (token, r.text)
    assert _rows(tmp_db_path, "SELECT * FROM app_entitlements") == []
    assert configured.paths() == []


def test_a_purchase_notification_creates_the_plan_from_the_account_id(
        configured, client, free_user, tmp_db_path):
    configured.subscriptions[TOKEN] = _sub(account=free_user["user_id"].upper())
    r = _push(client, _sub_note(4))
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "entitlement_active"
    row = _rows(tmp_db_path, "SELECT * FROM app_entitlements")[0]
    assert (row["user_id"], row["store"], row["status"], row["source"]) == (
        free_user["user_id"], "google_play", "active", "google_play_notification")
    # Google's guidance: re-read the purchase, never act on the push alone.
    assert configured.paths()[0][1].endswith(f"/subscriptionsv2/tokens/{TOKEN}")


def test_an_expiry_notification_ends_the_plan(configured, client, free_user, tmp_db_path):
    configured.subscriptions[TOKEN] = _sub()
    _verify(client, free_user)
    configured.subscriptions[TOKEN] = _sub(state="SUBSCRIPTION_STATE_EXPIRED",
                                           expiry="2020-01-01T00:00:00Z")
    assert _push(client, _sub_note(13)).json()["action"] == "entitlement_expired"
    assert _rows(tmp_db_path, "SELECT status FROM app_entitlements")[0]["status"] == "expired"


def test_a_voided_purchase_refunds_the_plan(configured, client, free_user, tmp_db_path):
    configured.subscriptions[TOKEN] = _sub()
    _verify(client, free_user)
    dev = {"version": "1.0", "packageName": TR_PKG, "eventTimeMillis": "1",
           "voidedPurchaseNotification": {"purchaseToken": TOKEN, "orderId": "GPA.1",
                                          "productType": 1, "refundType": 1}}
    assert _push(client, dev).json()["action"] == "entitlement_refunded"
    assert _rows(tmp_db_path, "SELECT status FROM app_entitlements")[0]["status"] == "refunded"
    # A later renewal push cannot bring a refunded plan back.
    assert _push(client, _sub_note(2)).json()["action"] == "ignored"


def test_test_and_unknown_app_notifications_are_acknowledged_and_ignored(
        configured, client, tmp_db_path):
    r = _push(client, {"version": "1.0", "packageName": TR_PKG, "eventTimeMillis": "1",
                       "testNotification": {"version": "1.0"}})
    assert r.status_code == 200 and r.json()["action"] == "test"
    r = _push(client, _sub_note(4, pkg="com.unknown.app"))
    assert r.status_code == 200 and r.json()["reason"] == "unknown_app"
    assert configured.paths() == []


@pytest.mark.parametrize("ntype,name,event", [
    (1, "SUBSCRIPTION_RECOVERED", "recovered"), (2, "SUBSCRIPTION_RENEWED", "renewed"),
    (3, "SUBSCRIPTION_CANCELED", "canceled"), (4, "SUBSCRIPTION_PURCHASED", "purchased"),
    (5, "SUBSCRIPTION_ON_HOLD", "on_hold"), (6, "SUBSCRIPTION_IN_GRACE_PERIOD", "grace_period"),
    (12, "SUBSCRIPTION_REVOKED", "revoked"), (13, "SUBSCRIPTION_EXPIRED", "expired"),
    (99, "SUBSCRIPTION_99", "other"),
])
def test_rtdn_type_mapping(ntype, name, event):
    n = gp.developer_notification(_sub_note(ntype))
    assert (n.raw_type, n.event, n.purchase_id, n.app_ref) == (name, event, TOKEN, TR_PKG)
