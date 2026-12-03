"""Plans, quotas (402), seat / doc / API-key gating, Stripe Checkout + Portal (mocked),
and signature-verified, idempotent webhooks driving plan state.

No network: the Stripe SDK calls in app.stripe_gateway are replaced, while webhook
signatures are checked by the real stripe.Webhook.construct_event.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import timedelta

import pytest

import app.api as api
from app import billing, db, stripe_gateway
from app.core.config import get_settings
from app.db_models import UsageEvent
from tests.conftest import invite_and_join, signup

RUN = {"question": "Triage maintenance work orders that miss SLA."}
WHSEC = "whsec_test_secret_for_unit_tests"


def _doc(i):
    return ("files", (f"sop{i}.md", f"Doc {i}\n\nRMA requests go to the ERP desk.".encode(),
                      "text/markdown"))


@pytest.fixture
def stripe_env(saas_client, monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_dummy_not_real")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WHSEC)
    monkeypatch.setenv("STRIPE_PRICE_PRO", "price_pro_123")
    monkeypatch.setenv("STRIPE_PRICE_TEAM", "price_team_456")
    monkeypatch.setenv("APP_BASE_URL", "https://rf.example.com")
    get_settings.cache_clear()
    calls = {"customer": [], "checkout": [], "portal": []}

    def fake_customer(**kw):
        calls["customer"].append(kw)
        return f"cus_{len(calls['customer'])}"

    def fake_checkout(**kw):
        calls["checkout"].append(kw)
        return "https://checkout.stripe.test/c/pay_abc"

    def fake_portal(**kw):
        calls["portal"].append(kw)
        return "https://billing.stripe.test/p/session_xyz"

    monkeypatch.setattr(stripe_gateway, "create_customer", fake_customer)
    monkeypatch.setattr(stripe_gateway, "create_checkout_session", fake_checkout)
    monkeypatch.setattr(stripe_gateway, "create_portal_session", fake_portal)
    saas_client.stripe_calls = calls
    return saas_client


def _signed(payload: dict, secret: str = WHSEC, ts: int | None = None) -> tuple[bytes, str]:
    body = json.dumps(payload).encode()
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, f"t={ts},v1={sig}"


def _send(c, event: dict, **kw):
    body, header = _signed(event, **kw)
    return c.post("/api/webhooks/stripe", content=body,
                  headers={"Stripe-Signature": header, "Content-Type": "application/json"})


def _event(eid, etype, obj):
    return {"id": eid, "object": "event", "type": etype, "data": {"object": obj}}


# --- catalog / summary -----------------------------------------------------------


def test_plan_catalog_is_public(saas_client):
    r = saas_client.get("/api/billing/plans")
    assert r.status_code == 200
    plans = {p["tier"]: p for p in r.json()["plans"]}
    assert (plans["free"]["price_usd_month"], plans["pro"]["price_usd_month"],
            plans["team"]["price_usd_month"]) == (0, 49, 199)
    assert (plans["free"]["monthly_assessments"], plans["pro"]["monthly_assessments"],
            plans["team"]["monthly_assessments"]) == (3, 25, 150)
    assert (plans["free"]["seats"], plans["pro"]["seats"], plans["team"]["seats"]) == (1, 5, 25)
    assert (plans["free"]["docs_per_assessment"], plans["pro"]["docs_per_assessment"],
            plans["team"]["docs_per_assessment"]) == (2, 5, 10)
    assert [plans[t]["api_keys"] for t in ("free", "pro", "team")] == [False, True, True]
    assert plans["free"]["available"] is True and plans["pro"]["available"] is False
    assert r.json()["billing_configured"] is False


def test_new_workspace_starts_on_free(saas_client):
    s = signup(saas_client, "free@example.com", plan="free")
    b = saas_client.get(f"/api/orgs/{s['org_id']}/billing", headers=s["headers"]).json()
    assert b["plan"]["tier"] == "free"
    assert b["usage"] == {**b["usage"], "assessments_used": 0, "assessments_limit": 3}
    assert b["seats"] == {"used": 1, "limit": 1}
    assert b["api_keys_enabled"] is False and b["can_manage"] is True


# --- quotas -------------------------------------------------------------------------


def test_monthly_quota_returns_402_and_skips_the_llm(saas_client, saas_env):
    s = signup(saas_client, "quota@example.com", plan="free")
    h = s["headers"]
    assert saas_client.post("/assess", json=RUN, headers=h).status_code == 200
    assert saas_client.post("/assess", json=RUN, headers=h).status_code == 200
    r = saas_client.post("/api/assessments/stream", json=RUN, headers=h)
    assert r.status_code == 200 and "event: complete" in r.text
    before = saas_env["llm"]
    for path in ("/assess", "/api/assessments/stream"):
        over = saas_client.post(path, json=RUN, headers=h)
        assert over.status_code == 402, path
        detail = over.json()["detail"]
        assert detail["error"] == "quota_exceeded" and detail["limit"] == 3 and detail["used"] == 3
        assert detail["upgrade_url"] == "/app#billing"
    assert saas_env["llm"] == before
    usage = saas_client.get(f"/api/orgs/{s['org_id']}/billing", headers=h).json()["usage"]
    assert usage["assessments_used"] == 3
    assert len(saas_client.get("/api/assessments", headers=h).json()) == 3


def test_failed_run_is_not_billed(saas_client, monkeypatch):
    s = signup(saas_client, "fail@example.com", plan="free")

    def boom(**_kw):
        raise RuntimeError("model exploded")

    monkeypatch.setattr(api, "run_assessment", boom)
    assert saas_client.post("/assess", json=RUN, headers=s["headers"]).status_code == 502
    monkeypatch.setattr(api, "run_diagnostician", boom)
    r = saas_client.post("/api/assessments/stream", json=RUN, headers=s["headers"])
    assert "event: error" in r.text
    assert billing.assessments_used(s["org_id"]) == 0


def test_usage_resets_each_calendar_month(saas_client):
    s = signup(saas_client, "month@example.com", plan="free")
    last_month = billing.period_bounds()[0] - timedelta(days=2)
    with db.session_scope() as sess:
        for _ in range(3):
            sess.add(UsageEvent(id=db.new_id(), org_id=s["org_id"], event_type="assessment.run",
                                created_at=last_month))
    assert billing.assessments_used(s["org_id"]) == 0
    assert saas_client.post("/assess", json=RUN, headers=s["headers"]).status_code == 200


def test_demo_workspace_bypasses_quota(saas_client, monkeypatch):
    monkeypatch.setenv("DEMO_TOKEN", "demo-tok")
    get_settings.cache_clear()
    for _ in range(5):
        assert saas_client.post("/assess", json=RUN,
                                headers={"X-Demo-Token": "demo-tok"}).status_code == 200


def test_upgraded_plan_raises_the_quota(saas_client):
    s = signup(saas_client, "up@example.com", plan="free")
    for _ in range(3):
        saas_client.post("/assess", json=RUN, headers=s["headers"])
    assert saas_client.post("/assess", json=RUN, headers=s["headers"]).status_code == 402
    billing.set_org_plan(s["org_id"], "pro")
    assert saas_client.post("/assess", json=RUN, headers=s["headers"]).status_code == 200


# --- seat / doc / API key gating -------------------------------------------------------


def test_seat_limit_counts_members_and_pending_invites(saas_client):
    s = signup(saas_client, "seats@example.com", plan="free")
    url = f"/api/orgs/{s['org_id']}/invites"
    r = saas_client.post(url, json={"email": "p1@example.com"}, headers=s["headers"])
    assert r.status_code == 402 and r.json()["detail"]["error"] == "seat_limit"
    billing.set_org_plan(s["org_id"], "pro")  # 5 seats: owner + 4
    for i in range(4):
        assert saas_client.post(url, json={"email": f"p{i}@example.com"},
                                headers=s["headers"]).status_code == 201
    assert saas_client.post(url, json={"email": "p9@example.com"},
                            headers=s["headers"]).status_code == 402


def test_accept_blocked_when_plan_shrank(saas_client):
    owner = signup(saas_client, "shrink@example.com", plan="pro")
    tok = saas_client.post(f"/api/orgs/{owner['org_id']}/invites",
                           json={"email": "late@example.com"},
                           headers=owner["headers"]).json()["token"]
    billing.set_org_plan(owner["org_id"], "free")
    r = saas_client.post("/api/invites/accept", json={"token": tok, "password": "late-pass-11"})
    assert r.status_code == 402


def test_doc_limit_per_plan(saas_client):
    free = signup(saas_client, "docs-free@example.com", plan="free")
    r = saas_client.post("/api/documents", files=[_doc(i) for i in range(3)], headers=free["headers"])
    assert r.status_code == 402 and r.json()["detail"]["error"] == "doc_limit"
    assert saas_client.post("/api/documents", files=[_doc(i) for i in range(2)],
                            headers=free["headers"]).status_code == 200
    team = signup(saas_client, "docs-team@example.com", plan="team")
    ok = saas_client.post("/api/documents", files=[_doc(i) for i in range(10)], headers=team["headers"])
    assert ok.status_code == 200 and len(ok.json()["documents"]) == 10  # above RAG_MAX_FILES=5
    assert saas_client.post("/api/documents", files=[_doc(i) for i in range(11)],
                            headers=team["headers"]).status_code == 402


def test_api_keys_need_pro_or_team(saas_client):
    s = signup(saas_client, "keys@example.com", plan="free")
    url = f"/api/orgs/{s['org_id']}/api-keys"
    r = saas_client.post(url, json={"name": "ci"}, headers=s["headers"])
    assert r.status_code == 402 and r.json()["detail"]["error"] == "api_keys_unavailable"
    billing.set_org_plan(s["org_id"], "pro")
    assert saas_client.post(url, json={"name": "ci"}, headers=s["headers"]).status_code == 201


def test_api_key_runs_count_against_the_org_quota(saas_client):
    s = signup(saas_client, "keyquota@example.com", plan="pro")
    key = saas_client.post(f"/api/orgs/{s['org_id']}/api-keys", json={"name": "ci"},
                           headers=s["headers"]).json()["key"]
    billing.set_org_plan(s["org_id"], "pro")
    with db.session_scope() as sess:
        for _ in range(25):
            sess.add(UsageEvent(id=db.new_id(), org_id=s["org_id"], event_type="assessment.run"))
    r = saas_client.post("/assess", json=RUN, headers={"X-API-Key": key})
    assert r.status_code == 402


# --- Stripe Checkout / Portal ---------------------------------------------------------------


def test_checkout_503_when_stripe_not_configured(saas_client):
    s = signup(saas_client, "nostripe@example.com", plan="free")
    r = saas_client.post(f"/api/orgs/{s['org_id']}/billing/checkout", json={"plan": "pro"},
                         headers=s["headers"])
    assert r.status_code == 503
    assert saas_client.post(f"/api/orgs/{s['org_id']}/billing/portal",
                            headers=s["headers"]).status_code == 503


def test_checkout_creates_customer_once_and_returns_url(stripe_env):
    c = stripe_env
    s = signup(c, "buyer@example.com", plan="free")
    url = f"/api/orgs/{s['org_id']}/billing/checkout"
    r = c.post(url, json={"plan": "pro"}, headers=s["headers"])
    assert r.status_code == 200 and r.json()["url"].startswith("https://checkout.stripe.test/")
    assert c.post(url, json={"plan": "team"}, headers=s["headers"]).status_code == 200
    assert len(c.stripe_calls["customer"]) == 1
    assert c.stripe_calls["customer"][0]["email"] == "buyer@example.com"
    first, second = c.stripe_calls["checkout"]
    assert first["price_id"] == "price_pro_123" and second["price_id"] == "price_team_456"
    assert first["org_id"] == s["org_id"] and first["customer_id"] == "cus_1"
    assert first["success_url"].startswith("https://rf.example.com/app")
    assert db.get_organization(s["org_id"])["stripe_customer_id"] == "cus_1"
    assert c.post(url, json={"plan": "enterprise"}, headers=s["headers"]).status_code == 422


def test_checkout_and_portal_are_owner_only(stripe_env):
    c = stripe_env
    owner = signup(c, "own@example.com", plan="team")
    owner["headers"]["X-Org-Id"] = owner["org_id"]
    admin = invite_and_join(c, owner, "adm@example.com", "admin")
    for path, body in (("checkout", {"plan": "pro"}), ("portal", None)):
        r = c.post(f"/api/orgs/{owner['org_id']}/billing/{path}", json=body, headers=admin["headers"])
        assert r.status_code == 403, path
    # Billing summary is readable by any member, but only owners can manage.
    b = c.get(f"/api/orgs/{owner['org_id']}/billing", headers=admin["headers"]).json()
    assert b["can_manage"] is False


def test_checkout_blocked_with_live_subscription_and_portal_flow(stripe_env):
    c = stripe_env
    s = signup(c, "sub@example.com", plan="free")
    portal = f"/api/orgs/{s['org_id']}/billing/portal"
    assert c.post(portal, headers=s["headers"]).status_code == 409  # no customer yet
    _send(c, _event("evt_co_1", "checkout.session.completed", {
        "id": "cs_1", "customer": "cus_live", "subscription": "sub_live",
        "client_reference_id": s["org_id"], "metadata": {"org_id": s["org_id"], "plan": "pro"},
    }))
    r = c.post(f"/api/orgs/{s['org_id']}/billing/checkout", json={"plan": "team"},
               headers=s["headers"])
    assert r.status_code == 409
    p = c.post(portal, headers=s["headers"])
    assert p.status_code == 200 and p.json()["url"].startswith("https://billing.stripe.test/")
    assert c.stripe_calls["portal"][0]["customer_id"] == "cus_live"


def test_demo_workspace_cannot_buy(stripe_env, monkeypatch):
    monkeypatch.setenv("DEMO_TOKEN", "demo-tok")
    get_settings.cache_clear()
    demo = db.get_or_create_demo_org()
    r = stripe_env.post(f"/api/orgs/{demo['id']}/billing/checkout", json={"plan": "pro"},
                        headers={"X-Demo-Token": "demo-tok"})
    assert r.status_code == 403


# --- webhooks ------------------------------------------------------------------------------


def test_webhook_signature_is_verified(stripe_env):
    c = stripe_env
    event = _event("evt_sig", "invoice.payment_failed", {"customer": "cus_x"})
    assert _send(c, event).status_code == 200
    assert _send(c, event, secret="whsec_wrong").status_code == 400
    assert _send(c, event, ts=int(time.time()) - 3600).status_code == 400  # outside tolerance
    body, _ = _signed(event)
    assert c.post("/api/webhooks/stripe", content=body).status_code == 400  # no header
    tampered_body, header = _signed(event)
    r = c.post("/api/webhooks/stripe", content=tampered_body.replace(b"cus_x", b"cus_y"),
               headers={"Stripe-Signature": header})
    assert r.status_code == 400


def test_webhook_503_without_secret(saas_client):
    body, header = _signed(_event("evt_1", "ping", {}))
    r = saas_client.post("/api/webhooks/stripe", content=body, headers={"Stripe-Signature": header})
    assert r.status_code == 503


def test_webhook_lifecycle_upgrade_change_past_due_cancel(stripe_env):
    c = stripe_env
    s = signup(c, "life@example.com", plan="free")
    org_id = s["org_id"]

    r = _send(c, _event("evt_1", "checkout.session.completed", {
        "id": "cs_1", "customer": "cus_9", "subscription": "sub_9",
        "client_reference_id": org_id, "metadata": {"org_id": org_id, "plan": "pro"},
    }))
    assert r.json() == {"received": True, "duplicate": False, "outcome": "upgraded:pro"}
    org = db.get_organization(org_id)
    assert (org["plan_tier"], org["monthly_assessment_limit"], org["seat_limit"]) == ("pro", 25, 5)
    assert org["stripe_subscription_id"] == "sub_9" and org["subscription_status"] == "active"

    # Plan change in the portal: price switches to Team.
    _send(c, _event("evt_2", "customer.subscription.updated", {
        "id": "sub_9", "customer": "cus_9", "status": "active",
        "items": {"data": [{"price": {"id": "price_team_456"}}]}, "metadata": {},
    }))
    org = db.get_organization(org_id)
    assert (org["plan_tier"], org["monthly_assessment_limit"], org["seat_limit"]) == ("team", 150, 25)

    _send(c, _event("evt_3", "invoice.payment_failed", {"customer": "cus_9", "subscription": "sub_9"}))
    assert db.get_organization(org_id)["subscription_status"] == "past_due"
    assert db.get_organization(org_id)["plan_tier"] == "team"  # grace period: access kept

    _send(c, _event("evt_4", "customer.subscription.updated", {
        "id": "sub_9", "customer": "cus_9", "status": "active",
        "items": {"data": [{"price": {"id": "price_pro_123"}}]},
    }))
    org = db.get_organization(org_id)
    assert org["plan_tier"] == "pro" and org["subscription_status"] == "active"  # downgrade

    _send(c, _event("evt_5", "customer.subscription.deleted", {
        "id": "sub_9", "customer": "cus_9", "status": "canceled",
    }))
    org = db.get_organization(org_id)
    assert (org["plan_tier"], org["monthly_assessment_limit"], org["seat_limit"]) == ("free", 3, 1)
    assert org["subscription_status"] == "canceled" and org["stripe_subscription_id"] is None
    assert org["stripe_customer_id"] == "cus_9"  # kept for the portal / resubscribe


def test_webhook_ended_status_downgrades(stripe_env):
    c = stripe_env
    s = signup(c, "unpaid@example.com", plan="free")
    _send(c, _event("evt_a", "checkout.session.completed", {
        "customer": "cus_u", "subscription": "sub_u", "metadata": {"org_id": s["org_id"], "plan": "team"},
    }))
    _send(c, _event("evt_b", "customer.subscription.updated", {
        "id": "sub_u", "customer": "cus_u", "status": "unpaid",
        "items": {"data": [{"price": {"id": "price_team_456"}}]},
    }))
    org = db.get_organization(s["org_id"])
    assert org["plan_tier"] == "free" and org["subscription_status"] == "unpaid"


def test_webhook_replay_is_idempotent(stripe_env):
    c = stripe_env
    s = signup(c, "replay@example.com", plan="free")
    upgrade = _event("evt_same", "checkout.session.completed", {
        "customer": "cus_r", "subscription": "sub_r", "metadata": {"org_id": s["org_id"], "plan": "pro"},
    })
    assert _send(c, upgrade).json()["duplicate"] is False
    _send(c, _event("evt_cancel", "customer.subscription.deleted", {"id": "sub_r", "customer": "cus_r"}))
    assert db.get_organization(s["org_id"])["plan_tier"] == "free"
    # Stripe retries the old upgrade event: it must not re-upgrade a canceled org.
    replay = _send(c, upgrade)
    assert replay.status_code == 200 and replay.json() == {"received": True, "duplicate": True}
    assert db.get_organization(s["org_id"])["plan_tier"] == "free"


def test_webhook_unknown_org_and_unhandled_types_are_acknowledged(stripe_env):
    c = stripe_env
    r = _send(c, _event("evt_x", "checkout.session.completed",
                        {"customer": "cus_nobody", "metadata": {"org_id": "missing", "plan": "pro"}}))
    assert r.status_code == 200 and r.json()["outcome"] == "ignored"
    r2 = _send(c, _event("evt_y", "charge.succeeded", {"id": "ch_1"}))
    assert r2.status_code == 200 and r2.json()["outcome"] == "unhandled"


def test_webhook_cannot_upgrade_another_org_by_customer(stripe_env):
    """Events resolve orgs by our own metadata / stored Stripe ids, never by guesswork."""
    c = stripe_env
    a = signup(c, "wa@example.com", plan="free")
    b = signup(c, "wb@example.com", plan="free")
    _send(c, _event("evt_wa", "checkout.session.completed", {
        "customer": "cus_a", "subscription": "sub_a", "metadata": {"org_id": a["org_id"], "plan": "pro"},
    }))
    _send(c, _event("evt_wa2", "customer.subscription.updated", {
        "id": "sub_a", "customer": "cus_a", "status": "active",
        "items": {"data": [{"price": {"id": "price_team_456"}}]},
    }))
    assert db.get_organization(a["org_id"])["plan_tier"] == "team"
    assert db.get_organization(b["org_id"])["plan_tier"] == "free"
