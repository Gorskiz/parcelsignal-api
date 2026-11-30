"""Read-only, membership-scoped Stripe collections, with explicit freshness."""
from __future__ import annotations
import hashlib
import threading
import time
from datetime import UTC, datetime, timedelta

from .billing import load_billing_settings

_cache = {}
_lock = threading.Lock()


def collect(client, *, live, now=None):
    now = now or datetime.now(UTC)
    cutoff = int((now-timedelta(days=30)).timestamp())
    totals, seen, invoices = {}, set(), {}
    for charge in client.v1.charges.list({'limit':100,'expand':['data.invoice']}).auto_paging_iter():
        if charge['id'] in seen or charge.get('livemode') != live or charge.get('status')!='succeeded' or not charge.get('paid') or not charge.get('captured'):
            continue
        seen.add(charge['id'])
        invoice = charge.get('invoice')
        if not invoice:
            continue
        if isinstance(invoice,str):
            invoice = client.v1.invoices.retrieve(invoice)
        invoice_id = invoice['id']
        if invoice_id not in invoices:
            # Always page all lines: expanded invoice lines may be truncated.
            lines = invoice.get('lines') or {}
            if lines.get('has_more') or not lines.get('data'):
                line_items = client.v1.invoices.line_items.list(invoice_id, {'limit':100}).auto_paging_iter()
            else:
                line_items = lines['data']
            products, membership = {}, []
            for line in line_items:
                price = line.get('price') or {}
                product = price.get('product')
                if not product:
                    membership.append(False)
                    continue
                if isinstance(product,str):
                    if product not in products:
                        products[product] = client.v1.products.retrieve(product)
                    product = products[product]
                membership.append((product.get('metadata') or {}).get('parcelsignal_key')=='beta_membership')
            invoices[invoice_id] = bool(membership) and all(membership)
        if not invoices[invoice_id]:
            continue
        currency = charge['currency'].lower()
        t = totals.setdefault(currency,dict(currency=currency,gross_cents=0,refunds_cents=0,net_cents=0,recent_gross_cents=0,recent_refunds_cents=0,recent_net_cents=0))
        gross = int(charge.get('amount_captured',charge['amount']))
        t['gross_cents'] += gross
        if int(charge['created'])>=cutoff:
            t['recent_gross_cents'] += gross
        refund_ids = set()
        for refund in client.v1.refunds.list({'charge':charge['id'],'limit':100}).auto_paging_iter():
            # Refund objects inherit the charge's mode and have no livemode field.
            if refund['id'] in refund_ids or refund.get('status')!='succeeded':
                continue
            refund_ids.add(refund['id'])
            amount = int(refund['amount'])
            t['refunds_cents'] += amount
            if int(refund['created'])>=cutoff:
                t['recent_refunds_cents'] += amount
    for t in totals.values():
        t['net_cents'] = t['gross_cents']-t['refunds_cents']
        t['recent_net_cents'] = t['recent_gross_cents']-t['recent_refunds_cents']
    return {'status':'live','mode':'live' if live else 'test','as_of':now.isoformat(),'currencies':sorted(totals.values(),key=lambda x:x['currency']),
        'scope':'Captured payments on invoices containing only ParcelSignal beta membership items. Net is after successful refunds, before Stripe fees.'}


def summary():
    settings = load_billing_settings()
    if not settings.stripe_secret_key:
        return {'status':'unavailable','message':'Stripe is not configured on the server.'}
    key = hashlib.sha256(settings.stripe_secret_key.encode()).hexdigest()
    with _lock:
        cached = _cache.get(key)
        if cached and time.monotonic()-cached[0]<300:
            return cached[1]
    try:
        import stripe
        # Pin the reporting schema independently of existing checkout/webhooks.
        client = stripe.StripeClient(settings.stripe_secret_key, stripe_version='2024-06-20', max_network_retries=1, http_client=stripe.RequestsClient(timeout=20))
        result = collect(client, live='_live_' in settings.stripe_secret_key)
        with _lock:
            _cache[key] = (time.monotonic(), result)
        return result
    except Exception:
        return {'status':'unavailable','message':'Stripe totals could not be refreshed. Member status is still available. Try again shortly.'}
