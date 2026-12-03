"""Who is calling, and which organization's data they may touch.

Credentials, checked in this order:
1. `X-API-Key: rf_live_...` / `rf_test_...`: a per-org key. Acts with the `member`
   role in exactly that org.
2. `Authorization: Bearer <jwt>`: a user session.
3. `X-Demo-Token`: the shared demo workspace, when DEMO_TOKEN is configured and
   DEMO_ENABLED is true. Kept so the original demo, tests and evals still work.
4. `rf_session` cookie (HttpOnly, SameSite=Lax): a user session from the web UI.
5. No credential, local development only, no DEMO_TOKEN configured: demo workspace
   (the pre-SaaS open mode). Never in production.

For users, the active org comes from the `X-Org-Id` header, or else their oldest
membership. Repository calls take `tenant.org_id`, so isolation does not depend on
each route remembering to filter.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Optional

from fastapi import Header, HTTPException, Request

from app import accounts, db
from app.core.config import get_settings
from app.security import SESSION_COOKIE, TokenError, decode_session_token, password_fingerprint

ROLE_RANK = {"viewer": 0, "member": 1, "admin": 2, "owner": 3}
API_KEY_ROLE = "member"


@dataclass(frozen=True)
class Principal:
    kind: str  # "user" | "api_key" | "demo"
    user_id: Optional[str] = None
    api_key_id: Optional[str] = None
    api_key_org_id: Optional[str] = None


@dataclass(frozen=True)
class TenantContext:
    org_id: str
    role: str
    via: str  # "demo" | "session" | "api_key"
    user_id: Optional[str] = None
    api_key_id: Optional[str] = None

    @property
    def is_demo(self) -> bool:
        return self.via == "demo"

    def has_role(self, minimum: str) -> bool:
        return ROLE_RANK.get(self.role, -1) >= ROLE_RANK[minimum]


def _unauthorized(detail: str = "Authentication required. Sign in, or send X-API-Key "
                  "or X-Demo-Token.") -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"})


def require_role(tenant: TenantContext, minimum: str) -> None:
    if not tenant.has_role(minimum):
        raise HTTPException(
            status_code=403, detail=f"This action needs the {minimum} role or higher."
        )


# --- demo workspace ------------------------------------------------------------


def demo_token_matches(provided: Optional[str]) -> bool:
    settings = get_settings()
    expected = settings.demo_token
    if not settings.demo_enabled or not expected or provided is None:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def anonymous_demo_allowed() -> bool:
    """Open local mode: no DEMO_TOKEN configured, not production, not switched off."""
    settings = get_settings()
    return (
        settings.demo_enabled
        and settings.allow_anonymous_demo
        and not settings.demo_token
        and not settings.is_production
    )


def demo_context() -> TenantContext:
    org = db.get_or_create_demo_org()
    return TenantContext(org_id=org["id"], role="admin", via="demo")


def require_demo_token(
    x_demo_token: Optional[str] = Header(default=None, alias="X-Demo-Token"),
) -> None:
    """Legacy dependency: when DEMO_TOKEN is set, require a matching X-Demo-Token."""
    if not get_settings().demo_token:
        return
    if not demo_token_matches(x_demo_token or ""):
        raise _unauthorized("Missing or invalid demo token. Send it in the X-Demo-Token header.")


# --- principals --------------------------------------------------------------------


def _user_from_token(token: str) -> Optional[str]:
    """User id for a valid session token whose password fingerprint still matches."""
    try:
        payload = decode_session_token(token)
    except TokenError:
        return None
    user = accounts.get_user(str(payload["sub"]))
    if user is None or not user.is_active:
        return None
    if payload.get("pwf") != password_fingerprint(user.password_hash):
        return None  # password changed since this token was issued
    return user.id


def resolve_principal(request: Request) -> Optional[Principal]:
    """The caller's identity, None when anonymous. Raises 401 for a bad explicit credential."""
    api_key = (request.headers.get("x-api-key") or "").strip()
    if api_key:
        key = accounts.authenticate_api_key(api_key)
        if key is None:
            raise _unauthorized("Invalid or revoked API key.")
        return Principal(kind="api_key", api_key_id=key.id, api_key_org_id=key.org_id)

    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        user_id = _user_from_token(auth[7:].strip())
        if user_id is None:
            raise _unauthorized("Invalid or expired session token.")
        return Principal(kind="user", user_id=user_id)

    demo_header = request.headers.get("x-demo-token")
    if demo_header is not None and get_settings().demo_token:
        if demo_token_matches(demo_header):
            return Principal(kind="demo")
        raise _unauthorized("Missing or invalid demo token. Send it in the X-Demo-Token header.")

    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie:
        user_id = _user_from_token(cookie)
        if user_id is not None:
            return Principal(kind="user", user_id=user_id)

    if anonymous_demo_allowed():
        return Principal(kind="demo")
    return None


def get_principal(request: Request) -> Principal:
    principal = resolve_principal(request)
    if principal is None:
        raise _unauthorized()
    return principal


def get_user_principal(request: Request) -> Principal:
    """Routes that only make sense for a signed-in person (account, workspaces)."""
    principal = get_principal(request)
    if principal.kind != "user":
        raise HTTPException(status_code=403, detail="Sign in with a user account for this action.")
    return principal


def org_context(principal: Principal, org_id: str) -> TenantContext:
    """TenantContext for `org_id`, or 404 when the principal has no access to it."""
    if principal.kind == "api_key":
        if principal.api_key_org_id != org_id:
            raise HTTPException(status_code=404, detail="Workspace not found")
        return TenantContext(org_id=org_id, role=API_KEY_ROLE, via="api_key",
                             api_key_id=principal.api_key_id)
    if principal.kind == "demo":
        ctx = demo_context()
        if ctx.org_id != org_id:
            raise HTTPException(status_code=404, detail="Workspace not found")
        return ctx
    membership = accounts.get_membership(org_id, principal.user_id)
    if membership is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return TenantContext(org_id=org_id, role=membership.role, via="session",
                         user_id=principal.user_id)


def get_tenant(request: Request) -> TenantContext:
    """Resolve the caller's active organization (401 without a usable credential)."""
    principal = get_principal(request)
    requested = (request.headers.get("x-org-id") or "").strip()
    if principal.kind == "user" and not requested:
        memberships = accounts.memberships_for_user(principal.user_id)
        if not memberships:
            raise HTTPException(status_code=403, detail="You are not a member of any workspace.")
        first = memberships[0]
        return TenantContext(org_id=first["org"]["id"], role=first["role"], via="session",
                             user_id=principal.user_id)
    if principal.kind == "api_key":
        return org_context(principal, requested or principal.api_key_org_id)
    if principal.kind == "demo":
        return demo_context() if not requested else org_context(principal, requested)
    return org_context(principal, requested)
