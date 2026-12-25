"""Operator-only Stripe readiness and recovery. No HTTP routes or payment writes.

Run with python -m app.services.stripe_reconcile [--catalog|--apply-missing].
Default is a read-only comparison. Output contains totals, never customer data.
"""
import argparse
import asyncio
import datetime as dt
import json
import logging
from collections import Counter

from sqlalchemy import select, text

from app.core.config import settings
from app.db.models import Entitlement, Tenant
from app.db.session import async_session_maker
from app.services import stripe_checkout as stripe


async def pages(path, **filters):
    params = {**filters, "limit": 100}
    while True:
        obj = await stripe.read_stripe(path, list(params.items()))
        data = obj.get("data")
        if not isinstance(data, list):
            raise stripe.RetryBilling()
        for row in data:
            yield row
        if not obj.get("has_more"):
            return
        if not data or params.get("starting_after") == data[-1].get("id"):
            raise stripe.RetryBilling()
        params["starting_after"] = data[-1]["id"]


async def discover_catalog():
    """Identify exact published links in the connected account. Never guess by amount."""
    if not stripe.live_mode():
        raise stripe.RetryBilling()
    urls = {stripe.PAYMENT_LINKS[spec[0]]: (name, spec) for name, spec in stripe.PRODUCTS.items()}
    result = {}
    async for link in pages("payment_links", active="true"):
        if link.get("url") not in urls:
            continue
        name, spec = urls[link["url"]]
        lid = stripe.identifier(link["id"], "plink_")
        if (link.get("livemode") is not True or link.get("active") is not True
                or "STRIPE_LINK_" + name in result):
            raise stripe.RetryBilling()
        item = stripe.one(await stripe.read_stripe(f"payment_links/{lid}/line_items", [("limit", 2)]))
        price = item.get("price") or {}
        price_id = stripe.identifier(price.get("id"), "price_")
        if (price.get("active") is not True or price_id in result.values()
                or (item.get("adjustable_quantity") or {}).get("enabled")):
            raise stripe.RetryBilling()
        stripe.verify_item(item, stripe.Product(*spec, lid, price_id))
        result["STRIPE_PRICE_" + name] = price_id
        result["STRIPE_LINK_" + name] = lid
    if len(result) != 2 * len(urls):
        raise stripe.RetryBilling()
    return result


async def reconcile(apply_missing=False):
    """Only insert fully verified current, missing grants. Never alter another tenant."""
    stripe.require_mode({"livemode": True})
    for key, value in (await discover_catalog()).items():
        if getattr(settings, key) != value:
            raise stripe.RetryBilling()
    summary = {}
    for product in stripe.catalog().values():
        counts = Counter()
        async for session in pages("checkout/sessions", payment_link=product.link, status="complete"):
            if session.get("livemode") is not True or session.get("payment_link") != product.link:
                raise stripe.RetryBilling()
            if session.get("payment_status") != "paid":
                counts["unpaid"] += 1
                continue
            counts["paid_checkouts"] += 1
            try:
                snap = await stripe.checkout_snapshot(session["id"], product.link)
            except stripe.SkipBilling:
                counts["needs_review"] += 1
                continue
            now = dt.datetime.now(dt.timezone.utc)
            if snap.state != "active" or (snap.end and snap.end <= now) or (snap.start and snap.start > now):
                counts["not_current"] += 1
                continue
            async with async_session_maker() as db:
                if apply_missing and db.get_bind().dialect.name == "sqlite":
                    await db.execute(text("BEGIN IMMEDIATE"))
                ent = (await db.execute(select(Entitlement).where(
                    Entitlement.source_id == snap.source
                ))).scalar_one_or_none()
                if ent:
                    owner = await db.get(Tenant, ent.tenant_id)
                    correct = (owner and owner.email.strip().lower() == snap.email
                               and ent.status == "active" and ent.plan_code == product.plan
                               and ent.payment_intent == snap.intent
                               and ((not ent.valid_until and not snap.end) or
                                    (ent.valid_until and ent.valid_until.replace(tzinfo=dt.timezone.utc) == snap.end)))
                    counts["matched" if correct else "needs_review"] += 1
                elif not apply_missing:
                    counts["missing"] += 1
                else:
                    status = await stripe.apply_snapshot(db, snap, int(session["created"]))
                    if status != "processed":
                        raise stripe.RetryBilling()
                    await db.commit()
                    counts["restored"] += 1
        summary[product.plan] = dict(counts)
    return summary


if __name__ == "__main__":
    logging.disable(logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--catalog", action="store_true", help="Output only validated Payment Link and Price IDs")
    mode.add_argument("--apply-missing", action="store_true", help="Insert missing, verified, unexpired paid access")
    args = parser.parse_args()
    try:
        job = discover_catalog() if args.catalog else reconcile(args.apply_missing)
        print(json.dumps(asyncio.run(job), sort_keys=True))
    except Exception as exc:
        raise SystemExit("Stripe verification did not complete: " + type(exc).__name__) from None
