"""Signed webhook -> durable grant -> the same entitlement API the extension uses."""
import asyncio
import hashlib
import hmac
import json
import time
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.endpoints.gpt_action import resolve_verified_tenant
from app.core.config import settings
from app.core.security import create_access_token
from app.db.models import Tenant, Entitlement, StripeEventInbox
from app.db.session import async_session_maker
from app.main import app
from app.services import stripe_checkout as billing

pytestmark = pytest.mark.asyncio
ENDPOINT = "/api/v1/billing/stripe/webhook"


def unique(prefix):
    return prefix + uuid.uuid4().hex


class Purchase:
    def __init__(self, plan, monkeypatch, live=True):
        self.live = live
        self.email = unique("buyer") + "@example.org"
        self.now = int(time.time())
        self.plan = plan
        self.failing = False
        self.reads = []
        self.created = self.now - 120
        self.end = self.created + 2592000
        monkeypatch.setattr(settings, "ENVIRONMENT", "production" if live else "development")
        monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", ("rk_live_" if live else "rk_test_") + "fixture")
        monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_fixture")
        for code in billing.PRODUCTS:
            monkeypatch.setattr(settings, "STRIPE_LINK_" + code, unique("plink_"))
            monkeypatch.setattr(settings, "STRIPE_PRICE_" + code, unique("price_"))
        monkeypatch.setattr(billing, "read_stripe", self.read)
        product = next(p for p in billing.catalog().values() if p.plan == plan)
        amount, mode = product.cents, product.mode
        self.link = product.link
        self.id = unique("cs_live_" if live else "cs_test_")
        self.sub_id = unique("sub_")
        self.pi_id = unique("pi_")
        self.customer = unique("cus_")
        self.item = {
            "quantity": 1, "price": {
                "id": product.price, "unit_amount": amount, "currency": "eur", "livemode": live,
                "type": "one_time" if mode == "payment" else "recurring",
                "recurring": None if mode == "payment" else {"interval": "month", "interval_count": 1},
            },
        }
        self.intent = {
            "id": self.pi_id, "status": "succeeded", "currency": "eur", "amount_received": amount,
            "livemode": live, "latest_charge": {
                "id": unique("ch_"), "amount": amount, "amount_refunded": 0, "paid": True,
                "currency": "eur", "refunded": False, "payment_intent": self.pi_id,
            },
        }
        self.session = {
            "id": self.id, "mode": mode, "status": "complete", "payment_status": "paid",
            "payment_link": self.link, "customer_details": {"email": self.email.upper()},
            "customer": self.customer, "livemode": live, "currency": "eur", "amount_total": amount,
            "line_items": {"data": [self.item]}, "client_reference_id": unique("not_an_account"),
            "payment_intent": self.intent if mode == "payment" else None,
            "subscription": self.sub_id if mode == "subscription" else None,
        }
        self.invoice = {
            "id": unique("in_"), "livemode": live, "status": "paid", "currency": "eur",
            "amount_paid": amount, "customer": self.customer,
            "parent": {"subscription_details": {"subscription": self.sub_id}},
            "lines": {"data": [{
                "pricing": {"price_details": {"price": product.price}}, "quantity": 1,
                "period": {"start": self.created, "end": self.end},
            }]},
            "payments": {"data": [{"status": "paid", "payment": {"payment_intent": self.pi_id}}]},
        }
        self.sub = {"id": self.sub_id, "livemode": live, "customer": self.customer,
                    "status": "active", "latest_invoice": self.invoice, "items": {"data": [self.item]}}
        self.checkout = {k: self.session[k] for k in ("id", "mode", "payment_status", "payment_link", "livemode")}

    async def read(self, path, params=()):
        self.reads.append(path)
        if self.failing:
            raise billing.RetryBilling()
        if path == "checkout/sessions":
            assert ("subscription", self.sub_id) in params
            return {"data": [deepcopy(self.checkout)]}
        if path == "checkout/sessions/" + self.id:
            assert ("expand[]", "line_items") in params
            return deepcopy(self.session)
        if path == "subscriptions/" + self.sub_id:
            assert ("expand[]", "latest_invoice.payments") in params
            return deepcopy(self.sub)
        if path == "payment_intents/" + self.pi_id:
            assert ("expand[]", "latest_charge") in params
            return deepcopy(self.intent)
        raise AssertionError("Unexpected Stripe read")

    def event(self, kind="checkout.session.completed", obj=None, when=None):
        obj = obj or self.checkout
        return {"object": "event", "id": unique("evt_"), "type": kind, "livemode": self.live,
                "created": when or self.now, "data": {"object": deepcopy(obj)}}

    async def user(self):
        async with async_session_maker() as db:
            tenant = Tenant(email=self.email)
            db.add(tenant)
            await db.commit()
            self.tid = tenant.id
            self.token = create_access_token(self.email, self.tid)

    async def access(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/v1/me/entitlements",
                                        headers={"Authorization": "Bearer " + self.token})
            assert response.status_code == 200
            return response.json()["plan"]

    async def grants(self):
        async with async_session_maker() as db:
            result = await db.execute(select(Entitlement).where(
                Entitlement.source_id.in_([self.id, self.sub_id])))
            return result.scalars().all()


async def deliver(event, secret=None):
    raw = json.dumps(event).encode()
    timestamp = str(int(time.time()))
    sig = hmac.new((secret or settings.STRIPE_WEBHOOK_SECRET).encode(),
                   timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(ENDPOINT, content=raw, headers={
            "Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={sig}"
        })


@pytest.mark.parametrize("plan", ["starter", "pro", "lifetime"])
@pytest.mark.parametrize("live", [True, False])
async def test_paid_grant_and_idempotency(plan, live, monkeypatch):
    s = Purchase(plan, monkeypatch, live)
    await s.user()
    assert await s.access() == "trial"
    event = s.event()
    response = await deliver(event)
    assert response.status_code == 200 and response.json()["status"] == "success"
    assert await s.access() == plan
    reads = len(s.reads)
    assert (await deliver(event)).json()["status"] == "already_processed"
    assert len(s.reads) == reads
    assert (await deliver(s.event())).status_code == 200
    grant, = await s.grants()
    assert grant.tenant_id == s.tid and grant.payment_intent == s.pi_id
    if plan == "lifetime":
        assert grant.valid_until is None
    else:
        assert grant.valid_until == grant.paid_through and grant.has_authoritative_period == 1
        assert grant.last_invoice_id == s.invoice["id"]


async def test_api_unavailable_rolls_back_receipt_and_redelivery_recovers(monkeypatch):
    s = Purchase("lifetime", monkeypatch)
    await s.user()
    event = s.event()
    s.failing = True
    assert (await deliver(event)).status_code == 503
    async with async_session_maker() as db:
        assert await db.get(StripeEventInbox, event["id"]) is None
    assert await s.access() == "trial"
    s.failing = False
    assert (await deliver(event)).status_code == 200
    assert await s.access() == "lifetime"


async def test_early_invoice_paid_before_signup_uses_original_checkout_email(monkeypatch):
    s = Purchase("starter", monkeypatch)
    assert (await deliver(s.event("invoice.paid", s.invoice))).status_code == 200
    assert (await deliver(s.event(when=s.now - 10))).status_code == 200
    grant, = await s.grants()
    async with async_session_maker() as db:
        tenant = await db.get(Tenant, grant.tenant_id)
        assert tenant.email == s.email and tenant.id != s.session["client_reference_id"]
        s.token = create_access_token(tenant.email, tenant.id)
    assert await s.access() == "starter"


async def test_async_payment_waits_for_confirmation(monkeypatch):
    s = Purchase("lifetime", monkeypatch)
    await s.user()
    event = s.event()
    event["data"]["object"]["payment_status"] = "unpaid"
    assert (await deliver(event)).json()["status"] == "pending"
    assert not s.reads and await s.access() == "trial"
    assert (await deliver(s.event("checkout.session.async_payment_succeeded"))).status_code == 200
    assert await s.access() == "lifetime"


@pytest.mark.parametrize("plan", ["starter", "lifetime"])
async def test_partial_and_full_refund_then_replay(plan, monkeypatch):
    s = Purchase(plan, monkeypatch)
    await s.user()
    assert (await deliver(s.event())).status_code == 200
    charge = s.intent["latest_charge"]
    charge.update(amount_refunded=1)
    assert (await deliver(s.event("charge.refunded", charge))).status_code == 200
    assert await s.access() == plan
    charge.update(amount_refunded=charge["amount"], refunded=True)
    assert (await deliver(s.event("charge.refunded", charge))).status_code == 200
    assert await s.access() == "trial"
    assert (await deliver(s.event())).status_code == 200
    assert await s.access() == "trial"


async def test_refund_before_late_checkout(monkeypatch):
    s = Purchase("lifetime", monkeypatch)
    charge = s.intent["latest_charge"]
    charge.update(amount_refunded=charge["amount"], refunded=True)
    assert (await deliver(s.event("charge.refunded", charge))).status_code == 200
    assert (await deliver(s.event())).status_code == 200
    assert not await s.grants()


async def test_renewal_failed_then_paid_and_deleted(monkeypatch):
    s = Purchase("pro", monkeypatch)
    await s.user()
    assert (await deliver(s.event())).status_code == 200
    s.sub.update(status="past_due")
    s.invoice.update(status="open", amount_paid=0)
    assert (await deliver(s.event("invoice.payment_failed", s.invoice))).status_code == 200
    assert await s.access() == "trial"
    s.sub.update(status="active")
    s.invoice.update(id=unique("in_"), status="paid", amount_paid=2900)
    s.invoice["lines"]["data"][0]["period"] = {"start": s.end, "end": s.end + 2592000}
    assert (await deliver(s.event("invoice.paid", s.invoice))).status_code == 200
    assert await s.access() == "pro"
    renewed, = await s.grants()
    assert renewed.valid_until > renewed.current_period_start
    assert renewed.last_invoice_id == s.invoice["id"]
    s.sub.update(status="canceled")
    assert (await deliver(s.event("customer.subscription.deleted", s.sub))).status_code == 200
    assert await s.access() == "trial"
    assert (await deliver(s.event("invoice.paid", s.invoice, s.now - 1))).status_code == 200
    assert await s.access() == "trial"


async def test_renewal_window_keeps_access_until_invoice_settles(monkeypatch):
    """Stripe charges a renewal about an hour after the paid period has ended."""
    s = Purchase("starter", monkeypatch)
    await s.user()
    assert (await deliver(s.event())).status_code == 200

    async def period_ended(hours):
        async with async_session_maker() as db:
            grant = (await db.execute(select(Entitlement).where(
                Entitlement.source_id == s.sub_id))).scalar_one()
            grant.valid_until = grant.paid_through = (
                datetime.now(timezone.utc) - timedelta(hours=hours)).replace(tzinfo=None)
            await db.commit()

    async def gpt_plan():
        request = SimpleNamespace(state=SimpleNamespace(tenant={"tenant_id": s.tid}), headers={})
        async with async_session_maker() as db:
            tenant = await resolve_verified_tenant(request, None, db)
            return tenant and tenant[1]

    await period_ended(2)
    assert await s.access() == "starter"
    assert await gpt_plan() == "starter"

    # The window is bounded: a lost webhook must not grant access indefinitely.
    await period_ended(25)
    assert await gpt_plan() != "starter"
    assert await s.access() == "trial"

    # A failed charge or a cancellation ends access without waiting for the window.
    await period_ended(2)
    s.sub.update(status="past_due")
    s.invoice.update(status="open", amount_paid=0)
    assert (await deliver(s.event("invoice.payment_failed", s.invoice))).status_code == 200
    assert await s.access() == "trial"


@pytest.mark.parametrize("reason", [
    "currency", "amount", "interval", "quantity", "price", "mode", "multiple", "invoice",
    "invoice_price", "wrong_email", "wrong_customer", "payment_failure", "unpaid", "wrong_mode",
])
async def test_invalid_payments_do_not_grant(reason, monkeypatch):
    s = Purchase("starter", monkeypatch)
    if reason == "currency":
        s.session["currency"] = "usd"
    if reason == "amount":
        s.session["amount_total"] = "490"
    if reason == "interval":
        s.item["price"]["recurring"]["interval_count"] = 12
    if reason == "quantity":
        s.item["quantity"] = 2
    if reason == "price":
        s.item["price"]["id"] = "price_starter_490"
    if reason == "mode":
        s.session["mode"] = "payment"
    if reason == "multiple":
        s.session["line_items"]["has_more"] = True
    if reason == "invoice":
        s.invoice["amount_paid"] = 0
    if reason == "invoice_price":
        s.invoice["lines"]["data"][0]["pricing"]["price_details"]["price"] = "price_other"
    if reason == "wrong_email":
        s.session["customer_details"] = None
    if reason == "wrong_customer":
        s.sub["customer"] = unique("cus_")
    if reason == "payment_failure":
        s.intent["status"] = "requires_payment_method"
    if reason == "unpaid":
        s.session["payment_status"] = "unpaid"
    if reason == "wrong_mode":
        s.session["livemode"] = False
    response = await deliver(s.event())
    assert response.status_code == 503 or response.json()["status"] == "quarantined"
    assert not await s.grants()
    async with async_session_maker() as db:
        assert not (await db.execute(select(Tenant).where(Tenant.email == s.email))).scalar_one_or_none()


async def test_invalid_signature_missing_prices_or_wrong_environment(monkeypatch):
    s = Purchase("pro", monkeypatch)
    assert (await deliver(s.event(), "whsec_bad")).status_code == 400
    assert (await deliver({**s.event(), "livemode": False})).status_code == 503
    monkeypatch.setattr(settings, "STRIPE_PRICE_PRO_MONTHLY", "price_pro_2900")
    assert (await deliver(s.event())).status_code == 503
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "rk_test_fixture")
    assert (await deliver({**s.event(), "livemode": False})).status_code == 503
    assert not s.reads and not await s.grants()


async def test_unrelated_product_ignored_before_lookup(monkeypatch):
    s = Purchase("starter", monkeypatch)
    s.checkout["payment_link"] = unique("plink_")
    assert (await deliver(s.event())).json()["status"] == "ignored"
    s.invoice["lines"]["data"][0]["pricing"]["price_details"]["price"] = unique("price_")
    assert (await deliver(s.event("invoice.paid", s.invoice))).json()["status"] == "ignored"
    assert not s.reads and not await s.grants()


async def test_parallel_delivery_one_grant(monkeypatch):
    s = Purchase("lifetime", monkeypatch)
    event = s.event()
    results = await asyncio.gather(deliver(event), deliver(event), deliver(s.event()))
    assert [r.status_code for r in results] == [200, 200, 200]
    assert sum(r.json()["status"] == "already_processed" for r in results) == 1
    assert len(await s.grants()) == 1


async def test_db_failure_rollback_no_data_in_response(monkeypatch):
    s = Purchase("pro", monkeypatch)
    event = s.event()
    original = billing.apply_snapshot

    async def fail_after_grant(*args):
        await original(*args)
        raise ValueError("private billing data")

    monkeypatch.setattr(billing, "apply_snapshot", fail_after_grant)
    result = await deliver(event)
    assert result.status_code == 500 and "private billing data" not in result.text
    assert not await s.grants()
    async with async_session_maker() as db:
        assert await db.get(StripeEventInbox, event["id"]) is None
    monkeypatch.setattr(billing, "apply_snapshot", original)
    assert (await deliver(event)).status_code == 200
    assert len(await s.grants()) == 1


def bind_listing(purchase, monkeypatch):
    products = billing.catalog()
    links = []
    items = {}
    for product in products.values():
        sub = product.mode == "subscription"
        links.append(dict(id=product.link, active=True, livemode=True, url=billing.PAYMENT_LINKS[product.plan]))
        items["payment_links/" + product.link + "/line_items"] = dict(data=[{
            "quantity": 1, "price": {
                "id": product.price, "unit_amount": product.cents, "currency": "eur", "livemode": True,
                "active": True, "type": "recurring" if sub else "one_time",
                "recurring": {"interval": "month", "interval_count": 1} if sub else None,
            }
        }])

    async def read(path, params=()):
        if path == "payment_links":
            if "starting_after" not in dict(params):
                return {"data": links[:1], "has_more": True}
            assert dict(params)["starting_after"] == links[0]["id"]
            return {"data": links[1:], "has_more": False}
        if path in items:
            return deepcopy(items[path])
        if path == "checkout/sessions" and "payment_link" in dict(params):
            assert dict(params)["status"] == "complete"
            if dict(params)["payment_link"] != purchase.link:
                return {"data": []}
            return {"data": [{**purchase.checkout, "created": purchase.created}]}
        return await purchase.read(path, params)

    monkeypatch.setattr(billing, "read_stripe", read)
    return links, items


@pytest.mark.parametrize("plan", ["starter", "pro", "lifetime"])
async def test_catalog_and_missing_recovery_uses_same_grant(plan, monkeypatch):
    from app.services.stripe_reconcile import reconcile
    s = Purchase(plan, monkeypatch)
    await s.user()
    bind_listing(s, monkeypatch)
    assert (await reconcile())[plan] == {"paid_checkouts": 1, "missing": 1}
    assert not await s.grants()
    assert (await reconcile(True))[plan]["restored"] == 1
    assert (await reconcile(True))[plan] == {"paid_checkouts": 1, "matched": 1}
    assert await s.access() == plan
    assert (await deliver(s.event())).status_code == 200
    assert len(await s.grants()) == 1


@pytest.mark.parametrize("kind", ["wrong_url", "wrong_amount", "missing", "unknown", "inactive"])
async def test_live_catalog_checks_links_and_prices(kind, monkeypatch):
    from app.services.stripe_reconcile import discover_catalog, reconcile
    s = Purchase("starter", monkeypatch)
    links, items = bind_listing(s, monkeypatch)
    if kind == "wrong_url":
        links[0]["url"] = "https://buy.stripe.com/unrelated"
    if kind == "wrong_amount":
        next(iter(items.values()))["data"][0]["price"]["unit_amount"] = 1
    if kind == "missing":
        links.pop()
    if kind == "inactive":
        links[1]["active"] = False
    if kind == "unknown":
        monkeypatch.setattr(settings, "STRIPE_LINK_PRO_MONTHLY", unique("plink_"))
    with pytest.raises((billing.RetryBilling, billing.SkipBilling)):
        await (reconcile(True) if kind == "unknown" else discover_catalog())
    assert not await s.grants()


@pytest.mark.parametrize("reason", ["refunded", "expired", "canceled", "unpaid"])
async def test_recovery_excludes_noncurrent_payments(reason, monkeypatch):
    from app.services.stripe_reconcile import reconcile
    s = Purchase("starter", monkeypatch)
    bind_listing(s, monkeypatch)
    if reason == "refunded":
        s.intent["latest_charge"].update(refunded=True, amount_refunded=490)
    if reason == "expired":
        s.invoice["lines"]["data"][0]["period"] = {"start": s.created - 2592000, "end": s.created}
    if reason == "canceled":
        s.sub["status"] = "canceled"
    if reason == "unpaid":
        s.checkout["payment_status"] = "unpaid"
    await reconcile(True)
    assert not await s.grants()
