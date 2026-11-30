"""Stripe billing for the beta: pay-what-you-want monthly memberships.

During the beta there are no fixed price IDs. Each checkout creates a
subscription at the amount the member chose (minimum ``BETA_MINIMUM_CENTS``)
against a single shared "beta membership" product that is found or created by
metadata at runtime, so the only server configuration required is
``STRIPE_SECRET_KEY`` (plus ``STRIPE_WEBHOOK_SECRET`` for the webhook).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

BETA_MINIMUM_CENTS = 500
BETA_MAXIMUM_CENTS = 100_000
BETA_CURRENCY = "cad"
BETA_PRODUCT_NAME = "ParcelSignal Beta Membership"
BETA_PRODUCT_METADATA_KEY = "parcelsignal_key"
BETA_PRODUCT_METADATA_VALUE = "beta_membership"


@dataclass(frozen=True)
class BillingSettings:
    stripe_secret_key: str | None
    stripe_webhook_secret: str | None
    app_base_url: str

    @property
    def configured(self) -> bool:
        return bool(self.stripe_secret_key and self.app_base_url)


class BillingConfigurationError(RuntimeError):
    pass


def load_billing_settings(env: Mapping[str, str] | None = None) -> BillingSettings:
    values = env or os.environ
    return BillingSettings(
        stripe_secret_key=values.get("STRIPE_SECRET_KEY") or None,
        stripe_webhook_secret=values.get("STRIPE_WEBHOOK_SECRET") or None,
        app_base_url=values.get("APP_BASE_URL", "http://localhost:5173"),
    )


def billing_config_payload(settings: BillingSettings) -> dict[str, Any]:
    return {
        "configured": settings.configured,
        "mode": "beta_pwyw",
        "currency": BETA_CURRENCY,
        "minimum_cents": BETA_MINIMUM_CENTS,
        "maximum_cents": BETA_MAXIMUM_CENTS,
    }


def _stripe(settings: BillingSettings, stripe_module: Any | None) -> Any:
    if not settings.configured or not settings.stripe_secret_key:
        raise BillingConfigurationError("Online checkout is temporarily unavailable.")
    if stripe_module is None:
        import stripe as stripe_module  # type: ignore[no-redef]
    stripe_module.api_key = settings.stripe_secret_key
    return stripe_module


# Cached per secret key so test/live modes (and injected fakes) never collide.
_beta_product_ids: dict[str, str] = {}


def ensure_beta_product(settings: BillingSettings, stripe_module: Any) -> str:
    key = settings.stripe_secret_key or ""
    cached = _beta_product_ids.get(key)
    if cached:
        return cached
    products = stripe_module.Product.list(active=True, limit=100)
    for product in products.get("data", []):
        metadata = product.get("metadata") or {}
        if metadata.get(BETA_PRODUCT_METADATA_KEY) == BETA_PRODUCT_METADATA_VALUE:
            _beta_product_ids[key] = product["id"]
            return product["id"]
    product = stripe_module.Product.create(
        name=BETA_PRODUCT_NAME,
        metadata={BETA_PRODUCT_METADATA_KEY: BETA_PRODUCT_METADATA_VALUE},
    )
    _beta_product_ids[key] = product["id"]
    return product["id"]


def validate_beta_amount(amount_cents: Any) -> int:
    try:
        amount = int(amount_cents)
    except (TypeError, ValueError):
        raise ValueError("Choose a whole-dollar monthly amount.") from None
    if amount < BETA_MINIMUM_CENTS:
        raise ValueError(f"The beta minimum is ${BETA_MINIMUM_CENTS // 100} {BETA_CURRENCY.upper()} per month.")
    if amount > BETA_MAXIMUM_CENTS:
        raise ValueError(f"The beta maximum is ${BETA_MAXIMUM_CENTS // 100} {BETA_CURRENCY.upper()} per month.")
    return amount


def create_beta_checkout_session(
    *,
    email: str,
    amount_cents: int,
    customer_id: str | None = None,
    settings: BillingSettings | None = None,
    stripe_module: Any | None = None,
) -> dict[str, str]:
    settings = settings or load_billing_settings()
    amount = validate_beta_amount(amount_cents)
    stripe = _stripe(settings, stripe_module)
    product_id = ensure_beta_product(settings, stripe)

    if not customer_id:
        customer = stripe.Customer.create(email=email, metadata={"parcelsignal_email": email})
        customer_id = customer["id"]

    base_url = settings.app_base_url.rstrip("/")
    session = stripe.checkout.Session.create(
        mode="subscription",
        customer=customer_id,
        line_items=[
            {
                "price_data": {
                    "currency": BETA_CURRENCY,
                    "product": product_id,
                    "recurring": {"interval": "month"},
                    "unit_amount": amount,
                },
                "quantity": 1,
            }
        ],
        metadata={"parcelsignal_email": email},
        subscription_data={"metadata": {"parcelsignal_email": email}},
        success_url=f"{base_url}/pricing?billing=success&session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{base_url}/pricing?billing=cancelled",
    )
    return {"url": session["url"], "session_id": session["id"], "customer_id": customer_id}


def create_portal_session(
    *,
    customer_id: str,
    settings: BillingSettings | None = None,
    stripe_module: Any | None = None,
) -> dict[str, str]:
    settings = settings or load_billing_settings()
    stripe = _stripe(settings, stripe_module)
    base_url = settings.app_base_url.rstrip("/")
    session = stripe.billing_portal.Session.create(customer=customer_id, return_url=f"{base_url}/account")
    return {"url": session["url"]}


def verify_webhook(
    payload: bytes,
    signature: str | None,
    settings: BillingSettings | None = None,
    stripe_module: Any | None = None,
) -> Any:
    settings = settings or load_billing_settings()
    if not settings.stripe_webhook_secret:
        raise BillingConfigurationError("Billing verification is temporarily unavailable.")
    if not signature:
        raise ValueError("Missing Stripe-Signature header.")
    stripe = _stripe(settings, stripe_module)
    try:
        return stripe.Webhook.construct_event(payload, signature, settings.stripe_webhook_secret)
    except Exception as exc:  # bad payload or signature mismatch
        raise ValueError(f"Webhook verification failed: {exc}") from exc
