"""Google Sign-In (Android, 2026-12-08). Every Google call is mocked: the
JWKS client is replaced by a local RSA key, so nothing leaves the test."""
import copy
import sqlite3
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.services import google_auth

CLIENT = "1234-web.apps.googleusercontent.com"
N400 = {"X-App-ID": "n400"}
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Key:
    key = _KEY.public_key()


class _FakeJWKS:
    calls = 0

    def get_signing_key_from_jwt(self, token):
        _FakeJWKS.calls += 1
        return _Key()


def _token(**over):
    now = int(time.time())
    claims = {"iss": "https://accounts.google.com", "aud": CLIENT, "sub": "1100220033",
              "email": "person@example.com", "email_verified": True, "name": "Pat",
              "iat": now, "exp": now + 600}
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, _KEY, algorithm="RS256")


@pytest.fixture
def google_on(monkeypatch):
    """n400 lists a Google client id; every other app is left as shipped."""
    from app.routers import config as config_router
    real = config_router.load_apps

    def patched(force=False):
        reg = copy.deepcopy(real())
        reg["apps"]["n400"]["sign_in"] = {"google": {"client_ids": [CLIENT]}}
        return reg
    monkeypatch.setattr(config_router, "load_apps", patched)
    monkeypatch.setattr(google_auth, "_client", lambda: _FakeJWKS())


def _q(db, sql, params=()):
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, params)]
    finally:
        c.close()


def test_inert_with_no_client_ids(client, tmp_db_path, monkeypatch):
    """As shipped, no app lists a client id: 403 before the token is read,
    and no key fetch is attempted."""
    def boom():
        raise AssertionError("JWKS fetched while dark")
    monkeypatch.setattr(google_auth, "_client", boom)
    for app in ("shouldersurf", "n400", "i765", "techrehearsal"):
        r = client.post("/auth/google", json={"id_token": _token()}, headers={"X-App-ID": app})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "sign_in_not_offered", app
    assert _q(tmp_db_path, "SELECT COUNT(*) AS n FROM users WHERE auth_provider IS NOT NULL") \
        == [{"n": 0}]


def test_a_valid_token_mints_one_namespaced_account(client, tmp_db_path, google_on):
    r1 = client.post("/auth/google", json={"id_token": _token()}, headers=N400)
    assert r1.status_code == 200, r1.text
    r2 = client.post("/auth/google", json={"id_token": _token()}, headers=N400)
    assert r1.json()["user"]["id"] == r2.json()["user"]["id"]
    body = r1.json()
    assert body["access_token"] and body["refresh_token"] and body["user"]["is_anonymous"] is False
    rows = _q(tmp_db_path, "SELECT apple_sub, auth_provider, email, display_name FROM users")
    assert rows == [{"apple_sub": "google:1100220033", "auth_provider": "google",
                     "email": "person@example.com", "display_name": "Pat"}]
    # The GP token works on an authenticated route and refreshes.
    me = client.get("/v1/entitlement", headers={**N400, "Authorization": f"Bearer {body['access_token']}"})
    # n400 has no plan of its own, so the route answers its own 404 AFTER
    # authenticating; a bad token would be 401.
    assert me.status_code == 404 and me.json()["detail"]["code"] == "no_app_plan", me.text
    ref = client.post("/auth/refresh", json={"refresh_token": body["refresh_token"]}, headers=N400)
    assert ref.status_code == 200 and ref.json()["user"]["id"] == body["user"]["id"]


@pytest.mark.parametrize("over,why", [
    ({"aud": "someone-else.apps.googleusercontent.com"}, "aud"),
    ({"iss": "https://evil.example.com"}, "iss"),
    ({"exp": int(time.time()) - 60}, "exp"),
    ({"exp": None}, "no exp"),
    ({"sub": None}, "no sub"),
])
def test_a_token_failing_any_check_is_refused(client, tmp_db_path, google_on, over, why):
    r = client.post("/auth/google", json={"id_token": _token(**over)}, headers=N400)
    assert r.status_code == 401, why
    assert r.json()["detail"]["code"] == "invalid_google_token"
    assert _q(tmp_db_path, "SELECT COUNT(*) AS n FROM users") == [{"n": 0}]


def test_a_token_signed_by_another_key_is_refused(client, tmp_db_path, google_on):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    tok = jwt.encode({"iss": "accounts.google.com", "aud": CLIENT, "sub": "9", "iat": now,
                      "exp": now + 600}, other, algorithm="RS256")
    assert client.post("/auth/google", json={"id_token": tok}, headers=N400).status_code == 401


def test_the_bare_issuer_form_is_accepted(client, google_on):
    r = client.post("/auth/google", json={"id_token": _token(iss="accounts.google.com")},
                    headers=N400)
    assert r.status_code == 200


def test_an_unverified_email_is_not_stored(client, tmp_db_path, google_on):
    client.post("/auth/google", json={"id_token": _token(email_verified=False)}, headers=N400)
    assert _q(tmp_db_path, "SELECT email FROM users") == [{"email": None}]


def test_a_google_subject_never_names_an_apple_account(client, tmp_db_path, google_on):
    """Same raw subject string on an Apple row: the namespace keeps them apart."""
    from tests.conftest import _insert_user
    _insert_user(tmp_db_path, user_id="apple-user")
    c = sqlite3.connect(tmp_db_path)
    c.execute("UPDATE users SET apple_sub = '1100220033' WHERE id = 'apple-user'")
    c.commit()
    c.close()
    r = client.post("/auth/google", json={"id_token": _token()}, headers=N400)
    assert r.status_code == 200 and r.json()["user"]["id"] != "apple-user"


def test_an_anonymous_account_converts_in_place(client, tmp_db_path, google_on):
    a = client.post("/auth/anonymous", json={"install_id": str(uuid.uuid4())}, headers=N400).json()
    r = client.post("/auth/google", json={"id_token": _token(),
                                          "anonymous_token": a["access_token"]}, headers=N400)
    assert r.status_code == 200, r.text
    assert r.json()["merge"] == "converted" and r.json()["user"]["id"] == a["user"]["id"]
    assert _q(tmp_db_path, "SELECT apple_sub, auth_provider FROM users WHERE id = ?",
              (a["user"]["id"],)) == [{"apple_sub": "google:1100220033", "auth_provider": "google"}]
