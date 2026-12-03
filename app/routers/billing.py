"""Billing API: public plan catalog, org billing summary, Stripe Checkout / Portal, webhooks."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app import accounts, billing, db, stripe_gateway
from app.core.config import get_settings
from app.tenancy import Principal, get_principal, org_context, require_role

router = APIRouter()


class CheckoutBody(BaseModel):
    plan: str


@router.get("/api/billing/plans")
def list_plans():
    """Public plan catalog (prices in USD per month)."""
    return {"plans": [p.public() for p in billing.PLANS.values()],
            "billing_configured": billing.billing_configured()}


@router.get("/api/orgs/{org_id}/billing")
def org_billing(org_id: str, principal: Principal = Depends(get_principal)):
    tenant = org_context(principal, org_id)
    require_role(tenant, "viewer")
    return billing.billing_summary(org_id, tenant.role)


def _owner_org(org_id: str, principal: Principal) -> dict:
    tenant = org_context(principal, org_id)
    if tenant.is_demo:
        raise HTTPException(status_code=403, detail="Billing is not available for the demo workspace.")
    require_role(tenant, "owner")
    return db.get_organization(org_id)


@router.post("/api/orgs/{org_id}/billing/checkout")
def start_checkout(org_id: str, body: CheckoutBody, principal: Principal = Depends(get_principal)):
    """Owner only. Returns a Stripe Checkout URL for the Pro or Team plan."""
    org = _owner_org(org_id, principal)
    plan = (body.plan or "").lower()
    if plan not in billing.PAID_TIERS:
        raise HTTPException(status_code=422, detail="plan must be 'pro' or 'team'")
    if org["stripe_subscription_id"] and org["subscription_status"] in billing.LIVE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="This workspace already has a subscription. Use Manage billing to change plans.",
        )
    price_id = billing.price_id_for(plan)
    stripe_gateway._key()  # 503 early when billing is not configured
    if not price_id:
        raise HTTPException(status_code=503,
                            detail=f"STRIPE_PRICE_{plan.upper()} is not configured on this server.")
    customer_id = org["stripe_customer_id"]
    if not customer_id:
        user = accounts.get_user(principal.user_id) if principal.user_id else None
        customer_id = stripe_gateway.create_customer(
            org_id=org_id, org_name=org["name"], email=user.email if user else None
        )
        billing.set_stripe_customer(org_id, customer_id)
    base = get_settings().base_url
    url = stripe_gateway.create_checkout_session(
        customer_id=customer_id, price_id=price_id, org_id=org_id, plan=plan,
        success_url=f"{base}/app?billing=success#billing",
        cancel_url=f"{base}/app?billing=cancelled#billing",
    )
    return {"url": url}


@router.post("/api/orgs/{org_id}/billing/portal")
def open_portal(org_id: str, principal: Principal = Depends(get_principal)):
    """Owner only. Returns a Stripe Billing Portal URL (change plan, card, invoices, cancel)."""
    org = _owner_org(org_id, principal)
    stripe_gateway._key()
    if not org["stripe_customer_id"]:
        raise HTTPException(status_code=409, detail="No billing account yet. Upgrade first.")
    url = stripe_gateway.create_portal_session(
        customer_id=org["stripe_customer_id"], return_url=f"{get_settings().base_url}/app#billing"
    )
    return {"url": url}


@router.post("/api/webhooks/stripe")
async def stripe_webhook(request: Request):
    """Stripe → us. Signature-verified; each event id is applied at most once."""
    payload = await request.body()
    event = stripe_gateway.verify_webhook(payload, request.headers.get("stripe-signature"))
    return billing.process_webhook_event(event)
