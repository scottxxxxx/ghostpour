"""Login with Amazon (Fire TV, 2026-12-08). Every Amazon call goes to an
httpx.MockTransport; nothing leaves the test."""
import copy
import logging
import sqlite3
import uuid

import httpx
import pytest

from app.services import amazon_auth

CLIENT = "amzn1.application-oa2-client.TESTCLIENT"
TOKEN = "Atza|IwEBIFAKE-ACCESS-TOKEN-0123456789"
USER = "amzn1.account.AFAKEUSER"
TR = {"X-App-ID": "techrehearsal"}


class FakeLWA:
    def __init__(self):
        self.calls = []
        self.aud = CLIENT
        self.info_status = 200
        self.profile_status = 200
        self.info_user = USER
        self.profile = {"user_id": USER, "email": "fire@example.com", "name": "Fi Re"}
        self.info_raw = None      # bytes: answer tokeninfo with this 200 body instead
        self.profile_raw = None   # bytes: answer profile with this 200 body instead

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.path == "/auth/o2/tokeninfo":
            if request.url.params.get("access_token") != TOKEN:
                return httpx.Response(400, json={"error": "invalid_token"})
            if self.info_raw is not None:
                return httpx.Response(200, content=self.info_raw)
            body = {"aud": self.aud, "iss": "https://www.amazon.com", "app_id": "x",
                    "exp": 3600, "iat": 1}
            if self.info_user:
                body["user_id"] = self.info_user
            return httpx.Response(self.info_status, json=body)
        if request.url.path == "/user/profile":
            if request.headers.get("Authorization") != f"Bearer {TOKEN}":
                return httpx.Response(400, json={"error": "invalid_token"})
            if self.profile_raw is not None:
                return httpx.Response(200, content=self.profile_raw)
            return httpx.Response(self.profile_status, json=self.profile)
        return httpx.Response(404)


@pytest.fixture
def lwa(monkeypatch):
    fake = FakeLWA()
    monkeypatch.setattr(amazon_auth, "_TRANSPORT", httpx.MockTransport(fake.handler))
    return fake


@pytest.fixture
def amazon_on(monkeypatch, lwa):
    from app.routers import config as config_router
    real = config_router.load_apps

    def patched(force=False):
        reg = copy.deepcopy(real())
        reg["apps"]["techrehearsal"]["sign_in"] = {"amazon": {"client_ids": [CLIENT]}}
        return reg
    monkeypatch.setattr(config_router, "load_apps", patched)
    return lwa


def _q(db, sql, params=()):
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, params)]
    finally:
        c.close()


def _post(client, token=TOKEN, **extra):
    return client.post("/auth/amazon", json={"access_token": token, **extra}, headers=TR)


def test_inert_with_no_client_ids(client, tmp_db_path, lwa):
    for app in ("shouldersurf", "n400", "i765", "techrehearsal"):
        r = client.post("/auth/amazon", json={"access_token": TOKEN}, headers={"X-App-ID": app})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "sign_in_not_offered", app
    assert lwa.calls == []
    assert _q(tmp_db_path, "SELECT COUNT(*) AS n FROM users WHERE auth_provider IS NOT NULL") \
        == [{"n": 0}]


def test_a_valid_token_mints_one_namespaced_account(client, tmp_db_path, amazon_on):
    r1 = _post(client)
    assert r1.status_code == 200, r1.text
    assert _post(client).json()["user"]["id"] == r1.json()["user"]["id"]
    assert _q(tmp_db_path, "SELECT apple_sub, auth_provider, email, display_name FROM users") == [
        {"apple_sub": f"amazon:{USER}", "auth_provider": "amazon",
         "email": "fire@example.com", "display_name": "Fi Re"}]
    # Token passed the way Amazon documents: query param to tokeninfo,
    # bearer header to profile.
    paths = [c.url.path for c in amazon_on.calls[:2]]
    assert paths == ["/auth/o2/tokeninfo", "/user/profile"]
    ref = client.post("/auth/refresh", json={"refresh_token": r1.json()["refresh_token"]}, headers=TR)
    assert ref.status_code == 200 and ref.json()["user"]["id"] == r1.json()["user"]["id"]


def test_a_token_for_another_client_is_refused_before_the_profile(client, tmp_db_path, amazon_on):
    amazon_on.aud = "amzn1.application-oa2-client.SOMEONEELSE"
    r = _post(client)
    assert r.status_code == 401 and r.json()["detail"]["code"] == "invalid_amazon_token"
    assert [c.url.path for c in amazon_on.calls] == ["/auth/o2/tokeninfo"]
    assert _q(tmp_db_path, "SELECT COUNT(*) AS n FROM users") == [{"n": 0}]


@pytest.mark.parametrize("setup", ["bad_token", "info_400", "profile_400", "no_user", "disagree"])
def test_every_failure_is_a_401_and_no_account(client, tmp_db_path, amazon_on, setup):
    token = TOKEN
    if setup == "bad_token":
        token = "Atza|not-the-token"
    elif setup == "info_400":
        amazon_on.info_status = 400
    elif setup == "profile_400":
        amazon_on.profile_status = 400
    elif setup == "no_user":
        amazon_on.profile = {"email": "x@example.com"}
    elif setup == "disagree":
        amazon_on.info_user = "amzn1.account.SOMEONEELSE"
    r = _post(client, token=token)
    assert r.status_code == 401, setup
    assert _q(tmp_db_path, "SELECT COUNT(*) AS n FROM users") == [{"n": 0}]


def test_the_access_token_never_reaches_a_log_or_a_response(client, amazon_on, caplog):
    with caplog.at_level(logging.DEBUG):
        ok = _post(client)
        amazon_on.aud = "amzn1.application-oa2-client.SOMEONEELSE"
        bad = _post(client)
    assert TOKEN not in ok.text and TOKEN not in bad.text
    leaked = [r.getMessage() for r in caplog.records if TOKEN in r.getMessage()
              or TOKEN.replace("|", "%7C") in r.getMessage()]
    assert leaked == []


def test_an_anonymous_account_converts_in_place(client, tmp_db_path, amazon_on):
    a = client.post("/auth/anonymous", json={"install_id": str(uuid.uuid4())}, headers=TR).json()
    r = _post(client, anonymous_token=a["access_token"])
    assert r.status_code == 200 and r.json()["merge"] == "converted"
    assert r.json()["user"]["id"] == a["user"]["id"]
    assert _q(tmp_db_path, "SELECT auth_provider FROM users WHERE id = ?", (a["user"]["id"],)) \
        == [{"auth_provider": "amazon"}]


@pytest.mark.parametrize("which", ["tokeninfo", "profile"])
def test_a_200_that_is_not_json_is_a_401_not_a_500(client, tmp_db_path, amazon_on, which):
    """QA r5 on #1339: a proxy page or a truncated body with a 200 used to
    raise out of .json() and answer 500."""
    page = b"<html>upstream proxy error</html>"
    if which == "tokeninfo":
        amazon_on.info_raw = page
    else:
        amazon_on.profile_raw = page
    r = _post(client)
    assert r.status_code == 401, r.text
    assert _q(tmp_db_path, "SELECT COUNT(*) AS n FROM users") == [{"n": 0}]
