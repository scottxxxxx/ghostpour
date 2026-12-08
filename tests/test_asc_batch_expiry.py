"""Reading a one-time-use code batch's expiry from App Store Connect (QA H3
follow-up, 2026-12-08).

`offer_codes.fetch_batch_expiration` reads `expirationDate` off
GET /v1/subscriptionOfferCodeOneTimeUseCodes/{id}, and the admin load-pool
route stamps it on every pooled code when the caller does not pass one. Every
HTTP call here goes to an httpx.MockTransport that answers as App Store
Connect does and records what it was asked, so the tests check what we SENT
Apple as well as what we stored. No network.
"""
from __future__ import annotations

import sqlite3

import httpx
import jwt
import pytest

from app.services import offer_codes
from tests.test_offer_codes import _provision

BATCH = "BATCH-EXP-1"
BATCH_PATH = f"/v1/subscriptionOfferCodeOneTimeUseCodes/{BATCH}"
EXPIRES = "2027-03-01"
ADMIN = {"X-Admin-Key": "test-admin-key"}


class FakeASC:
    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.batch = httpx.Response(200, json={"data": {
            "type": "subscriptionOfferCodeOneTimeUseCodes", "id": BATCH,
            "attributes": {"numberOfCodes": 2, "createdDate": "2026-12-01",
                           "expirationDate": EXPIRES, "active": True}}})
        self.values = httpx.Response(200, text="Code\nAAA-111\nBBB-222\n")
        self.fail: Exception | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.fail is not None:
            raise self.fail
        if request.url.path == BATCH_PATH + "/values":
            return self.values
        if request.url.path == BATCH_PATH:
            return self.batch
        return httpx.Response(404, json={"errors": [{"status": "404"}]})

    def batch_reads(self) -> list[httpx.Request]:
        return [r for r in self.calls if r.url.path == BATCH_PATH]


@pytest.fixture
def asc(monkeypatch):
    fake = FakeASC()
    real = httpx.AsyncClient

    def client(*a, **k):
        k["transport"] = httpx.MockTransport(fake.handler)
        return real(*a, **k)
    monkeypatch.setattr(offer_codes.httpx, "AsyncClient", client)
    return fake


@pytest.mark.asyncio
async def test_the_batch_expiry_is_read_from_the_batch_resource(client, asc, monkeypatch):
    public = _provision(monkeypatch)
    assert await offer_codes.fetch_batch_expiration(BATCH) == EXPIRES
    [req] = asc.calls
    assert req.method == "GET"
    assert str(req.url) == f"https://api.appstoreconnect.apple.com{BATCH_PATH}"
    token = req.headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, public, algorithms=["ES256"], audience="appstoreconnect-v1")
    assert claims["iss"] == "issuer-uuid"
    assert jwt.get_unverified_header(token)["kid"] == "KEYID123"


@pytest.mark.asyncio
async def test_without_a_key_nothing_is_called(client, asc):
    assert await offer_codes.fetch_batch_expiration(BATCH) is None
    assert asc.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    httpx.Response(404, json={"errors": [{"status": "404"}]}),
    httpx.Response(401, json={"errors": [{"status": "401"}]}),
    httpx.Response(200, content=b"<html>gateway</html>"),
    httpx.Response(200, json={"data": {"attributes": {"numberOfCodes": 2}}}),
    httpx.Response(200, json={"data": None}),
], ids=["404", "401", "not_json", "no_expiry", "no_data"])
async def test_an_answer_without_an_expiry_is_none_never_an_error(client, asc, monkeypatch,
                                                                  answer):
    _provision(monkeypatch)
    asc.batch = answer
    assert await offer_codes.fetch_batch_expiration(BATCH) is None


@pytest.mark.asyncio
async def test_a_network_failure_is_none(client, asc, monkeypatch):
    _provision(monkeypatch)
    asc.fail = httpx.ConnectTimeout("timed out")
    assert await offer_codes.fetch_batch_expiration(BATCH) is None


def _pool(db_path):
    c = sqlite3.connect(db_path)
    try:
        return sorted(c.execute("SELECT code, expires_at FROM offer_code_pool").fetchall())
    finally:
        c.close()


def _load(client, **extra):
    return client.post("/webhooks/admin/offer-codes/load-pool", headers=ADMIN, json={
        "offer_id": "OFFER1", "environment": "production", "batch_id": BATCH, **extra})


def test_load_pool_stamps_the_expiry_it_read_from_apple(client, asc, monkeypatch, tmp_db_path):
    _provision(monkeypatch)
    r = _load(client)
    assert r.status_code == 200, r.text
    when = offer_codes.expiry_iso(EXPIRES)
    assert when is not None
    assert _pool(tmp_db_path) == [("AAA-111", when), ("BBB-222", when)]
    assert len(asc.batch_reads()) == 1


def test_a_given_expiry_wins_and_apple_is_not_asked(client, asc, monkeypatch, tmp_db_path):
    _provision(monkeypatch)
    r = _load(client, expiration_date="2027-01-15")
    assert r.status_code == 200, r.text
    when = offer_codes.expiry_iso("2027-01-15")
    assert _pool(tmp_db_path) == [("AAA-111", when), ("BBB-222", when)]
    assert asc.batch_reads() == []


def test_a_failed_expiry_read_still_loads_the_pool_undated(client, asc, monkeypatch,
                                                           tmp_db_path):
    _provision(monkeypatch)
    asc.batch = httpx.Response(500, json={})
    r = _load(client)
    assert r.status_code == 200, r.text
    assert _pool(tmp_db_path) == [("AAA-111", None), ("BBB-222", None)]
