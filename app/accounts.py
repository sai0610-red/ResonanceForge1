"""Users, memberships, invitations and API keys (repository layer).

Like app.db, every function that touches an organization's data takes `org_id`
and filters on it. Raise AccountError for business-rule failures; the routers turn
them into HTTP responses.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import db
from app.core.config import get_settings
from app.db_models import ROLES, ApiKey, Invitation, Membership, Organization, User, utcnow
from app.security import (
    generate_api_key,
    generate_invite_token,
    hash_password,
    sha256_hex,
)


class AccountError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.status = status
        self.code = code


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat().replace("+00:00", "Z") if dt else None


def user_to_dict(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "is_active": user.is_active,
        "created_at": _iso(user.created_at),
    }


# --- users ------------------------------------------------------------------


def get_user(user_id: str) -> Optional[User]:
    with db.session_scope() as s:
        return s.get(User, user_id)


def get_user_by_email(email: str) -> Optional[User]:
    with db.session_scope() as s:
        return s.scalar(select(User).where(User.email == email))


def signup(*, email: str, password: str, full_name: Optional[str], org_name: Optional[str],
           plan_defaults: dict[str, Any]) -> tuple[User, Organization]:
    """Create a user, a workspace, and an owner membership in one transaction."""
    try:
        with db.session_scope() as s:
            if s.scalar(select(User.id).where(User.email == email)):
                raise AccountError("An account with this email already exists.", 409, "email_taken")
            user = User(
                id=db.new_id(), email=email, password_hash=hash_password(password),
                full_name=(full_name or "").strip()[:200] or None, is_active=True,
            )
            s.add(user)
            s.flush()
            name = (org_name or "").strip() or f"{user.full_name or email.split('@')[0]}'s workspace"
            org = db.create_organization(s, name=name, **plan_defaults)
            s.add(Membership(id=db.new_id(), org_id=org.id, user_id=user.id, role="owner"))
            return user, org
    except IntegrityError as exc:  # concurrent signup with the same email
        raise AccountError("An account with this email already exists.", 409, "email_taken") from exc


def set_password(user_id: str, password: str) -> User:
    with db.session_scope() as s:
        user = s.get(User, user_id)
        user.password_hash = hash_password(password)
        return user


# --- organizations / memberships ---------------------------------------------


def create_org_for_user(user_id: str, name: str, plan_defaults: dict[str, Any]) -> Organization:
    with db.session_scope() as s:
        org = db.create_organization(s, name=name, **plan_defaults)
        s.add(Membership(id=db.new_id(), org_id=org.id, user_id=user_id, role="owner"))
        return org


def memberships_for_user(user_id: str) -> list[dict[str, Any]]:
    """[{org: {...}, role}] ordered oldest first (the first one is the default org)."""
    with db.session_scope() as s:
        rows = s.execute(
            select(Membership, Organization)
            .join(Organization, Organization.id == Membership.org_id)
            .where(Membership.user_id == user_id)
            .order_by(Membership.created_at, Membership.id)
        ).all()
        return [{"org": db.org_to_dict(o), "role": m.role} for m, o in rows]


def get_membership(org_id: str, user_id: str) -> Optional[Membership]:
    with db.session_scope() as s:
        return s.scalar(
            select(Membership).where(Membership.org_id == org_id, Membership.user_id == user_id)
        )


def list_members(org_id: str) -> list[dict[str, Any]]:
    with db.session_scope() as s:
        rows = s.execute(
            select(Membership, User)
            .join(User, User.id == Membership.user_id)
            .where(Membership.org_id == org_id)
            .order_by(Membership.created_at, Membership.id)
        ).all()
        return [
            {
                "user_id": u.id,
                "email": u.email,
                "full_name": u.full_name,
                "role": m.role,
                "joined_at": _iso(m.created_at),
            }
            for m, u in rows
        ]


def count_members(org_id: str) -> int:
    with db.session_scope() as s:
        return int(
            s.scalar(select(func.count()).select_from(Membership).where(Membership.org_id == org_id))
            or 0
        )


def _owner_count(s, org_id: str) -> int:
    return int(
        s.scalar(
            select(func.count())
            .select_from(Membership)
            .where(Membership.org_id == org_id, Membership.role == "owner")
        )
        or 0
    )


def change_role(org_id: str, user_id: str, role: str) -> dict[str, Any]:
    if role not in ROLES:
        raise AccountError(f"role must be one of {', '.join(ROLES)}", 422, "invalid_role")
    with db.session_scope() as s:
        m = s.scalar(
            select(Membership).where(Membership.org_id == org_id, Membership.user_id == user_id)
        )
        if m is None:
            raise AccountError("Member not found", 404, "not_found")
        if m.role == "owner" and role != "owner" and _owner_count(s, org_id) <= 1:
            raise AccountError("A workspace needs at least one owner.", 409, "last_owner")
        m.role = role
        return {"user_id": user_id, "role": role}


def remove_member(org_id: str, user_id: str) -> None:
    with db.session_scope() as s:
        m = s.scalar(
            select(Membership).where(Membership.org_id == org_id, Membership.user_id == user_id)
        )
        if m is None:
            raise AccountError("Member not found", 404, "not_found")
        if m.role == "owner" and _owner_count(s, org_id) <= 1:
            raise AccountError("A workspace needs at least one owner.", 409, "last_owner")
        s.delete(m)


def rename_org(org_id: str, name: str) -> dict[str, Any]:
    with db.session_scope() as s:
        org = s.get(Organization, org_id)
        org.name = name.strip()[:200]
        return db.org_to_dict(org)


# --- invitations --------------------------------------------------------------


def invite_to_dict(inv: Invitation) -> dict[str, Any]:
    return {
        "id": inv.id,
        "email": inv.email,
        "role": inv.role,
        "expires_at": _iso(inv.expires_at),
        "accepted_at": _iso(inv.accepted_at),
        "created_at": _iso(inv.created_at),
    }


def count_pending_invites(org_id: str) -> int:
    now = utcnow()
    with db.session_scope() as s:
        return int(
            s.scalar(
                select(func.count())
                .select_from(Invitation)
                .where(
                    Invitation.org_id == org_id,
                    Invitation.accepted_at.is_(None),
                    Invitation.expires_at > now,
                )
            )
            or 0
        )


def list_pending_invites(org_id: str) -> list[dict[str, Any]]:
    now = utcnow()
    with db.session_scope() as s:
        rows = s.scalars(
            select(Invitation)
            .where(
                Invitation.org_id == org_id,
                Invitation.accepted_at.is_(None),
                Invitation.expires_at > now,
            )
            .order_by(Invitation.created_at.desc())
        ).all()
        return [invite_to_dict(i) for i in rows]


def create_invite(org_id: str, email: str, role: str, invited_by: Optional[str]) -> tuple[dict, str]:
    """Return (invite dict, plaintext token). Replaces any pending invite for the same email."""
    if role not in ROLES:
        raise AccountError(f"role must be one of {', '.join(ROLES)}", 422, "invalid_role")
    token, token_hash = generate_invite_token()
    ttl = timedelta(days=get_settings().invite_ttl_days)
    with db.session_scope() as s:
        already = s.scalar(
            select(Membership.id)
            .join(User, User.id == Membership.user_id)
            .where(Membership.org_id == org_id, User.email == email)
        )
        if already:
            raise AccountError("That person is already a member.", 409, "already_member")
        for old in s.scalars(
            select(Invitation).where(
                Invitation.org_id == org_id,
                Invitation.email == email,
                Invitation.accepted_at.is_(None),
            )
        ):
            s.delete(old)
        inv = Invitation(
            id=db.new_id(), org_id=org_id, email=email, role=role, token_hash=token_hash,
            invited_by=invited_by, expires_at=utcnow() + ttl,
        )
        s.add(inv)
        s.flush()
        return invite_to_dict(inv), token


def revoke_invite(org_id: str, invite_id: str) -> bool:
    with db.session_scope() as s:
        inv = s.scalar(
            select(Invitation).where(Invitation.id == invite_id, Invitation.org_id == org_id)
        )
        if inv is None:
            return False
        s.delete(inv)
        return True


def find_invite(token: str) -> Optional[tuple[Invitation, Organization]]:
    with db.session_scope() as s:
        row = s.execute(
            select(Invitation, Organization)
            .join(Organization, Organization.id == Invitation.org_id)
            .where(Invitation.token_hash == sha256_hex(token or ""))
        ).first()
        return (row[0], row[1]) if row else None


def invite_state(inv: Invitation) -> str:
    if inv.accepted_at is not None:
        return "accepted"
    if inv.expires_at <= datetime.now(timezone.utc):
        return "expired"
    return "pending"


def accept_invite(invite_id: str, user_id: str) -> Membership:
    """Mark the invite accepted and add the membership (idempotent for an existing member)."""
    with db.session_scope() as s:
        inv = s.get(Invitation, invite_id)
        if inv is None or invite_state(inv) != "pending":
            raise AccountError("This invite is no longer valid.", 410, "invite_invalid")
        m = s.scalar(
            select(Membership).where(Membership.org_id == inv.org_id, Membership.user_id == user_id)
        )
        if m is None:
            m = Membership(id=db.new_id(), org_id=inv.org_id, user_id=user_id, role=inv.role)
            s.add(m)
        inv.accepted_at = utcnow()
        s.flush()
        return m


def create_user(email: str, password: str, full_name: Optional[str]) -> User:
    try:
        with db.session_scope() as s:
            user = User(
                id=db.new_id(), email=email, password_hash=hash_password(password),
                full_name=(full_name or "").strip()[:200] or None, is_active=True,
            )
            s.add(user)
            return user
    except IntegrityError as exc:
        raise AccountError("An account with this email already exists.", 409, "email_taken") from exc


# --- API keys -----------------------------------------------------------------


def api_key_to_dict(k: ApiKey) -> dict[str, Any]:
    return {
        "id": k.id,
        "name": k.name,
        "prefix": k.key_prefix,
        "created_at": _iso(k.created_at),
        "last_used_at": _iso(k.last_used_at),
        "revoked_at": _iso(k.revoked_at),
        "active": k.revoked_at is None,
    }


def create_api_key(org_id: str, name: str, created_by: Optional[str]) -> tuple[dict, str]:
    plaintext, prefix, key_hash = generate_api_key()
    with db.session_scope() as s:
        k = ApiKey(
            id=db.new_id(), org_id=org_id, name=(name or "API key").strip()[:100] or "API key",
            key_prefix=prefix, key_hash=key_hash, created_by=created_by,
        )
        s.add(k)
        s.flush()
        return api_key_to_dict(k), plaintext


def list_api_keys(org_id: str) -> list[dict[str, Any]]:
    with db.session_scope() as s:
        rows = s.scalars(
            select(ApiKey).where(ApiKey.org_id == org_id).order_by(ApiKey.created_at.desc())
        ).all()
        return [api_key_to_dict(k) for k in rows]


def revoke_api_key(org_id: str, key_id: str) -> bool:
    with db.session_scope() as s:
        k = s.scalar(select(ApiKey).where(ApiKey.id == key_id, ApiKey.org_id == org_id))
        if k is None:
            return False
        if k.revoked_at is None:
            k.revoked_at = utcnow()
        return True


def authenticate_api_key(plaintext: str) -> Optional[ApiKey]:
    """Active key for this plaintext, or None. Touches last_used_at at most once a minute."""
    with db.session_scope() as s:
        k = s.scalar(select(ApiKey).where(ApiKey.key_hash == sha256_hex(plaintext)))
        if k is None or k.revoked_at is not None:
            return None
        now = utcnow()
        if k.last_used_at is None or now - k.last_used_at > timedelta(seconds=60):
            k.last_used_at = now
        return k
