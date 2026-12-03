"""Password hashing, session tokens (JWT), API keys and invite tokens.

- Passwords: stdlib scrypt (N=2^14, r=8, p=1, 16-byte random salt), compared with
  hmac.compare_digest. No C extensions beyond the standard library.
- Sessions: HS256 JWT signed with JWT_SECRET. The token carries a short fingerprint
  of the user's password hash, so changing the password invalidates old tokens.
- API keys and invite tokens: 32 random bytes (urlsafe), stored only as SHA-256.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import jwt

from app.core.config import get_settings

DEV_JWT_SECRET = "dev-only-insecure-jwt-secret-do-not-use-in-production"
JWT_ALGORITHM = "HS256"
SESSION_COOKIE = "rf_session"

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_DKLEN = 2**14, 8, 1, 64
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 256
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")


class TokenError(Exception):
    """Invalid, expired or tampered session token."""


# --- passwords --------------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = _unb64(digest)
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# Verified against when the email is unknown, so login timing does not reveal
# which emails have accounts.
_DUMMY_HASH: Optional[str] = None


def dummy_verify(password: str) -> None:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _DUMMY_HASH)


def password_problem(password: Optional[str]) -> Optional[str]:
    if not password or len(password) < MIN_PASSWORD_LEN:
        return f"Password must be at least {MIN_PASSWORD_LEN} characters."
    if len(password) > MAX_PASSWORD_LEN:
        return f"Password must be at most {MAX_PASSWORD_LEN} characters."
    return None


def normalize_email(email: Optional[str]) -> Optional[str]:
    value = (email or "").strip().lower()
    return value if _EMAIL_RE.fullmatch(value) and len(value) <= 320 else None


# --- session tokens ---------------------------------------------------------


def jwt_secret() -> str:
    secret = (get_settings().jwt_secret or "").strip()
    if secret:
        return secret
    if get_settings().is_production:
        # validate_for_startup() refuses to boot without it; this is a backstop.
        raise RuntimeError("JWT_SECRET is required when ENV=production")
    return DEV_JWT_SECRET


def password_fingerprint(password_hash: str) -> str:
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


def create_session_token(user_id: str, password_hash: str, ttl: Optional[timedelta] = None) -> str:
    now = datetime.now(timezone.utc)
    ttl = ttl or timedelta(hours=get_settings().jwt_ttl_hours)
    payload = {
        "sub": user_id,
        "typ": "session",
        "pwf": password_fingerprint(password_hash),
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, jwt_secret(), algorithm=JWT_ALGORITHM)


def decode_session_token(token: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(
            token, jwt_secret(), algorithms=[JWT_ALGORITHM], options={"require": ["sub", "exp"]}
        )
    except jwt.PyJWTError as exc:
        raise TokenError(str(exc)) from exc
    if payload.get("typ") != "session":
        raise TokenError("wrong token type")
    return payload


# --- API keys / invite tokens -----------------------------------------------


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Return (plaintext, display_prefix, sha256). Plaintext is shown to the user once."""
    mode = "live" if get_settings().is_production else "test"
    plaintext = f"rf_{mode}_{secrets.token_urlsafe(32)}"
    return plaintext, plaintext[:12], sha256_hex(plaintext)


def looks_like_api_key(value: str) -> bool:
    return value.startswith(("rf_live_", "rf_test_")) and 20 <= len(value) <= 128


def generate_invite_token() -> tuple[str, str]:
    """Return (plaintext, sha256)."""
    token = secrets.token_urlsafe(32)
    return token, sha256_hex(token)
