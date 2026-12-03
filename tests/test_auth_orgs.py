"""Email/password auth, sessions (cookie + bearer), workspaces, RBAC, invites, API keys."""

from __future__ import annotations

from datetime import timedelta

import jwt
import pytest
from sqlalchemy import update

import app.api as api
from app import db
from app.core.config import get_settings
from app.db_models import Invitation
from app.security import (
    DEV_JWT_SECRET,
    create_session_token,
    hash_password,
    verify_password,
)
from tests.conftest import invite_and_join, signup

RUN = {"question": "Triage maintenance work orders that miss SLA."}
SOP = b"Returns SOP\n\nRMA requests arrive by email and are keyed into the ERP."


def _run(c, headers):
    r = c.post("/assess", json=RUN, headers=headers)
    assert r.status_code == 200, r.text[:300]
    return r.headers["X-Assessment-Id"]


# --- password hashing ----------------------------------------------------------


def test_scrypt_hash_roundtrip_and_random_salt():
    h1, h2 = hash_password("s3cret-pass"), hash_password("s3cret-pass")
    assert h1.startswith("scrypt$16384$8$1$") and h1 != h2
    assert verify_password("s3cret-pass", h1) and verify_password("s3cret-pass", h2)
    assert not verify_password("wrong-pass", h1)
    assert not verify_password("s3cret-pass", "garbage")
    assert not verify_password("s3cret-pass", "bcrypt$x$y$z$a$b")


# --- signup / login / session -------------------------------------------------------


def test_signup_creates_user_and_owner_workspace(saas_client):
    r = saas_client.post("/api/auth/signup", json={
        "email": "  Ada@Example.COM ", "password": "correct-horse-1", "full_name": "Ada",
        "org_name": "Acme Fabrication",
    })
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["user"]["email"] == "ada@example.com"
    assert body["orgs"][0]["name"] == "Acme Fabrication" and body["orgs"][0]["role"] == "owner"
    assert body["orgs"][0]["plan_tier"] == "free"
    cookie = r.headers["set-cookie"].lower()
    assert "rf_session=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    # Cookie session works...
    me = saas_client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["user"]["email"] == "ada@example.com"
    assert me.json()["role"] == "owner"
    # ...and so does the bearer token.
    saas_client.cookies.clear()
    assert saas_client.get("/api/auth/me").status_code == 401
    me2 = saas_client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['token']}"})
    assert me2.status_code == 200 and me2.json()["active_org_id"] == body["orgs"][0]["id"]


def test_signup_validation_and_duplicates(saas_client):
    signup(saas_client, "dup@example.com")
    r = saas_client.post("/api/auth/signup", json={"email": "DUP@example.com",
                                                    "password": "another-pass-1"})
    assert r.status_code == 409
    assert saas_client.post("/api/auth/signup", json={"email": "x@example.com",
                                                       "password": "short"}).status_code == 422
    assert saas_client.post("/api/auth/signup", json={"email": "not-an-email",
                                                       "password": "long-enough-1"}).status_code == 422


def test_login_and_bad_password(saas_client):
    signup(saas_client, "bob@example.com", "bob-password-1")
    ok = saas_client.post("/api/auth/login", json={"email": "BOB@example.com",
                                                    "password": "bob-password-1"})
    assert ok.status_code == 200 and ok.json()["token"]
    bad = saas_client.post("/api/auth/login", json={"email": "bob@example.com",
                                                     "password": "nope-nope-1"})
    unknown = saas_client.post("/api/auth/login", json={"email": "who@example.com",
                                                         "password": "nope-nope-1"})
    assert bad.status_code == unknown.status_code == 401
    assert bad.json()["detail"] == unknown.json()["detail"]


def test_logout_clears_cookie(saas_client):
    saas_client.post("/api/auth/signup", json={"email": "l@example.com",
                                                "password": "correct-horse-1"})
    assert saas_client.get("/api/auth/me").status_code == 200
    out = saas_client.post("/api/auth/logout")
    assert out.status_code == 200 and 'rf_session=""' in out.headers["set-cookie"]
    saas_client.cookies.clear()
    assert saas_client.get("/api/auth/me").status_code == 401


def test_jwt_tamper_expiry_and_wrong_secret_are_rejected(saas_client):
    s = signup(saas_client, "jwt@example.com")
    good = s["token"]
    header, payload, sig = good.split(".")
    tampered = f"{header}.{payload}.{sig[:-2]}{'AA' if sig[-2:] != 'AA' else 'BB'}"
    forged = jwt.encode({"sub": s["user_id"], "typ": "session", "exp": 9999999999},
                        "not-the-secret", algorithm="HS256")
    none_alg = jwt.encode({"sub": s["user_id"], "typ": "session", "exp": 9999999999},
                          None, algorithm="none")
    user = __import__("app.accounts", fromlist=["x"]).get_user(s["user_id"])
    expired = create_session_token(user.id, user.password_hash, ttl=timedelta(seconds=-5))
    for bad in (tampered, forged, none_alg, expired, "garbage"):
        r = saas_client.get("/api/auth/me", headers={"Authorization": f"Bearer {bad}"})
        assert r.status_code == 401, bad
    # A token signed with the dev secret but missing the password fingerprint is refused.
    no_pwf = jwt.encode({"sub": s["user_id"], "typ": "session", "exp": 9999999999},
                        DEV_JWT_SECRET, algorithm="HS256")
    assert saas_client.get("/api/auth/me",
                           headers={"Authorization": f"Bearer {no_pwf}"}).status_code == 401
    assert saas_client.get("/api/auth/me", headers=s["headers"]).status_code == 200


def test_change_password_invalidates_old_tokens(saas_client):
    s = signup(saas_client, "pw@example.com", "first-password-1")
    wrong = saas_client.post("/api/auth/change-password", headers=s["headers"],
                             json={"current_password": "nope-nope-1",
                                   "new_password": "second-password-2"})
    assert wrong.status_code == 401
    r = saas_client.post("/api/auth/change-password", headers=s["headers"],
                         json={"current_password": "first-password-1",
                               "new_password": "second-password-2"})
    assert r.status_code == 200
    saas_client.cookies.clear()
    assert saas_client.get("/api/auth/me", headers=s["headers"]).status_code == 401
    assert saas_client.get("/api/auth/me",
                           headers={"Authorization": f"Bearer {r.json()['token']}"}).status_code == 200
    assert saas_client.post("/api/auth/login", json={"email": "pw@example.com",
                                                      "password": "second-password-2"}).status_code == 200


def test_auth_endpoints_are_rate_limited(saas_client, monkeypatch):
    monkeypatch.setenv("AUTH_RATE_LIMIT_PER_15MIN", "3")
    get_settings.cache_clear()
    api.auth_limiter.reset()
    codes = [saas_client.post("/api/auth/login", json={"email": "a@example.com",
                                                        "password": "whatever-1"}).status_code
             for _ in range(4)]
    assert codes[:3] == [401, 401, 401] and codes[3] == 429


def test_production_requires_jwt_secret(monkeypatch):
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("GROQ_API_KEY", "k")
    monkeypatch.setenv("DEMO_TOKEN", "")
    monkeypatch.setenv("DEMO_ENABLED", "false")
    monkeypatch.setenv("JWT_SECRET", "")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="JWT_SECRET"):
            get_settings().validate_for_startup()
        monkeypatch.setenv("JWT_SECRET", "x" * 40)
        get_settings.cache_clear()
        get_settings().validate_for_startup()  # DEMO_TOKEN not needed with DEMO_ENABLED=false
    finally:
        get_settings.cache_clear()


# --- workspaces ---------------------------------------------------------------------


def test_create_and_switch_workspaces(saas_client):
    s = signup(saas_client, "multi@example.com")
    r = saas_client.post("/api/orgs", json={"name": "Second Co"}, headers=s["headers"])
    assert r.status_code == 201 and r.json()["role"] == "owner"
    second = r.json()["id"]
    orgs = saas_client.get("/api/orgs", headers=s["headers"]).json()
    assert {o["id"] for o in orgs} == {s["org_id"], second}
    aid = _run(saas_client, {**s["headers"], "X-Org-Id": second})
    assert [a["id"] for a in saas_client.get(
        "/api/assessments", headers={**s["headers"], "X-Org-Id": second}).json()] == [aid]
    assert saas_client.get("/api/assessments", headers=s["headers"]).json() == []
    me = saas_client.get("/api/auth/me", headers={**s["headers"], "X-Org-Id": second}).json()
    assert me["active_org_id"] == second


def test_cross_org_access_is_404(saas_client):
    a = signup(saas_client, "a@example.com")
    b = signup(saas_client, "b@example.com")
    aid = _run(saas_client, a["headers"])
    assert saas_client.get(f"/api/assessments/{aid}", headers=b["headers"]).status_code == 404
    assert saas_client.get(f"/api/assessments/{aid}/pilot.zip",
                           headers=b["headers"]).status_code == 404
    # Asking for org A explicitly does not help B.
    hb = {**b["headers"], "X-Org-Id": a["org_id"]}
    assert saas_client.get("/api/assessments", headers=hb).status_code == 404
    for path in (f"/api/orgs/{a['org_id']}", f"/api/orgs/{a['org_id']}/members",
                 f"/api/orgs/{a['org_id']}/api-keys", f"/api/orgs/{a['org_id']}/invites"):
        assert saas_client.get(path, headers=b["headers"]).status_code == 404, path
    assert saas_client.post(f"/api/orgs/{a['org_id']}/invites", json={"email": "x@example.com"},
                            headers=b["headers"]).status_code == 404


def test_unauthenticated_requests_get_401(saas_client):
    for method, path in (("get", "/api/assessments"), ("get", "/api/orgs"),
                         ("get", "/api/auth/me"), ("post", "/api/documents")):
        assert getattr(saas_client, method)(path).status_code == 401, path
    assert saas_client.post("/api/assessments/stream", json=RUN).status_code == 401


# --- RBAC matrix ----------------------------------------------------------------------


@pytest.fixture
def team(saas_client):
    owner = signup(saas_client, "owner@example.com")
    owner["headers"]["X-Org-Id"] = owner["org_id"]
    people = {"owner": owner}
    for role in ("admin", "member", "viewer"):
        people[role] = invite_and_join(saas_client, owner, f"{role}@example.com", role)
    aid = _run(saas_client, owner["headers"])
    return saas_client, people, owner["org_id"], aid


ALLOWED = {
    "list_assessments": {"owner", "admin", "member", "viewer"},
    "list_members": {"owner", "admin", "member", "viewer"},
    "run_assessment": {"owner", "admin", "member"},
    "upload_docs": {"owner", "admin", "member"},
    "toggle_share": {"owner", "admin"},
    "create_invite": {"owner", "admin"},
    "create_api_key": {"owner", "admin"},
    "change_role": {"owner"},
    "rename_org": {"owner"},
}


def _action(c, name, h, org, aid):
    if name == "list_assessments":
        return c.get("/api/assessments", headers=h)
    if name == "list_members":
        return c.get(f"/api/orgs/{org}/members", headers=h)
    if name == "run_assessment":
        return c.post("/assess", json=RUN, headers=h)
    if name == "upload_docs":
        return c.post("/api/documents", files=[("files", ("sop.md", SOP, "text/markdown"))],
                      headers=h)
    if name == "toggle_share":
        return c.patch(f"/api/assessments/{aid}/visibility", json={"is_public": True}, headers=h)
    if name == "create_invite":
        return c.post(f"/api/orgs/{org}/invites", json={"email": "new@example.com"}, headers=h)
    if name == "create_api_key":
        return c.post(f"/api/orgs/{org}/api-keys", json={"name": "ci"}, headers=h)
    if name == "change_role":
        return c.patch(f"/api/orgs/{org}/members/{_viewer_id(org)}", json={"role": "viewer"},
                       headers=h)
    if name == "rename_org":
        return c.patch(f"/api/orgs/{org}", json={"name": "Renamed"}, headers=h)
    raise AssertionError(name)


def _viewer_id(org):
    from app import accounts

    return next(m["user_id"] for m in accounts.list_members(org) if m["email"] == "viewer@example.com")


@pytest.mark.parametrize("action", sorted(ALLOWED))
def test_rbac_matrix(team, action):
    c, people, org, aid = team
    for role, person in people.items():
        r = _action(c, action, person["headers"], org, aid)
        if role in ALLOWED[action]:
            assert r.status_code in (200, 201), (action, role, r.status_code, r.text[:200])
        else:
            assert r.status_code == 403, (action, role, r.status_code, r.text[:200])


def test_last_owner_cannot_be_demoted_or_removed(team):
    c, people, org, _ = team
    owner = people["owner"]
    r = c.patch(f"/api/orgs/{org}/members/{owner['user_id']}", json={"role": "admin"},
                headers=owner["headers"])
    assert r.status_code == 409
    assert c.delete(f"/api/orgs/{org}/members/{owner['user_id']}",
                    headers=owner["headers"]).status_code == 409
    # Promote admin to owner; now the original owner can step down.
    admin_id = people["admin"]["user_id"]
    assert c.patch(f"/api/orgs/{org}/members/{admin_id}", json={"role": "owner"},
                   headers=owner["headers"]).status_code == 200
    assert c.patch(f"/api/orgs/{org}/members/{owner['user_id']}", json={"role": "admin"},
                   headers=owner["headers"]).status_code == 200


def test_member_removal_rules(team):
    c, people, org, _ = team
    admin, member, viewer = people["admin"], people["member"], people["viewer"]
    # Admin removes a viewer; cannot remove another admin/owner.
    assert c.delete(f"/api/orgs/{org}/members/{viewer['user_id']}",
                    headers=admin["headers"]).status_code == 200
    assert c.delete(f"/api/orgs/{org}/members/{people['owner']['user_id']}",
                    headers=admin["headers"]).status_code == 403
    # Members cannot remove others, but can leave.
    assert c.delete(f"/api/orgs/{org}/members/{admin['user_id']}",
                    headers=member["headers"]).status_code == 403
    assert c.delete(f"/api/orgs/{org}/members/{member['user_id']}",
                    headers=member["headers"]).status_code == 200
    assert c.get("/api/assessments", headers=member["headers"]).status_code == 404


# --- invites --------------------------------------------------------------------------


def test_invite_create_preview_accept(saas_client):
    owner = signup(saas_client, "o@example.com")
    r = saas_client.post(f"/api/orgs/{owner['org_id']}/invites",
                         json={"email": "New.Person@Example.com", "role": "member"},
                         headers=owner["headers"])
    assert r.status_code == 201
    inv = r.json()
    assert inv["email"] == "new.person@example.com" and "/invite#token=" in inv["accept_url"]
    pending = saas_client.get(f"/api/orgs/{owner['org_id']}/invites", headers=owner["headers"])
    assert [i["id"] for i in pending.json()] == [inv["id"]]
    assert "token" not in pending.json()[0]
    pv = saas_client.post("/api/invites/preview", json={"token": inv["token"]}).json()
    assert pv["state"] == "pending" and pv["account_exists"] is False
    assert saas_client.post("/api/invites/accept", json={"token": inv["token"]}).status_code == 422
    acc = saas_client.post("/api/invites/accept",
                           json={"token": inv["token"], "password": "new-person-1",
                                 "full_name": "New Person"})
    assert acc.status_code == 200 and acc.json()["role"] == "member"
    saas_client.cookies.clear()
    # Reuse is refused; the invitee can sign in and sees the workspace.
    again = saas_client.post("/api/invites/accept",
                             json={"token": inv["token"], "password": "new-person-1"})
    assert again.status_code == 410
    login = saas_client.post("/api/auth/login", json={"email": "new.person@example.com",
                                                       "password": "new-person-1"})
    assert owner["org_id"] in {o["id"] for o in login.json()["orgs"]}
    members = saas_client.get(f"/api/orgs/{owner['org_id']}/members", headers=owner["headers"])
    assert {m["email"] for m in members.json()} == {"o@example.com", "new.person@example.com"}


def test_invite_for_existing_account_requires_matching_signed_in_user(saas_client):
    owner = signup(saas_client, "o2@example.com")
    existing = signup(saas_client, "existing@example.com")
    other = signup(saas_client, "other@example.com")
    tok = saas_client.post(f"/api/orgs/{owner['org_id']}/invites",
                           json={"email": "existing@example.com", "role": "viewer"},
                           headers=owner["headers"]).json()["token"]
    # Anonymous accept cannot hijack an existing account.
    assert saas_client.post("/api/invites/accept",
                            json={"token": tok, "password": "hijack-pass-1"}).status_code == 401
    # Wrong signed-in user.
    assert saas_client.post("/api/invites/accept", json={"token": tok},
                            headers=other["headers"]).status_code == 403
    ok = saas_client.post("/api/invites/accept", json={"token": tok}, headers=existing["headers"])
    assert ok.status_code == 200 and ok.json()["role"] == "viewer"


def test_invite_expiry_and_revocation(saas_client):
    owner = signup(saas_client, "o3@example.com")
    r = saas_client.post(f"/api/orgs/{owner['org_id']}/invites",
                         json={"email": "late@example.com"}, headers=owner["headers"]).json()
    with db.session_scope() as s:
        s.execute(update(Invitation).where(Invitation.id == r["id"]).values(
            expires_at=db.datetime.now(db.timezone.utc) - timedelta(minutes=1)))
    acc = saas_client.post("/api/invites/accept", json={"token": r["token"], "password": "late-pass-1"})
    assert acc.status_code == 410
    assert saas_client.post("/api/invites/preview", json={"token": r["token"]}).json()["state"] == "expired"
    r2 = saas_client.post(f"/api/orgs/{owner['org_id']}/invites",
                          json={"email": "rev@example.com"}, headers=owner["headers"]).json()
    assert saas_client.delete(f"/api/orgs/{owner['org_id']}/invites/{r2['id']}",
                              headers=owner["headers"]).status_code == 200
    assert saas_client.post("/api/invites/accept",
                            json={"token": r2["token"], "password": "rev-pass-11"}).status_code == 404
    assert saas_client.post("/api/invites/accept",
                            json={"token": "x" * 43, "password": "rev-pass-11"}).status_code == 404


def test_invite_existing_member_conflict_and_owner_role_needs_owner(team):
    c, people, org, _ = team
    assert c.post(f"/api/orgs/{org}/invites", json={"email": "member@example.com"},
                  headers=people["owner"]["headers"]).status_code == 409
    assert c.post(f"/api/orgs/{org}/invites", json={"email": "x@example.com", "role": "owner"},
                  headers=people["admin"]["headers"]).status_code == 403
    assert c.post(f"/api/orgs/{org}/invites", json={"email": "x@example.com", "role": "boss"},
                  headers=people["owner"]["headers"]).status_code == 422


# --- API keys ---------------------------------------------------------------------------


def test_api_key_lifecycle_and_scoping(saas_client):
    a = signup(saas_client, "keys-a@example.com")
    b = signup(saas_client, "keys-b@example.com")
    created = saas_client.post(f"/api/orgs/{a['org_id']}/api-keys", json={"name": "CI"},
                               headers=a["headers"])
    assert created.status_code == 201
    key = created.json()["key"]
    assert key.startswith("rf_test_") and created.json()["prefix"] == key[:12]
    listed = saas_client.get(f"/api/orgs/{a['org_id']}/api-keys", headers=a["headers"]).json()
    assert len(listed) == 1 and "key" not in listed[0] and listed[0]["active"] is True

    kh = {"X-API-Key": key}
    aid = _run(saas_client, kh)
    assert [x["id"] for x in saas_client.get("/api/assessments", headers=kh).json()] == [aid]
    assert saas_client.get(f"/api/assessments/{aid}", headers=a["headers"]).status_code == 200
    # Strictly that org: other orgs are invisible, and keys are not admins or users.
    b_aid = _run(saas_client, b["headers"])
    assert saas_client.get(f"/api/assessments/{b_aid}", headers=kh).status_code == 404
    assert saas_client.get("/api/assessments",
                           headers={**kh, "X-Org-Id": b["org_id"]}).status_code == 404
    assert saas_client.post(f"/api/orgs/{a['org_id']}/invites", json={"email": "z@example.com"},
                            headers=kh).status_code == 403
    assert saas_client.get("/api/orgs", headers=kh).status_code == 403
    assert listed[0]["last_used_at"] is None
    used = saas_client.get(f"/api/orgs/{a['org_id']}/api-keys", headers=a["headers"]).json()[0]
    assert used["last_used_at"] is not None

    assert saas_client.delete(f"/api/orgs/{a['org_id']}/api-keys/{used['id']}",
                              headers=b["headers"]).status_code == 404
    assert saas_client.delete(f"/api/orgs/{a['org_id']}/api-keys/{used['id']}",
                              headers=a["headers"]).status_code == 200
    assert saas_client.get("/api/assessments", headers=kh).status_code == 401
    assert saas_client.get("/api/assessments",
                           headers={"X-API-Key": "rf_test_" + "x" * 40}).status_code == 401


def test_demo_token_still_works_alongside_saas(saas_client, monkeypatch):
    monkeypatch.setenv("DEMO_TOKEN", "demo-tok")
    get_settings.cache_clear()
    s = signup(saas_client, "mixed@example.com")
    demo_aid = _run(saas_client, {"X-Demo-Token": "demo-tok"})
    assert saas_client.get(f"/api/assessments/{demo_aid}", headers=s["headers"]).status_code == 404
    assert saas_client.get("/api/assessments", headers={"X-Demo-Token": "bad"}).status_code == 401
    me = saas_client.get("/api/auth/me", headers={"X-Demo-Token": "demo-tok"}).json()
    assert me["kind"] == "demo" and me["orgs"][0]["is_demo"] is True
    monkeypatch.setenv("DEMO_ENABLED", "false")
    get_settings.cache_clear()
    assert saas_client.get("/api/assessments", headers={"X-Demo-Token": "demo-tok"}).status_code == 401


def test_viewer_cannot_use_another_org_via_header(team):
    c, people, org, aid = team
    other = signup(c, "elsewhere@example.com")
    h = {**people["viewer"]["headers"], "X-Org-Id": other["org_id"]}
    assert c.get("/api/assessments", headers=h).status_code == 404
    assert c.get(f"/api/assessments/{aid}", headers=people["viewer"]["headers"]).status_code == 200
