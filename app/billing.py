"""Plans, quotas, usage metering and Stripe subscription state.

The plan catalog below is the single source of truth for limits. An organization's
`plan_tier`, `monthly_assessment_limit` and `seat_limit` columns are written from it
whenever the plan changes (signup, Stripe webhook), so limits can also be raised for
one org by hand in the database without a code change.

Stripe is only called from app.stripe_gateway; this module never talks to the network.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import delete, func, select

from app import accounts, db
from app.core.config import get_settings
from app.db_models import Organization, UsageEvent, utcnow

logger = logging.getLogger("resonanceforge.billing")

ASSESSMENT_EVENT = "assessment.run"
UPGRADE_PATH = "/app#billing"
# Stripe subscription statuses that end paid access (the org drops to free).
ENDED_STATUSES = {"canceled", "unpaid", "incomplete_expired"}
# Statuses where a subscription exists and Checkout would create a second one.
LIVE_STATUSES = {"active", "trialing", "past_due", "incomplete"}


@dataclass(frozen=True)
class Plan:
    tier: str
    name: str
    price_usd_month: int
    monthly_assessments: int
    seats: int
    docs_per_assessment: int
    api_keys: bool
    price_env: Optional[str]  # env var holding the Stripe Price id

    def public(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("price_env")
        data["available"] = self.price_env is None or bool(price_id_for(self.tier))
        return data


PLANS: dict[str, Plan] = {
    "free": Plan("free", "Free", 0, 3, 1, 2, False, None),
    "pro": Plan("pro", "Pro", 49, 25, 5, 5, True, "STRIPE_PRICE_PRO"),
    "team": Plan("team", "Team", 199, 150, 25, 10, True, "STRIPE_PRICE_TEAM"),
}
PAID_TIERS = ("pro", "team")


def get_plan(tier: Optional[str]) -> Plan:
    return PLANS.get((tier or "free").lower(), PLANS["free"])


def plan_columns(tier: str) -> dict[str, Any]:
    plan = get_plan(tier)
    return {
        "plan_tier": plan.tier,
        "monthly_assessment_limit": plan.monthly_assessments,
        "seat_limit": plan.seats,
    }


def price_id_for(tier: str) -> str:
    settings = get_settings()
    return {"pro": settings.stripe_price_pro, "team": settings.stripe_price_team}.get(tier, "") or ""


def tier_for_price(price_id: Optional[str]) -> Optional[str]:
    if not price_id:
        return None
    for tier in PAID_TIERS:
        if price_id_for(tier) and price_id_for(tier) == price_id:
            return tier
    return None


def billing_configured() -> bool:
    return bool((get_settings().stripe_secret_key or "").strip())


# --- usage / quotas ---------------------------------------------------------------


def period_bounds(now: Optional[datetime] = None) -> tuple[datetime, datetime]:
    """Current calendar month in UTC: [start, next month start)."""
    now = now or datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(
        month=start.month + 1
    )
    return start, end


def assessments_used(org_id: str, now: Optional[datetime] = None) -> int:
    start, end = period_bounds(now)
    with db.session_scope() as s:
        return int(
            s.scalar(
                select(func.count())
                .select_from(UsageEvent)
                .where(
                    UsageEvent.org_id == org_id,
                    UsageEvent.event_type == ASSESSMENT_EVENT,
                    UsageEvent.created_at >= start,
                    UsageEvent.created_at < end,
                )
            )
            or 0
        )


def _payment_required(code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(
        status_code=402,
        detail={"error": code, "message": message, "upgrade_url": UPGRADE_PATH, **extra},
    )


def _org(org_id: str) -> dict[str, Any]:
    org = db.get_organization(org_id)
    if org is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return org


def check_assessment_quota(tenant) -> None:
    """402 when the org has used its monthly assessments. The demo workspace is exempt."""
    if tenant.is_demo:
        return
    org = _org(tenant.org_id)
    used = assessments_used(tenant.org_id)
    limit = int(org["monthly_assessment_limit"])
    if used >= limit:
        raise _payment_required(
            "quota_exceeded",
            f"Your {get_plan(org['plan_tier']).name} plan includes {limit} assessments per "
            f"month and {used} have been used. Upgrade to run more.",
            plan=org["plan_tier"],
            limit=limit,
            used=used,
        )


def record_usage(tenant, event_type: str, assessment_id: Optional[str] = None,
                 metadata: Optional[dict] = None) -> str:
    event_id = db.new_id()
    with db.session_scope() as s:
        s.add(
            UsageEvent(
                id=event_id, org_id=tenant.org_id, user_id=tenant.user_id, event_type=event_type,
                assessment_id=assessment_id,
                metadata_json={"via": tenant.via, **(metadata or {})},
            )
        )
    return event_id


def refund_usage(event_id: Optional[str], org_id: str) -> None:
    """Failed runs do not count against the quota."""
    if not event_id:
        return
    with db.session_scope() as s:
        s.execute(delete(UsageEvent).where(UsageEvent.id == event_id, UsageEvent.org_id == org_id))


def seats_used(org_id: str) -> int:
    return accounts.count_members(org_id) + accounts.count_pending_invites(org_id)


def enforce_seat_limit(org_id: str, *, accepting: bool = False) -> None:
    """402 when members (+ pending invites, when inviting) would exceed seat_limit."""
    org = _org(org_id)
    if org["is_demo"]:
        return
    used = accounts.count_members(org_id) if accepting else seats_used(org_id)
    limit = int(org["seat_limit"])
    if used >= limit:
        raise _payment_required(
            "seat_limit",
            f"Your {get_plan(org['plan_tier']).name} plan includes {limit} seat"
            f"{'s' if limit != 1 else ''} (members plus pending invites). Upgrade to add people.",
            plan=org["plan_tier"],
            limit=limit,
            used=used,
        )


def doc_limit_for(tenant) -> int:
    if tenant.is_demo:
        return get_settings().rag_max_files
    return get_plan(_org(tenant.org_id)["plan_tier"]).docs_per_assessment


def enforce_doc_limit(tenant, n_files: int) -> None:
    if tenant.is_demo:
        return
    org = _org(tenant.org_id)
    limit = get_plan(org["plan_tier"]).docs_per_assessment
    if n_files > limit:
        raise _payment_required(
            "doc_limit",
            f"Your {get_plan(org['plan_tier']).name} plan allows {limit} documents per "
            f"assessment; you sent {n_files}. Upgrade for more.",
            plan=org["plan_tier"],
            limit=limit,
            used=n_files,
        )


def enforce_api_keys_allowed(org_id: str) -> None:
    org = _org(org_id)
    if not get_plan(org["plan_tier"]).api_keys:
        raise _payment_required(
            "api_keys_unavailable",
            "API keys are included in the Pro and Team plans.",
            plan=org["plan_tier"],
        )


def billing_summary(org_id: str, role: str) -> dict[str, Any]:
    org = _org(org_id)
    plan = get_plan(org["plan_tier"])
    start, end = period_bounds()
    return {
        "org_id": org_id,
        "plan": plan.public(),
        "subscription_status": org["subscription_status"],
        "has_stripe_customer": bool(org["stripe_customer_id"]),
        "has_subscription": bool(org["stripe_subscription_id"]),
        "usage": {
            "assessments_used": assessments_used(org_id),
            "assessments_limit": int(org["monthly_assessment_limit"]),
            "period_start": start.isoformat().replace("+00:00", "Z"),
            "period_end": end.isoformat().replace("+00:00", "Z"),
        },
        "seats": {"used": seats_used(org_id), "limit": int(org["seat_limit"])},
        "docs_per_assessment": plan.docs_per_assessment,
        "api_keys_enabled": plan.api_keys,
        "billing_configured": billing_configured(),
        "can_manage": role == "owner" and not org["is_demo"],
        "is_demo": org["is_demo"],
    }


# --- plan changes -----------------------------------------------------------------


def _apply_plan(org: Organization, tier: str) -> None:
    for key, value in plan_columns(tier).items():
        setattr(org, key, value)


def set_org_plan(org_id: str, tier: str, status: str = "active") -> dict[str, Any]:
    """Change an org's plan directly (admin tooling and tests; Stripe uses webhooks)."""
    with db.session_scope() as s:
        org = s.get(Organization, org_id)
        _apply_plan(org, tier)
        org.subscription_status = status
        return db.org_to_dict(org)


def set_stripe_customer(org_id: str, customer_id: str) -> None:
    with db.session_scope() as s:
        s.get(Organization, org_id).stripe_customer_id = customer_id


def _find_org(s, *, org_id: Optional[str] = None, subscription_id: Optional[str] = None,
              customer_id: Optional[str] = None) -> Optional[Organization]:
    if org_id:
        org = s.get(Organization, org_id)
        if org:
            return org
    if subscription_id:
        org = s.scalar(select(Organization).where(Organization.stripe_subscription_id == subscription_id))
        if org:
            return org
    if customer_id:
        return s.scalar(select(Organization).where(Organization.stripe_customer_id == customer_id))
    return None


def _subscription_tier(sub: dict) -> Optional[str]:
    items = ((sub.get("items") or {}).get("data")) or []
    for item in items:
        tier = tier_for_price(((item.get("price") or {}).get("id")))
        if tier:
            return tier
    plan = ((sub.get("metadata") or {}).get("plan") or "").lower()
    return plan if plan in PAID_TIERS else None


def handle_stripe_event(s, event: dict) -> str:
    """Apply one verified Stripe event inside the caller's transaction. Returns an outcome tag."""
    etype = event.get("type", "")
    obj = ((event.get("data") or {}).get("object")) or {}
    meta = obj.get("metadata") or {}

    if etype == "checkout.session.completed":
        org = _find_org(s, org_id=meta.get("org_id") or obj.get("client_reference_id"),
                        customer_id=obj.get("customer"))
        tier = (meta.get("plan") or "").lower()
        if org is None or tier not in PAID_TIERS:
            return "ignored"
        org.stripe_customer_id = obj.get("customer") or org.stripe_customer_id
        org.stripe_subscription_id = obj.get("subscription") or org.stripe_subscription_id
        _apply_plan(org, tier)
        org.subscription_status = "active"
        return f"upgraded:{tier}"

    if etype in ("customer.subscription.updated", "customer.subscription.created"):
        org = _find_org(s, org_id=meta.get("org_id"), subscription_id=obj.get("id"),
                        customer_id=obj.get("customer"))
        if org is None:
            return "ignored"
        status = obj.get("status") or "active"
        org.subscription_status = status
        if status in ENDED_STATUSES:
            _apply_plan(org, "free")
            return "downgraded:free"
        org.stripe_subscription_id = obj.get("id") or org.stripe_subscription_id
        org.stripe_customer_id = obj.get("customer") or org.stripe_customer_id
        tier = _subscription_tier(obj)
        if tier:
            _apply_plan(org, tier)
            return f"plan:{tier}"
        return "status_only"

    if etype == "customer.subscription.deleted":
        org = _find_org(s, org_id=meta.get("org_id"), subscription_id=obj.get("id"),
                        customer_id=obj.get("customer"))
        if org is None:
            return "ignored"
        _apply_plan(org, "free")
        org.subscription_status = "canceled"
        org.stripe_subscription_id = None
        return "canceled"

    if etype == "invoice.payment_failed":
        org = _find_org(s, subscription_id=obj.get("subscription"), customer_id=obj.get("customer"))
        if org is None:
            return "ignored"
        org.subscription_status = "past_due"
        return "past_due"

    return "unhandled"


def process_webhook_event(event: dict) -> dict[str, Any]:
    """Record the event id and apply it in one transaction (exactly-once per event id)."""
    from sqlalchemy.exc import IntegrityError

    from app.db_models import StripeWebhookEvent

    event_id = str(event.get("id") or "")
    if not event_id:
        raise HTTPException(status_code=400, detail="Event has no id")
    try:
        with db.session_scope() as s:
            s.add(StripeWebhookEvent(id=event_id, type=str(event.get("type", ""))[:100],
                                     received_at=utcnow()))
            s.flush()
            outcome = handle_stripe_event(s, event)
            s.get(StripeWebhookEvent, event_id).outcome = outcome[:64]
    except IntegrityError:
        logger.info("stripe_webhook duplicate event_id=%s", event_id)
        return {"received": True, "duplicate": True}
    logger.info("stripe_webhook event_id=%s type=%s outcome=%s", event_id, event.get("type"), outcome)
    return {"received": True, "duplicate": False, "outcome": outcome}
