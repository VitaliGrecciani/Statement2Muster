"""Verify the current state of a configured Stripe Payment Link before fulfillment.

Live and configured test accounts use the same path. All requests are read-only.
No Stripe response, email, API key or signing secret is included in exceptions.
"""
import datetime as dt
import re
from dataclasses import dataclass
from typing import Optional

import httpx
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import Entitlement, Tenant

API_VERSION = "2025-12-15.clover"
CHECKOUT = ("checkout.session.completed", "checkout.session.async_payment_succeeded")
INVOICES = ("invoice.paid", "invoice.payment_failed")
SUBSCRIPTIONS = ("customer.subscription.updated", "customer.subscription.deleted")
EVENTS = (*CHECKOUT, *INVOICES, *SUBSCRIPTIONS, "charge.refunded")
EMAIL = TypeAdapter(EmailStr)
PAYMENT_LINKS = {
    "starter": "https://buy.stripe.com/cNi6oH9vDcnL2v0dWTebu03",
    "pro": "https://buy.stripe.com/14AfZh6jr2NbedI6urebu04",
    "lifetime": "https://buy.stripe.com/14A00j6jrfzX2v0bOLebu05"
}
PRODUCTS = {
    "STARTER_MONTHLY": ("starter", 490, "subscription"),
    "PRO_MONTHLY": ("pro", 2900, "subscription"),
    "LIFETIME": ("lifetime", 8900, "payment"),
}


class RetryBilling(Exception):
    """Unable to establish authoritative payment state. Retry the delivery."""


class SkipBilling(Exception):
    """Deliberately ignore unrelated activity, or flag a catalog mismatch."""

    def __init__(self, status="ignored"):
        self.status = status


@dataclass(frozen=True)
class Product:
    plan: str
    cents: int
    mode: str
    link: str
    price: str


@dataclass(frozen=True)
class Snapshot:
    product: Product
    source: str
    state: str
    email: str
    intent: Optional[str] = None
    invoice: Optional[str] = None
    start: Optional[dt.datetime] = None
    end: Optional[dt.datetime] = None


def live_mode():
    return settings.STRIPE_SECRET_KEY.startswith(("rk_live_", "sk_live_"))


def uses_payment_links():
    return live_mode() or any(getattr(settings, "STRIPE_LINK_" + k) for k in PRODUCTS)


def catalog():
    """Never use sandbox aliases or an inferred price in the live catalog."""
    result = {}
    seen = set()
    for name, spec in PRODUCTS.items():
        link = getattr(settings, "STRIPE_LINK_" + name)
        price = getattr(settings, "STRIPE_PRICE_" + name)
        if (not re.fullmatch(r"plink_[a-zA-Z0-9]{8,}", link)
                or not re.fullmatch(r"price_[a-zA-Z0-9]{8,}", price)
                or link in result or price in seen):
            raise RetryBilling()
        result[link] = Product(*spec, link, price)
        seen.add(price)
    return result


def require_mode(event):
    """Refuse an accidental test/live mix even when the signature is valid."""
    key = settings.STRIPE_SECRET_KEY
    secret = settings.STRIPE_WEBHOOK_SECRET
    local_fixture = key.startswith("sk_test_mock") and settings.ENVIRONMENT != "production"
    if local_fixture and not uses_payment_links() and not event.get("livemode"):
        return
    if (not key.startswith(("rk_live_", "sk_live_", "rk_test_", "sk_test_"))
            or not secret.startswith("whsec_") or "mock" in secret or "mock" in key):
        raise RetryBilling()
    if settings.ENVIRONMENT == "production" and not live_mode():
        raise RetryBilling()
    if event.get("livemode") is not live_mode():
        raise RetryBilling()
    if uses_payment_links():
        catalog()


def identifier(value, prefix):
    if isinstance(value, dict):
        value = value.get("id")
    if not isinstance(value, str) or not re.fullmatch(prefix + r"[A-Za-z0-9_]+", value):
        raise RetryBilling()
    return value


async def read_stripe(path, params=()):
    """Fetch one Stripe object with bounded latency. Never follow redirects."""
    try:
        async with httpx.AsyncClient(
            base_url="https://api.stripe.com/v1/", timeout=5.0, trust_env=False,
            headers={"Authorization": "Bearer " + settings.STRIPE_SECRET_KEY,
                     "Stripe-Version": API_VERSION},
        ) as client:
            response = await client.get(path, params=params)
            response.raise_for_status()
            obj = response.json()
    except (httpx.HTTPError, ValueError):
        raise RetryBilling() from None
    if not isinstance(obj, dict) or obj.get("livemode", live_mode()) is not live_mode():
        raise RetryBilling()
    return obj


def one(collection):
    rows = (collection or {}).get("data") or []
    if not rows:
        raise RetryBilling()
    if len(rows) != 1 or collection.get("has_more"):
        raise SkipBilling("quarantined")
    return rows[0]


def check_amount(obj, field, product):
    amount = obj.get(field)
    if type(amount) is not int or amount != product.cents or obj.get("currency") != "eur":
        raise SkipBilling("quarantined")


def verify_item(item, product):
    price = item.get("price") or {}
    recurring = price.get("recurring") or {}
    if (item.get("quantity") != 1 or price.get("id") != product.price
            or price.get("livemode") is not live_mode()
            or (product.mode == "subscription" and
                (recurring.get("interval") != "month" or recurring.get("interval_count") != 1))
            or (product.mode == "payment" and (recurring or price.get("type") != "one_time"))):
        raise SkipBilling("quarantined")
    check_amount(price, "unit_amount", product)


def checkout_email(session):
    # Payment Link visitors control client_reference_id. Only bind by the same
    # normalized email used for OTP login, never a URL parameter or a new ID.
    raw = (session.get("customer_details") or {}).get("email") or session.get("customer_email")
    try:
        return str(EMAIL.validate_python(raw)).strip().lower()
    except ValidationError:
        raise RetryBilling() from None


def payment_state(intent, product):
    charge = intent.get("latest_charge")
    if not isinstance(charge, dict) or intent.get("livemode") is not live_mode():
        raise RetryBilling()
    if intent.get("status") != "succeeded" or not charge.get("paid"):
        raise RetryBilling()
    check_amount(intent, "amount_received", product)
    check_amount(charge, "amount", product)
    if charge.get("refunded") or charge.get("amount_refunded") == product.cents:
        return "canceled"
    if charge.get("disputed"):
        return "quarantined"
    return "active"


def invoice_subscription(invoice):
    parent = invoice.get("parent") or {}
    return invoice.get("subscription") or (parent.get("subscription_details") or {}).get("subscription")


def invoice_price(line):
    return (((line.get("pricing") or {}).get("price_details") or {}).get("price")
            or (line.get("price") or {}).get("id"))


async def subscription_snapshot(session, product, email):
    sub_id = identifier(session.get("subscription"), "sub_")
    sub = await read_stripe("subscriptions/" + sub_id, [("expand[]", "latest_invoice.payments")])
    if (sub.get("id") != sub_id or sub.get("livemode") is not live_mode()
            or not session.get("customer") or sub.get("customer") != session.get("customer")):
        raise RetryBilling()
    status = sub.get("status")
    if status in ("canceled", "incomplete_expired"):
        return Snapshot(product, sub_id, "canceled", email)
    if status in ("unpaid", "past_due", "paused"):
        return Snapshot(product, sub_id, "past_due", email)
    if status != "active":
        raise RetryBilling()

    # A calendar update does not prove a payment. Use only a settled invoice,
    # even when subscription.updated arrived before invoice.paid.
    verify_item(one(sub.get("items")), product)
    invoice = sub.get("latest_invoice")
    if not isinstance(invoice, dict) or invoice.get("status") != "paid":
        raise RetryBilling()
    if (invoice_subscription(invoice) != sub_id or invoice.get("customer") != sub["customer"]
            or invoice.get("livemode") is not live_mode()):
        raise RetryBilling()
    check_amount(invoice, "amount_paid", product)
    line = one(invoice.get("lines"))
    if invoice_price(line) != product.price or line.get("quantity") != 1:
        raise SkipBilling("quarantined")
    period = line.get("period") or {}
    start, end = period.get("start"), period.get("end")
    if type(start) is not int or type(end) is not int or not 0 < start < end:
        raise RetryBilling()

    # Failed attempts can be present as well as the successful InvoicePayment.
    payments = invoice.get("payments") or {}
    paid = [p for p in payments.get("data", []) if p.get("status") == "paid"]
    if len(paid) != 1 or payments.get("has_more"):
        raise RetryBilling()
    pi_id = identifier((paid[0].get("payment") or {}).get("payment_intent"), "pi_")
    pi = await read_stripe("payment_intents/" + pi_id, [("expand[]", "latest_charge")])
    if pi.get("id") != pi_id:
        raise RetryBilling()
    return Snapshot(
        product, sub_id, payment_state(pi, product), email, pi_id,
        identifier(invoice.get("id"), "in_"),
        dt.datetime.fromtimestamp(start, dt.timezone.utc),
        dt.datetime.fromtimestamp(end, dt.timezone.utc),
    )


async def checkout_snapshot(session_id, expected_link=None, expected_subscription=None):
    """Also used for read-only reconciliation of earlier paid Checkout sessions."""
    products = catalog()
    session_id = identifier(session_id, "cs_live_" if live_mode() else "cs_test_")
    session = await read_stripe("checkout/sessions/" + session_id, [
        ("expand[]", "line_items"), ("expand[]", "payment_intent.latest_charge")
    ])
    if (session.get("id") != session_id or session.get("livemode") is not live_mode()
            or (expected_link and session.get("payment_link") != expected_link)
            or (expected_subscription and session.get("subscription") != expected_subscription)):
        raise RetryBilling()
    product = products.get(session.get("payment_link"))
    if not product:
        raise SkipBilling()
    if session.get("status") != "complete" or session.get("payment_status") != "paid":
        raise RetryBilling()
    if session.get("mode") != product.mode:
        raise SkipBilling("quarantined")
    check_amount(session, "amount_total", product)
    verify_item(one(session.get("line_items")), product)
    email = checkout_email(session)
    if product.mode == "subscription":
        return await subscription_snapshot(session, product, email)
    intent = session.get("payment_intent")
    if not isinstance(intent, dict):
        raise RetryBilling()
    return Snapshot(product, session_id, payment_state(intent, product), email, identifier(intent, "pi_"))


async def resolve_event(event_type, obj):
    """Route only events for this service. A Stripe account may host other products."""
    products = catalog()
    if event_type in CHECKOUT:
        link = obj.get("payment_link")
        if link not in products:
            raise SkipBilling()
        if event_type == CHECKOUT[0] and obj.get("payment_status") != "paid":
            # Asynchronous methods send their own success event.
            raise SkipBilling("pending")
        return await checkout_snapshot(obj.get("id"), expected_link=link)
    if event_type in INVOICES:
        sub_id = invoice_subscription(obj)
        if not sub_id:
            raise SkipBilling()
        prices = {invoice_price(item) for item in (obj.get("lines") or {}).get("data", [])}
    elif event_type in SUBSCRIPTIONS:
        sub_id = obj.get("id")
        prices = {(item.get("price") or {}).get("id") for item in (obj.get("items") or {}).get("data", [])}
    else:
        raise SkipBilling()
    if not prices.intersection(p.price for p in products.values() if p.mode == "subscription"):
        raise SkipBilling()
    sub_id = identifier(sub_id, "sub_")
    sessions = await read_stripe("checkout/sessions", [("subscription", sub_id), ("limit", 2)])
    checkout = one(sessions)
    if checkout.get("payment_link") not in products:
        raise SkipBilling()
    return await checkout_snapshot(checkout.get("id"), checkout["payment_link"], sub_id)


async def apply_snapshot(db: AsyncSession, snapshot: Snapshot, created: int):
    """Apply one verified payment exactly once, within the inbox transaction."""
    kind = "subscription" if snapshot.product.mode == "subscription" else "one_time"
    ent = (await db.execute(select(Entitlement).where(
        Entitlement.source_type == kind, Entitlement.source_id == snapshot.source
    ))).scalar_one_or_none()
    if ent:
        if ent.status == "canceled":
            return "ignored"
        tenant = await db.get(Tenant, ent.tenant_id)
        if not tenant or tenant.email.strip().lower() != snapshot.email:
            return "quarantined"
        if snapshot.state != "canceled" and created < (ent.last_event_created_at or 0):
            return "ignored"
        if snapshot.end and ent.paid_through and snapshot.end < ent.paid_through.replace(tzinfo=dt.timezone.utc):
            return "ignored"
    else:
        if snapshot.state != "active":
            return "ignored"
        tenant = (await db.execute(select(Tenant).where(Tenant.email == snapshot.email))).scalar_one_or_none()
        if not tenant:
            tenant = Tenant(email=snapshot.email, name=snapshot.email.split("@")[0])
            db.add(tenant)
            await db.flush()
        ent = Entitlement(tenant_id=tenant.id, source_type=kind, source_id=snapshot.source)
        db.add(ent)

    ent.status = snapshot.state
    ent.last_event_created_at = max(created, ent.last_event_created_at or 0)
    if snapshot.state == "active":
        ent.plan_code = snapshot.product.plan
        ent.payment_intent = snapshot.intent
        if kind == "subscription":
            ent.current_period_start = snapshot.start
            ent.valid_until = ent.paid_through = snapshot.end
            ent.provisional_deadline = None
            ent.has_authoritative_period = 1
            ent.last_invoice_event_created_at = ent.last_event_created_at
            ent.last_invoice_id = snapshot.invoice
            ent.last_invoice_status = "paid"
    elif snapshot.state == "past_due":
        ent.last_invoice_status = "payment_failed"
    await db.flush()
    return "processed"


async def apply_refund(db: AsyncSession, charge, created):
    """A full refund only applies to the actual charge funding this period."""
    amount = charge.get("amount")
    if type(amount) is not int or amount <= 0 or charge.get("amount_refunded") != amount:
        return "ignored"
    if not charge.get("payment_intent"):
        return "ignored"
    pi_id = identifier(charge["payment_intent"], "pi_")
    ent = (await db.execute(select(Entitlement).where(
        Entitlement.payment_intent == pi_id,
        Entitlement.source_type.in_(("subscription", "one_time")),
    ))).scalar_one_or_none()
    if ent is None:
        # A later checkout re-reads latest_charge and cannot activate a refund.
        return "ignored"
    ent.status = "canceled"
    ent.last_event_created_at = max(created, ent.last_event_created_at or 0)
    await db.flush()
    return "processed"
