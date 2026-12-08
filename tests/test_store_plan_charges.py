"""A verified Google Play app plan records its charge, the row #1319 gave
an Apple plan: one app_purchases row per order, with the price and currency
Google says the customer PAID (the Orders API `total`), the store, and the
order's own date. Idempotent on the order id; a renewal is a new order and a
new row. Amazon's RVS reports no price, so an Amazon plan records none.

All HTTP goes to the FakeGoogle of test_store_google_play, extended with the
Orders API (https://developers.google.com/android-publisher/api-ref/rest/v3/orders/get).
"""
from __future__ import annotations

import httpx
import pytest

from app.services.stores import google_play as gp
from tests.test_store_google_play import (  # noqa: F401
    REGISTRY, TOKEN, TR_PKG, FakeGoogle, _push, _rows, _sub, _sub_note, _verify, configured,
    google,
)

ORDER = "GPA.3301-1111-2222-33333"
RENEWAL = "GPA.3301-1111-2222-33333..0"
MONTHLY = "com.weirtech.techrehearsal.sub.monthly"


def _order(order_id=ORDER, units="4", nanos=990000000, currency="USD",
           created="2026-12-01T10:00:00Z"):
    return {"orderId": order_id, "state": "PROCESSED", "createTime": created,
            "total": {"currencyCode": currency, "units": units, "nanos": nanos},
            "tax": {"currencyCode": currency, "units": "0", "nanos": 0}}


class FakeGoogleOrders(FakeGoogle):
    def __init__(self):
        super().__init__()
        self.orders: dict[str, dict] = {}
        self.order_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        if "/orders/" in request.url.path:
            self.calls.append(request)
            assert request.headers.get("authorization") == "Bearer ya29.test"
            oid = request.url.path.rsplit("/", 1)[1]
            if self.order_status != 200:
                return httpx.Response(self.order_status, json={})
            body = self.orders.get(oid)
            return httpx.Response(200, json=body) if body else httpx.Response(404, json={})
        return super().handler(request)

    def order_paths(self):
        return [r.url.path for r in self.calls if "/orders/" in r.url.path]


@pytest.fixture
def orders(configured, monkeypatch):
    fake = FakeGoogleOrders()
    fake.subscriptions, fake.products = configured.subscriptions, configured.products
    monkeypatch.setattr(gp, "_TRANSPORT", httpx.MockTransport(fake.handler))
    return fake


def _charges(db):
    return _rows(db, "SELECT transaction_id, original_transaction_id, app_id, bundle_id, "
                     "product_id, price_milli, currency, purchased_at, store, environment "
                     "FROM app_purchases ORDER BY transaction_id")


def _sub_with_order(order_id=ORDER, **kw):
    body = _sub(**kw)
    body["lineItems"][0]["latestSuccessfulOrderId"] = order_id
    return body


def test_a_granted_play_plan_records_what_google_says_was_paid(orders, client, free_user,
                                                               tmp_db_path):
    orders.subscriptions[TOKEN] = _sub_with_order()
    orders.orders[ORDER] = _order()
    r = _verify(client, free_user, product_id="tr_monthly")
    assert r.status_code == 200, r.text
    assert (r.json()["granted"], r.json()["charge"]) == (True, "recorded")
    assert _charges(tmp_db_path) == [{
        "transaction_id": ORDER, "original_transaction_id": TOKEN, "app_id": "techrehearsal",
        "bundle_id": TR_PKG, "product_id": MONTHLY, "price_milli": 4990, "currency": "USD",
        "purchased_at": "2026-12-01T10:00:00+00:00", "store": "google_play",
        "environment": "Production"}]
    assert orders.order_paths() == [
        f"/androidpublisher/v3/applications/{TR_PKG}/orders/{ORDER}"]


def test_a_second_verify_of_the_same_order_records_nothing_more(orders, client, free_user,
                                                               tmp_db_path):
    orders.subscriptions[TOKEN] = _sub_with_order()
    orders.orders[ORDER] = _order()
    _verify(client, free_user)
    again = _verify(client, free_user).json()
    assert again["charge"] == "duplicate"
    assert len(_charges(tmp_db_path)) == 1


def test_a_renewal_notification_records_the_new_order(orders, client, free_user, tmp_db_path):
    orders.subscriptions[TOKEN] = _sub_with_order()
    orders.orders[ORDER] = _order()
    _verify(client, free_user)
    orders.subscriptions[TOKEN] = _sub_with_order(RENEWAL)
    orders.orders[RENEWAL] = _order(RENEWAL, created="2027-01-01T10:00:00Z")
    r = _push(client, _sub_note(2))
    assert r.status_code == 200 and r.json()["action"] == "entitlement_active", r.text
    got = [(c["transaction_id"], c["price_milli"], c["purchased_at"])
           for c in _charges(tmp_db_path)]
    assert got == [(ORDER, 4990, "2026-12-01T10:00:00+00:00"),
                   (RENEWAL, 4990, "2027-01-01T10:00:00+00:00")]


@pytest.mark.parametrize("status", [403, 500])
def test_a_refused_order_read_keeps_the_grant_and_records_no_charge(orders, client, free_user,
                                                                    tmp_db_path, status):
    """403 is a service account without Play Console's financial data
    permission. The plan is still granted and acknowledged."""
    orders.subscriptions[TOKEN] = _sub_with_order()
    orders.order_status = status
    j = _verify(client, free_user).json()
    assert (j["granted"], j["acknowledged"], j["charge"]) == (True, True, "none")
    assert _charges(tmp_db_path) == []


def test_an_order_with_no_total_records_no_charge(orders, client, free_user, tmp_db_path):
    orders.subscriptions[TOKEN] = _sub_with_order()
    orders.orders[ORDER] = {"orderId": ORDER, "state": "PROCESSED"}
    assert _verify(client, free_user).json()["charge"] == "none"
    assert _charges(tmp_db_path) == []


def test_without_an_order_id_google_is_not_asked(orders, client, free_user, tmp_db_path):
    body = _sub()
    body["lineItems"][0].pop("latestSuccessfulOrderId", None)
    orders.subscriptions[TOKEN] = body
    assert _verify(client, free_user).json()["charge"] == "none"
    assert orders.order_paths() == []
    assert _charges(tmp_db_path) == []


def test_a_plan_that_is_not_granted_records_no_charge(orders, client, free_user, tmp_db_path):
    orders.subscriptions[TOKEN] = _sub_with_order(state="SUBSCRIPTION_STATE_EXPIRED",
                                                  expiry="2020-01-01T00:00:00Z")
    orders.orders[ORDER] = _order()
    j = _verify(client, free_user).json()
    assert j["granted"] is False and "charge" not in j
    assert orders.order_paths() == [] and _charges(tmp_db_path) == []


@pytest.mark.parametrize("units,nanos,milli", [("4", 990000000, 4990), ("0", 0, 0),
                                               ("129", 500000000, 129500)])
def test_money_to_milli_units(units, nanos, milli):
    assert int(units) * 1000 + nanos // 1_000_000 == milli


@pytest.mark.asyncio
async def test_a_store_with_no_price_records_nothing(client, tmp_db_path):
    """Amazon's RVS answer has no price or currency field, so an Amazon plan
    passes charge=None and no row is written: an unknown price never reads
    as free."""
    import aiosqlite

    from app.services.stores import apply
    from app.services.stores.base import ProductMapping, VerifiedPurchase
    vp = VerifiedPurchase(store="amazon", product_id="tr.monthly", purchase_id="rcpt-1",
                          transaction_id="rcpt-1", entitled=True, environment="Production",
                          app_ref="com.weirtech.techrehearsal.firetv")
    mapping = ProductMapping(store="amazon", product_id="tr.monthly", kind="app_plan",
                             app_id="techrehearsal",
                             canonical_product_id=MONTHLY, plan="paid")
    async with aiosqlite.connect(tmp_db_path) as db:
        got = await apply.record_charge(db, app_id="techrehearsal", purchase=vp,
                                        mapping=mapping, charge=None)
    assert got == "none"
    assert _charges(tmp_db_path) == []
