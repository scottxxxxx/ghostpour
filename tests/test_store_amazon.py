"""Amazon Appstore purchases: RVS verification, SNS-delivered RTN, and
staying dark. All HTTP goes to an httpx.MockTransport that answers as RVS
and SNS do (shapes from the Amazon and AWS pages cited in
app/services/stores/amazon.py)."""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import sqlite3
import time
from contextlib import contextmanager

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from app.services.stores import amazon as az

PKG = "com.weirtech.techrehearsal.firetv"
SECRET = "test-shared-secret"
AMZ_USER = "amzn1.account.TESTUSER"
RECEIPT = "q1YqVbJSyjH28DQ2NDY0NDE0NDcyNTE0MDA="
TOPIC = "arn:aws:sns:us-east-1:123456789012:gp-rtn"
CERT_URL = "https://sns.us-east-1.amazonaws.com/SimpleNotificationService-test.pem"

REGISTRY = {"default_app": "shouldersurf", "apps": {
    "shouldersurf": {"dir": "shouldersurf", "bundle_id": "com.test.app"},
    "techrehearsal": {
        "dir": "techrehearsal",
        "entitlement_products": {"com.weirtech.techrehearsal.sub.monthly": "paid"},
        "stores": {"amazon": {"package_name": PKG, "products": {
            "tr.monthly": "com.weirtech.techrehearsal.sub.monthly",
            "ss.pro": "com.weirtech.shouldersurf.sub.pro.monthly"}}}},
}}


def _cert_and_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sns.amazonaws.com")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=30))
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM), key


CERT_PEM, SNS_KEY = _cert_and_key()


class FakeAmazon:
    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.receipts: dict[str, tuple[int, dict]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        url = str(request.url)
        if url == CERT_URL:
            return httpx.Response(200, content=CERT_PEM)
        if request.url.host == "appstore-sdk.amazon.com":
            parts = request.url.path.split("/")
            secret = parts[parts.index("developer") + 1]
            if secret != SECRET:
                return httpx.Response(496)
            receipt = parts[parts.index("receiptId") + 1]
            code, body = self.receipts.get(receipt, (400, {}))
            return httpx.Response(code, json=body)
        return httpx.Response(500)

    def rvs_paths(self):
        return [r.url.path for r in self.calls if r.url.host == "appstore-sdk.amazon.com"]


@contextmanager
def _env(**values):
    from app.config import get_settings
    old = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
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
def amazon(monkeypatch):
    """Hermetic: whatever an earlier test (or the shell) left in the process
    environment, the Settings cache or the Secret Manager cache, every test
    here starts with Amazon unconfigured. CI on batch D hit a leaked value
    (2026-12-08) and the dark test saw a configured store."""
    from app import secrets as app_secrets
    from app.config import get_settings
    from app.routers import config as config_router
    from app.services import stores
    for var in ("CZ_AMAZON_RVS_SHARED_SECRET", "CZ_AMAZON_RTN_TOPIC_ARNS", "CZ_AMAZON_RVS_SANDBOX"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(app_secrets, "_from_secret_manager", lambda name: "")
    app_secrets.get_secret.cache_clear()
    get_settings.cache_clear()
    fake = FakeAmazon()
    monkeypatch.setattr(az, "_TRANSPORT", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(config_router, "_apps_cache", REGISTRY)
    az._reset_for_tests()
    stores._reset_for_tests()
    yield fake
    az._reset_for_tests()


@pytest.fixture
def configured(client, amazon):
    with _env(CZ_AMAZON_RVS_SHARED_SECRET=SECRET, CZ_AMAZON_RTN_TOPIC_ARNS=TOPIC):
        yield amazon


def _ms(days):
    return int((time.time() + days * 86400) * 1000)


def _receipt(product="tr.monthly", ptype="SUBSCRIPTION", cancel=None, **extra):
    body = {"autoRenewing": cancel is None, "betaProduct": False, "cancelDate": cancel,
            "cancelReason": None, "freeTrialEndDate": None, "gracePeriodEndDate": None,
            "productId": product, "productType": ptype, "purchaseDate": _ms(-3),
            "quantity": 1, "receiptId": RECEIPT, "renewalDate": _ms(27),
            "term": "1 Month", "termSku": product + ".term", "testTransaction": False}
    body.update(extra)
    return body


def _verify(client, user, **body):
    payload = {"token": RECEIPT, "package_name": PKG, "store_user_id": AMZ_USER, **body}
    return client.post("/v1/stores/amazon/verify", json=payload, headers=user["headers"])


def _rows(db_path, sql, args=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def _sns(message: dict | None = None, *, mtype="Notification", topic=TOPIC, version="1",
         cert_url=CERT_URL, key=SNS_KEY, tamper=False, subject=None):
    msg = {"Type": mtype, "MessageId": "6a1b2c3d", "TopicArn": topic,
           "Message": json.dumps(message or {}), "Timestamp": "2026-12-08T10:00:00.000Z",
           "SignatureVersion": version, "SigningCertURL": cert_url}
    if subject is not None:
        msg["Subject"] = subject
    if mtype != "Notification":
        msg.update(Token="confirm-token", SubscribeURL="https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription")
    keys = az._SIGNED_KEYS[mtype]
    s = "".join(f"{k}\n{msg[k]}\n" for k in keys if k in msg)
    algo = hashes.SHA1() if version == "1" else hashes.SHA256()
    msg["Signature"] = base64.b64encode(key.sign(s.encode(), padding.PKCS1v15(), algo)).decode()
    if tamper:
        msg["Message"] = msg["Message"].replace(RECEIPT, RECEIPT + "x")
    return msg


def _rtn(ntype, receipt=RECEIPT, pkg=PKG):
    return {"appPackageName": pkg, "notificationType": ntype, "receiptId": receipt,
            "appUserId": AMZ_USER, "timestamp": int(time.time() * 1000),
            "betaProductTransaction": False}


def _post(client, msg):
    return client.post("/v1/stores/amazon/notifications", content=json.dumps(msg),
                       headers={"Content-Type": "text/plain; charset=UTF-8",
                                "x-amz-sns-message-type": msg.get("Type", "")})


# --- dark by default -------------------------------------------------------

def test_without_a_secret_everything_is_disabled_and_nothing_is_called(
        client, amazon, free_user, tmp_db_path):
    r = _verify(client, free_user)
    assert r.status_code == 503 and r.json()["error"] == "store_disabled"
    r = _post(client, _sns(_rtn("SUBSCRIPTION_PURCHASED")))
    assert r.status_code == 503 and r.json()["error"] == "store_disabled"
    assert amazon.calls == []
    assert _rows(tmp_db_path, "SELECT * FROM app_entitlements") == []


def test_a_secret_without_topics_keeps_notifications_disabled(client, amazon):
    with _env(CZ_AMAZON_RVS_SHARED_SECRET=SECRET):
        r = _post(client, _sns(_rtn("SUBSCRIPTION_PURCHASED")))
    assert r.status_code == 503 and amazon.calls == []


# --- RVS -------------------------------------------------------------------

def test_an_active_subscription_app_plan_is_granted(configured, client, free_user, tmp_db_path):
    configured.receipts[RECEIPT] = (200, _receipt())
    r = _verify(client, free_user)
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["granted"], j["app"], j["entitlement"]["entitlement"]) == (True, "techrehearsal", "paid")
    row = _rows(tmp_db_path, "SELECT * FROM app_entitlements")[0]
    assert (row["store"], row["user_id"], row["original_transaction_id"], row["product_id"],
            row["environment"]) == ("amazon", free_user["user_id"], RECEIPT,
                                    "com.weirtech.techrehearsal.sub.monthly", "Production")
    # Production RVS path, shared secret in the path, nothing else.
    assert configured.rvs_paths() == [
        f"/version/1.0/verifyReceiptId/developer/{SECRET}/user/{AMZ_USER}/receiptId/{RECEIPT}"]


def test_the_sandbox_setting_uses_the_sandbox_path(configured, client, free_user):
    configured.receipts[RECEIPT] = (200, _receipt())
    with _env(CZ_AMAZON_RVS_SANDBOX="true"):
        j = _verify(client, free_user).json()
    assert configured.rvs_paths()[0].startswith("/sandbox/version/1.0/verifyReceiptId/")
    assert j["purchase"]["environment"] == "Sandbox"


def test_the_shared_secret_never_reaches_a_response(configured, client, free_user):
    configured.receipts[RECEIPT] = (200, _receipt())
    for r in (_verify(client, free_user), _verify(client, free_user, token="unknown"),
              client.get("/webhooks/admin/stores", headers={"X-Admin-Key": "test-admin-key"})):
        assert SECRET not in r.text


@pytest.mark.parametrize("code,reason,status", [
    (400, "invalid_purchase", 400), (410, "receipt_canceled", 400), (429, "store_throttled", 503),
    (497, "invalid_purchase", 400), (500, "store_unavailable", 503),
])
def test_rvs_errors(configured, client, free_user, code, reason, status):
    configured.receipts[RECEIPT] = (code, {})
    r = _verify(client, free_user)
    assert (r.status_code, r.json()["error"]) == (status, reason)


def test_a_wrong_secret_is_a_store_auth_failure(client, amazon, free_user):
    amazon.receipts[RECEIPT] = (200, _receipt())
    with _env(CZ_AMAZON_RVS_SHARED_SECRET="wrong"):
        r = _verify(client, free_user)
    assert (r.status_code, r.json()["error"]) == (502, "store_auth_failed")


def test_an_unregistered_package_is_refused_before_asking_amazon(configured, client, free_user):
    r = _verify(client, free_user, package_name="com.other.app")
    assert r.json()["error"] == "unknown_package" and configured.calls == []


def test_a_tier_product_is_verified_never_granted(configured, client, free_user, tmp_db_path):
    configured.receipts[RECEIPT] = (200, _receipt(product="ss.pro"))
    j = _verify(client, free_user).json()
    assert (j["granted"], j["reason"]) == (False, "tier_not_enabled_for_store")
    assert _rows(tmp_db_path, "SELECT * FROM app_entitlements") == []


@pytest.mark.parametrize("receipt,entitled", [
    (dict(), True),
    (dict(cancelDate=_ms(-1)), False),          # cancelled in the past
    (dict(cancelDate=_ms(10)), True),           # auto-renew off: paid through cancelDate
    (dict(productType="ENTITLED", renewalDate=None), True),
    (dict(productType="ENTITLED", renewalDate=None, cancelDate=_ms(10)), False),
])
def test_entitlement_from_a_receipt(receipt, entitled):
    vp = az.receipt_purchase(_receipt(**receipt), package=PKG, user_id=AMZ_USER, sandbox=False)
    assert vp.entitled is entitled
    assert vp.account_ref is None   # Amazon's user id is never offered as an account


# --- RTN over SNS ----------------------------------------------------------

@pytest.mark.parametrize("variant", [
    "tampered", "other_topic", "bad_cert_host", "http_cert", "cert_query", "not_pem",
    "wrong_key", "bad_version",
])
def test_an_sns_message_we_cannot_authenticate_is_refused(configured, client, free_user,
                                                          tmp_db_path, variant):
    configured.receipts[RECEIPT] = (200, _receipt())
    _verify(client, free_user)
    from cryptography.hazmat.primitives.asymmetric import rsa as _rsa
    kwargs = {
        "tampered": dict(tamper=True),
        "other_topic": dict(topic="arn:aws:sns:us-east-1:999999999999:attacker"),
        "bad_cert_host": dict(cert_url="https://sns.us-east-1.amazonaws.com.evil.test/x.pem"),
        "http_cert": dict(cert_url="http://sns.us-east-1.amazonaws.com/x.pem"),
        "cert_query": dict(cert_url=CERT_URL + "?a=b"),
        "not_pem": dict(cert_url="https://sns.us-east-1.amazonaws.com/x.txt"),
        "wrong_key": dict(key=_rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        "bad_version": dict(version="3"),
    }[variant]
    msg = _sns(_rtn("SUBSCRIPTION_CANCELLED"), **kwargs)
    r = _post(client, msg)
    assert r.status_code == 401, (variant, r.text)
    assert _rows(tmp_db_path, "SELECT status FROM app_entitlements")[0]["status"] == "active"


def test_signature_version_2_and_a_subject_verify(configured, client):
    r = _post(client, _sns(_rtn("SUBSCRIPTION_PURCHASED", pkg="com.unknown"),
                           version="2", subject="hello"))
    assert r.status_code == 200 and r.json()["reason"] == "unknown_app"


def test_a_subscription_confirmation_is_answered_and_not_followed(configured, client):
    r = _post(client, _sns(mtype="SubscriptionConfirmation"))
    assert r.status_code == 200 and r.json()["action"] == "test"
    assert [str(c.url) for c in configured.calls] == [CERT_URL]


def test_a_cancel_notification_rereads_rvs_and_ends_the_plan(configured, client, free_user,
                                                             tmp_db_path):
    configured.receipts[RECEIPT] = (200, _receipt())
    _verify(client, free_user)
    configured.receipts[RECEIPT] = (200, _receipt(cancel=_ms(-1)))
    r = _post(client, _sns(_rtn("SUBSCRIPTION_CANCELLED")))
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "entitlement_revoked"
    assert _rows(tmp_db_path, "SELECT status FROM app_entitlements")[0]["status"] == "revoked"
    assert len(configured.rvs_paths()) == 2


def test_a_receipt_rvs_calls_gone_is_revoked(configured, client, free_user, tmp_db_path):
    configured.receipts[RECEIPT] = (200, _receipt())
    _verify(client, free_user)
    configured.receipts[RECEIPT] = (410, {})
    assert _post(client, _sns(_rtn("ENTITLEMENT_CANCELLED"))).json()["action"] == "entitlement_revoked"


def test_auto_renew_off_keeps_the_plan_until_cancel_date(configured, client, free_user,
                                                         tmp_db_path):
    configured.receipts[RECEIPT] = (200, _receipt())
    _verify(client, free_user)
    configured.receipts[RECEIPT] = (200, _receipt(cancel=_ms(10)))
    assert _post(client, _sns(_rtn("SUBSCRIPTION_AUTO_RENEWAL_OFF"))).json()["action"] == \
        "entitlement_active"
    row = _rows(tmp_db_path, "SELECT * FROM app_entitlements")[0]
    assert row["status"] == "active" and row["expires_at"] is not None


@pytest.mark.parametrize("ntype,event", [
    ("SUBSCRIPTION_PURCHASED", "purchased"), ("SUBSCRIPTION_RENEWED", "renewed"),
    ("SUBSCRIPTION_AUTO_RENEWAL_OFF", "canceled"), ("SUBSCRIPTION_EXPIRED", "expired"),
    ("CONSUMABLE_CANCELLED", "revoked"), ("SUBSCRIPTION_SCHEDULED_TO_END", "other"),
    ("SOMETHING_NEW", "other"),
])
def test_rtn_type_mapping(ntype, event):
    assert az.NOTIFICATION_TYPES.get(ntype, "other") == event


def test_store_secrets_are_mapped_to_secret_manager():
    """Both store credentials can come from Secret Manager, named per the
    CZ_FOO to foo convention (docs/adding-an-app-or-store.md)."""
    from app.config import _SECRET_MANAGER_MAPPINGS as M
    assert M["CZ_GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_B64"] == "google-play-service-account-json-b64"
    assert M["CZ_AMAZON_RVS_SHARED_SECRET"] == "amazon-rvs-shared-secret"
