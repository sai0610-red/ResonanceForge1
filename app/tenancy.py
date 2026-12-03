"""Who is calling, and which organization's data they may touch.

Every data endpoint depends on `get_tenant`, which resolves a TenantContext. Repository
calls take `tenant.org_id`, so isolation does not depend on each route remembering to
filter.

Credentials resolve to the demo workspace when `DEMO_TOKEN` is configured and the
request sends a matching `X-Demo-Token`, and, in local development with no
DEMO_TOKEN set, anonymous requests do too (the pre-SaaS open mode).
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Optional

from fastapi import Header, HTTPException

from app import db
from app.core.config import get_settings

ROLE_RANK = {"viewer": 0, "member": 1, "admin": 2, "owner": 3}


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


def demo_token_matches(provided: Optional[str]) -> bool:
    expected = get_settings().demo_token
    if not expected or provided is None:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def anonymous_demo_allowed() -> bool:
    """Open local mode: no DEMO_TOKEN configured, not production, not switched off."""
    settings = get_settings()
    return (
        settings.allow_anonymous_demo and not settings.demo_token and not settings.is_production
    )


def demo_context() -> TenantContext:
    org = db.get_or_create_demo_org()
    return TenantContext(org_id=org["id"], role="admin", via="demo")


def require_demo_token(
    x_demo_token: Optional[str] = Header(default=None, alias="X-Demo-Token"),
) -> None:
    """When DEMO_TOKEN is set, require a matching X-Demo-Token header (401 otherwise)."""
    if not get_settings().demo_token:
        return
    if not demo_token_matches(x_demo_token or ""):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid demo token. Send it in the X-Demo-Token header.",
        )


def get_tenant(
    x_demo_token: Optional[str] = Header(default=None, alias="X-Demo-Token"),
) -> TenantContext:
    """Resolve the caller's organization (401 when no usable credential)."""
    if demo_token_matches(x_demo_token):
        return demo_context()
    if anonymous_demo_allowed():
        return demo_context()
    raise HTTPException(
        status_code=401,
        detail="Missing or invalid demo token. Send it in the X-Demo-Token header.",
    )
