"""The only module that calls Stripe. Small functions so tests can replace them.

Uses the official `stripe` SDK with a per-call api_key (no global state). Errors are
logged without request bodies and surface to clients as a generic 502.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import stripe
from fastapi import HTTPException

from app.core.config import get_settings

logger = logging.getLogger("resonanceforge.stripe")


def _key() -> str:
    key = (get_settings().stripe_secret_key or "").strip()
    if not key:
        raise HTTPException(
            status_code=503,
            detail="Billing is not configured on this server (STRIPE_SECRET_KEY is not set).",
        )
    return key


def _fail(exc: Exception, action: str) -> HTTPException:
    logger.warning("stripe_error action=%s type=%s", action, exc.__class__.__name__)
    return HTTPException(status_code=502, detail="Stripe request failed. Please try again.")


def create_customer(*, org_id: str, org_name: str, email: str | None) -> str:
    try:
        customer = stripe.Customer.create(
            api_key=_key(), name=org_name, email=email or None, metadata={"org_id": org_id}
        )
    except stripe.StripeError as exc:
        raise _fail(exc, "customer.create") from exc
    return customer["id"]


def create_checkout_session(*, customer_id: str, price_id: str, org_id: str, plan: str,
                            success_url: str, cancel_url: str) -> str:
    try:
        session = stripe.checkout.Session.create(
            api_key=_key(),
            mode="subscription",
            customer=customer_id,
            line_items=[{"price": price_id, "quantity": 1}],
            client_reference_id=org_id,
            metadata={"org_id": org_id, "plan": plan},
            subscription_data={"metadata": {"org_id": org_id, "plan": plan}},
            allow_promotion_codes=True,
            success_url=success_url,
            cancel_url=cancel_url,
        )
    except stripe.StripeError as exc:
        raise _fail(exc, "checkout.create") from exc
    return session["url"]


def create_portal_session(*, customer_id: str, return_url: str) -> str:
    try:
        session = stripe.billing_portal.Session.create(
            api_key=_key(), customer=customer_id, return_url=return_url
        )
    except stripe.StripeError as exc:
        raise _fail(exc, "portal.create") from exc
    return session["url"]


def verify_webhook(payload: bytes, signature: str | None) -> dict[str, Any]:
    """Verify the Stripe-Signature header (HMAC-SHA256, 5-minute tolerance); return the event."""
    secret = (get_settings().stripe_webhook_secret or "").strip()
    if not secret:
        raise HTTPException(
            status_code=503, detail="Webhooks are not configured (STRIPE_WEBHOOK_SECRET is not set)."
        )
    if not signature:
        raise HTTPException(status_code=400, detail="Missing Stripe-Signature header")
    try:
        stripe.Webhook.construct_event(payload, signature, secret)
    except stripe.SignatureVerificationError as exc:
        raise HTTPException(status_code=400, detail="Invalid Stripe signature") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid payload") from exc
    return json.loads(payload)
