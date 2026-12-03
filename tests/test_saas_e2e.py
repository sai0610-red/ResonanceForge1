"""One end-to-end pass through the SaaS, the way the browser UI drives it.

Cookie session (no bearer header), X-Org-Id for the active workspace, Free plan
limits, upgrade through a signed Stripe webhook (Stripe API calls mocked), API key,
teammate invite, share toggle, sign-out. Plus the HTML routes the UI is served from.
"""

from __future__ import annotations

from app import db
from tests.test_billing import _event, _send, stripe_env  # noqa: F401  (fixture)

RUN = {"question": "Route warranty claims from the service inbox to the right engineer."}


def test_page_routes_serve_the_ui(saas_client):
    c = saas_client
    landing = c.get("/")
    assert landing.status_code == 200 and "text/html" in landing.headers["content-type"]
    for price in ("$0", "$49", "$199"):
        assert price in landing.text
    assert "/signup" in landing.text and "/login" in landing.text
    for path in ("/app", "/login", "/signup", "/invite"):
        r = c.get(path)
        assert r.status_code == 200 and "text/html" in r.headers["content-type"], path
    assert 'id="orgSwitcher"' in c.get("/app").text
    for asset in ("/static/saas.js", "/static/workspace.js", "/static/auth.js",
                  "/static/landing.js", "/static/saas.css"):
        assert c.get(asset).status_code == 200, asset


def test_signup_to_paid_team_journey(stripe_env):  # noqa: F811
    c = stripe_env

    # 1. Sign up in the browser: the session lives in the HttpOnly cookie.
    r = c.post("/api/auth/signup", json={"email": "founder@acme.test", "password": "s3cure-pass-1",
                                          "name": "Ada", "org_name": "Acme Ops"})
    assert r.status_code == 201, r.text
    assert "rf_session" in c.cookies
    org_id = r.json()["orgs"][0]["id"]
    h = {"X-Org-Id": org_id}
    me = c.get("/api/auth/me", headers=h).json()
    assert me["user"]["email"] == "founder@acme.test" and me["active_org_id"] == org_id
    assert me["orgs"][0]["role"] == "owner"

    def billing():
        b = c.get(f"/api/orgs/{org_id}/billing", headers=h)
        assert b.status_code == 200, b.text
        return b.json()

    b = billing()
    assert b["plan"]["tier"] == "free" and b["can_manage"] is True
    assert (b["usage"]["assessments_used"], b["usage"]["assessments_limit"]) == (0, 3)

    # 2. Run an assessment; it lands in this workspace's history, private by default.
    run = c.post("/assess", json=RUN, headers=h)
    assert run.status_code == 200, run.text[:300]
    aid = run.headers["X-Assessment-Id"]
    assert billing()["usage"]["assessments_used"] == 1
    history = c.get("/api/assessments", headers=h).json()
    assert [a["id"] for a in history] == [aid]
    assert c.get(f"/r/{aid}").status_code == 404
    assert c.get(f"/api/reports/{aid}").status_code == 404

    # 3. Share toggle: public opens the link, private closes it again.
    vis = c.patch(f"/api/assessments/{aid}/visibility", json={"is_public": True}, headers=h)
    assert vis.status_code == 200 and vis.json()["is_public"] is True
    assert c.get(f"/r/{aid}").status_code == 200
    assert c.get(f"/api/reports/{aid}").json()["id"] == aid
    c.patch(f"/api/assessments/{aid}/visibility", json={"is_public": False}, headers=h)
    assert c.get(f"/api/reports/{aid}").status_code == 404

    # 4. Free plan: 3 per month, then 402 with an upgrade link; no API keys.
    for _ in range(2):
        assert c.post("/assess", json=RUN, headers=h).status_code == 200
    over = c.post("/assess", json=RUN, headers=h)
    assert over.status_code == 402
    assert over.json()["detail"]["upgrade_url"] == "/app#billing"
    assert c.post(f"/api/orgs/{org_id}/api-keys", json={"name": "ci"}, headers=h).status_code == 402

    # 5. Upgrade: Checkout session, then Stripe's signed webhook flips the plan.
    co = c.post(f"/api/orgs/{org_id}/billing/checkout", json={"plan": "pro"}, headers=h)
    assert co.status_code == 200 and co.json()["url"].startswith("https://checkout.stripe.test/")
    customer = c.stripe_calls["customer"][0]
    assert customer["email"] == "founder@acme.test"
    hook = _send(c, _event("evt_e2e_1", "checkout.session.completed", {
        "id": "cs_e2e", "customer": "cus_1", "subscription": "sub_e2e",
        "client_reference_id": org_id, "metadata": {"org_id": org_id, "plan": "pro"},
    }))
    assert hook.json()["outcome"] == "upgraded:pro"
    b = billing()
    assert b["plan"]["tier"] == "pro" and b["usage"]["assessments_limit"] == 25
    assert b["has_subscription"] is True
    assert c.post("/assess", json=RUN, headers=h).status_code == 200
    assert billing()["usage"]["assessments_used"] == 4
    portal = c.post(f"/api/orgs/{org_id}/billing/portal", headers=h)
    assert portal.status_code == 200 and portal.json()["url"].startswith("https://billing.stripe.test/")

    # 6. API key: plaintext shown once, then it works on its own (no cookie).
    k = c.post(f"/api/orgs/{org_id}/api-keys", json={"name": "ci"}, headers=h)
    assert k.status_code == 201, k.text
    key = k.json()["key"]
    listed = c.get(f"/api/orgs/{org_id}/api-keys", headers=h).json()
    assert len(listed) == 1 and "key" not in listed[0] and key.startswith(listed[0]["prefix"])
    cookies = dict(c.cookies)
    c.cookies.clear()
    via_key = c.get("/api/assessments", headers={"X-API-Key": key})
    assert via_key.status_code == 200 and len(via_key.json()) == 4
    for name, value in cookies.items():
        c.cookies.set(name, value)

    # 7. Invite a teammate; they accept, see the history, but cannot change sharing.
    inv = c.post(f"/api/orgs/{org_id}/invites", json={"email": "eng@acme.test", "role": "member"},
                 headers=h)
    assert inv.status_code == 201 and "/invite#token=" in inv.json()["accept_url"]
    assert billing()["seats"] == {"used": 2, "limit": 5}  # owner + pending invite
    c.cookies.clear()
    acc = c.post("/api/invites/accept", json={"token": inv.json()["token"],
                                              "password": "teammate-pass-1"})
    assert acc.status_code == 200, acc.text
    assert len(c.get("/api/assessments", headers=h).json()) == 4
    assert c.patch(f"/api/assessments/{aid}/visibility", json={"is_public": True},
                   headers=h).status_code == 403
    assert c.post(f"/api/orgs/{org_id}/billing/checkout", json={"plan": "team"},
                  headers=h).status_code == 403
    members = c.get(f"/api/orgs/{org_id}/members", headers=h).json()
    assert sorted(m["role"] for m in members) == ["member", "owner"]

    # 8. Sign out clears the session.
    assert c.post("/api/auth/logout").status_code in (200, 204)
    assert c.get("/api/auth/me").status_code == 401

    # Nothing leaked into the demo workspace.
    demo = db.get_or_create_demo_org()
    assert db.list_assessments(org_id=demo["id"]) == []
