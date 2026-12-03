"""Accounts and workspaces: signup / login / sessions, orgs, members, invites, API keys."""

from __future__ import annotations

from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app import accounts, db
from app.core.config import get_settings
from app.core.rate_limit import SlidingWindowRateLimiter, client_ip
from app.db_models import ROLES
from app.security import (
    SESSION_COOKIE,
    create_session_token,
    dummy_verify,
    normalize_email,
    password_problem,
    verify_password,
)
from app.tenancy import (
    Principal,
    TenantContext,
    get_principal,
    get_tenant,
    get_user_principal,
    org_context,
    require_role,
    resolve_principal,
)

router = APIRouter()

# Per-IP window for credential endpoints (signup, login, invite accept, password change).
auth_limiter = SlidingWindowRateLimiter(window_seconds=900)


# --- request bodies ----------------------------------------------------------


class SignupBody(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=256)
    full_name: Optional[str] = Field(default=None, max_length=200)
    org_name: Optional[str] = Field(default=None, max_length=200)


class LoginBody(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=256)


class ChangePasswordBody(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class OrgBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class InviteBody(BaseModel):
    email: str = Field(max_length=320)
    role: str = "member"


class AcceptInviteBody(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: Optional[str] = Field(default=None, max_length=256)
    full_name: Optional[str] = Field(default=None, max_length=200)


class InviteTokenBody(BaseModel):
    token: str = Field(min_length=10, max_length=200)


class RoleBody(BaseModel):
    role: str


class ApiKeyBody(BaseModel):
    name: str = Field(default="API key", max_length=100)


# --- helpers -----------------------------------------------------------------------


def plan_defaults() -> dict:
    """Column values for a new workspace (the free plan)."""
    from app.billing import plan_columns

    return plan_columns("free")


def _limit_auth(request: Request) -> None:
    settings = get_settings()
    hop = "last" if (settings.trusted_proxy_hop or "").strip().lower() == "last" else "first"
    ip = client_ip(request, trusted_proxy=settings.trusted_proxy, hop=hop)
    allowed, retry_after = auth_limiter.check(ip, settings.auth_rate_limit_per_15min)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Too many attempts. Retry in {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)},
        )


def _set_session(response: Response, user) -> str:
    settings = get_settings()
    token = create_session_token(user.id, user.password_hash)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(timedelta(hours=settings.jwt_ttl_hours).total_seconds()),
        httponly=True,
        samesite="lax",
        secure=settings.is_production,
        path="/",
    )
    return token


def _email_or_422(raw: str) -> str:
    email = normalize_email(raw)
    if not email:
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    return email


def _password_or_422(password: Optional[str]) -> str:
    problem = password_problem(password)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    return password  # type: ignore[return-value]


def _account_error(exc: accounts.AccountError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


def _session_payload(user, token: str) -> dict:
    memberships = accounts.memberships_for_user(user.id)
    return {
        "user": accounts.user_to_dict(user),
        "token": token,
        "token_type": "bearer",
        "orgs": [{**m["org"], "role": m["role"]} for m in memberships],
    }


def _org_tenant(org_id: str, principal: Principal, minimum: str) -> TenantContext:
    tenant = org_context(principal, org_id)
    if tenant.is_demo and minimum in ("admin", "owner"):
        raise HTTPException(status_code=403, detail="Not available in the shared demo workspace.")
    require_role(tenant, minimum)
    return tenant


# --- auth ------------------------------------------------------------------------------


@router.post("/api/auth/signup", status_code=201)
def signup(body: SignupBody, request: Request, response: Response):
    """Create an account and its first workspace (the caller becomes owner)."""
    _limit_auth(request)
    email = _email_or_422(body.email)
    password = _password_or_422(body.password)
    try:
        user, org = accounts.signup(
            email=email, password=password, full_name=body.full_name, org_name=body.org_name,
            plan_defaults=plan_defaults(),
        )
    except accounts.AccountError as exc:
        raise _account_error(exc) from exc
    token = _set_session(response, user)
    return _session_payload(user, token)


@router.post("/api/auth/login")
def login(body: LoginBody, request: Request, response: Response):
    _limit_auth(request)
    email = normalize_email(body.email)
    user = accounts.get_user_by_email(email) if email else None
    if user is None:
        dummy_verify(body.password)
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    if not verify_password(body.password, user.password_hash) or not user.is_active:
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    token = _set_session(response, user)
    return _session_payload(user, token)


@router.post("/api/auth/logout")
def logout(response: Response):
    """Clear the session cookie. Bearer tokens expire on their own (JWT_TTL_HOURS)."""
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/api/auth/me")
def me(request: Request):
    """Current identity: user + workspaces, API key org, or demo mode."""
    principal = get_principal(request)
    if principal.kind == "user":
        user = accounts.get_user(principal.user_id)
        tenant = get_tenant(request)
        memberships = accounts.memberships_for_user(user.id)
        return {
            "kind": "user",
            "user": accounts.user_to_dict(user),
            "orgs": [{**m["org"], "role": m["role"]} for m in memberships],
            "active_org_id": tenant.org_id,
            "role": tenant.role,
        }
    tenant = get_tenant(request)
    return {
        "kind": principal.kind,
        "user": None,
        "orgs": [{**db.get_organization(tenant.org_id), "role": tenant.role}],
        "active_org_id": tenant.org_id,
        "role": tenant.role,
    }


@router.post("/api/auth/change-password")
def change_password(body: ChangePasswordBody, request: Request, response: Response):
    """Change password. Existing sessions and bearer tokens stop working; a new one is issued."""
    _limit_auth(request)
    principal = get_user_principal(request)
    user = accounts.get_user(principal.user_id)
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")
    new_password = _password_or_422(body.new_password)
    user = accounts.set_password(user.id, new_password)
    token = _set_session(response, user)
    return {"ok": True, "token": token, "token_type": "bearer"}


# --- workspaces ------------------------------------------------------------------------


@router.get("/api/orgs")
def list_orgs(principal: Principal = Depends(get_user_principal)):
    return [{**m["org"], "role": m["role"]} for m in accounts.memberships_for_user(principal.user_id)]


@router.post("/api/orgs", status_code=201)
def create_org(body: OrgBody, principal: Principal = Depends(get_user_principal)):
    """Create another workspace; the caller is its owner. Starts on the free plan."""
    org = accounts.create_org_for_user(principal.user_id, body.name, plan_defaults())
    return {**db.org_to_dict(org), "role": "owner"}


@router.get("/api/orgs/{org_id}")
def get_org(org_id: str, principal: Principal = Depends(get_principal)):
    tenant = _org_tenant(org_id, principal, "viewer")
    return {**db.get_organization(org_id), "role": tenant.role}


@router.patch("/api/orgs/{org_id}")
def rename_org(org_id: str, body: OrgBody, principal: Principal = Depends(get_principal)):
    """Org settings (name). Owner only."""
    _org_tenant(org_id, principal, "owner")
    return accounts.rename_org(org_id, body.name)


@router.get("/api/orgs/{org_id}/members")
def list_members(org_id: str, principal: Principal = Depends(get_principal)):
    _org_tenant(org_id, principal, "viewer")
    return accounts.list_members(org_id)


@router.patch("/api/orgs/{org_id}/members/{user_id}")
def change_member_role(
    org_id: str, user_id: str, body: RoleBody, principal: Principal = Depends(get_principal)
):
    """Change a member's role. Owner only; the last owner cannot be demoted."""
    _org_tenant(org_id, principal, "owner")
    try:
        return accounts.change_role(org_id, user_id, body.role)
    except accounts.AccountError as exc:
        raise _account_error(exc) from exc


@router.delete("/api/orgs/{org_id}/members/{user_id}")
def remove_member(org_id: str, user_id: str, principal: Principal = Depends(get_principal)):
    """Remove a member. Anyone may leave; admins remove members and viewers; owners anyone."""
    tenant = org_context(principal, org_id)
    if tenant.user_id != user_id:
        require_role(tenant, "admin")
        target = accounts.get_membership(org_id, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="Member not found")
        if target.role in ("owner", "admin"):
            require_role(tenant, "owner")
    try:
        accounts.remove_member(org_id, user_id)
    except accounts.AccountError as exc:
        raise _account_error(exc) from exc
    return {"user_id": user_id, "removed": True}


# --- invites ---------------------------------------------------------------------------


def check_seat_available(org_id: str, *, accepting: bool = False) -> None:
    """402 when the plan's seats (members + pending invites) are used up."""
    from app.billing import enforce_seat_limit

    enforce_seat_limit(org_id, accepting=accepting)


@router.get("/api/orgs/{org_id}/invites")
def list_invites(org_id: str, principal: Principal = Depends(get_principal)):
    _org_tenant(org_id, principal, "admin")
    return accounts.list_pending_invites(org_id)


@router.post("/api/orgs/{org_id}/invites", status_code=201)
def create_invite(org_id: str, body: InviteBody, principal: Principal = Depends(get_principal)):
    """Invite someone by email. Returns the accept link once.

    Email delivery is not wired up yet: share the returned link with the invitee.
    """
    tenant = _org_tenant(org_id, principal, "admin")
    email = _email_or_422(body.email)
    if body.role not in ROLES:
        raise HTTPException(status_code=422, detail=f"role must be one of {', '.join(ROLES)}")
    if body.role == "owner":
        require_role(tenant, "owner")
    check_seat_available(org_id)
    try:
        invite, token = accounts.create_invite(org_id, email, body.role, tenant.user_id)
    except accounts.AccountError as exc:
        raise _account_error(exc) from exc
    base = get_settings().base_url
    return {**invite, "token": token, "accept_url": f"{base}/invite#token={token}"}


@router.delete("/api/orgs/{org_id}/invites/{invite_id}")
def revoke_invite(org_id: str, invite_id: str, principal: Principal = Depends(get_principal)):
    _org_tenant(org_id, principal, "admin")
    if not accounts.revoke_invite(org_id, invite_id):
        raise HTTPException(status_code=404, detail="Invite not found")
    return {"id": invite_id, "revoked": True}


@router.post("/api/invites/preview")
def preview_invite(body: InviteTokenBody, request: Request):
    """What the accept page shows: workspace name, invited email, role, state."""
    _limit_auth(request)
    found = accounts.find_invite(body.token)
    if found is None:
        raise HTTPException(status_code=404, detail="Invite not found")
    inv, org = found
    return {
        "org_name": org.name,
        "email": inv.email,
        "role": inv.role,
        "state": accounts.invite_state(inv),
        "account_exists": accounts.get_user_by_email(inv.email) is not None,
    }


@router.post("/api/invites/accept")
def accept_invite(body: AcceptInviteBody, request: Request, response: Response):
    """Accept an invite.

    Signed in: the account email must match the invite. Not signed in: creates the
    account (password required) unless one already exists for that email, in which
    case the person signs in first.
    """
    _limit_auth(request)
    found = accounts.find_invite(body.token)
    if found is None:
        raise HTTPException(status_code=404, detail="Invite not found")
    inv, org = found
    state = accounts.invite_state(inv)
    if state != "pending":
        raise HTTPException(status_code=410, detail=f"This invite has {state}.")

    principal = resolve_principal(request)
    if principal is not None and principal.kind == "user":
        user = accounts.get_user(principal.user_id)
        if user.email != inv.email:
            raise HTTPException(
                status_code=403, detail="This invite was sent to a different email address."
            )
    else:
        if accounts.get_user_by_email(inv.email) is not None:
            raise HTTPException(
                status_code=401, detail="An account exists for this email. Sign in, then accept."
            )
        password = _password_or_422(body.password)
        try:
            user = accounts.create_user(inv.email, password, body.full_name)
        except accounts.AccountError as exc:
            raise _account_error(exc) from exc

    if accounts.get_membership(org.id, user.id) is None:
        check_seat_available(org.id, accepting=True)
    try:
        membership = accounts.accept_invite(inv.id, user.id)
    except accounts.AccountError as exc:
        raise _account_error(exc) from exc
    token = _set_session(response, user)
    return {**_session_payload(user, token), "org_id": org.id, "role": membership.role}


# --- API keys -----------------------------------------------------------------------------


def check_api_keys_allowed(org_id: str) -> None:
    """402 on plans without API keys (Free)."""
    from app.billing import enforce_api_keys_allowed

    enforce_api_keys_allowed(org_id)


@router.get("/api/orgs/{org_id}/api-keys")
def list_api_keys(org_id: str, principal: Principal = Depends(get_principal)):
    _org_tenant(org_id, principal, "admin")
    return accounts.list_api_keys(org_id)


@router.post("/api/orgs/{org_id}/api-keys", status_code=201)
def create_api_key(org_id: str, body: ApiKeyBody, principal: Principal = Depends(get_principal)):
    """Create a key. The plaintext `key` is in this response only; it is stored hashed."""
    tenant = _org_tenant(org_id, principal, "admin")
    check_api_keys_allowed(org_id)
    info, plaintext = accounts.create_api_key(org_id, body.name, tenant.user_id)
    return {**info, "key": plaintext}


@router.delete("/api/orgs/{org_id}/api-keys/{key_id}")
def revoke_api_key(org_id: str, key_id: str, principal: Principal = Depends(get_principal)):
    _org_tenant(org_id, principal, "admin")
    if not accounts.revoke_api_key(org_id, key_id):
        raise HTTPException(status_code=404, detail="API key not found")
    return {"id": key_id, "revoked": True}
