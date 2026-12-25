"""Password hashing + JWT issuance/verification.

Argon2id is the OWASP-recommended password hash. JWT is used for stateless
access tokens; refresh tokens are also JWT but with a separate `typ` claim and
should additionally be tracked server-side (see `app/services/auth.py`) so they
can be revoked on logout/password-change.
"""

import hmac
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from app.core.config import settings

_hasher = PasswordHasher()  # default params are OWASP-recommended

TokenType = Literal["access", "refresh", "mfa"]


# --- passwords ---------------------------------------------------------------

def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    try:
        _hasher.verify(hashed, password)
        return True
    except VerifyMismatchError:
        return False


def needs_rehash(hashed: str) -> bool:
    return _hasher.check_needs_rehash(hashed)


# --- shared secrets ------------------------------------------------------------

def constant_time_equals(candidate: str | None, expected: str | None) -> bool:
    """Timing-safe string comparison for shared secrets (admin / service tokens).

    Compares UTF-8 bytes with `hmac.compare_digest` (a `str` argument with
    non-ASCII characters would raise TypeError, turning a bad header into a
    500). An unset/empty side never matches, so an unconfigured secret can't
    be "satisfied" by an empty header.
    """
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def is_platform_admin_token(candidate: str | None) -> bool:
    """True iff `candidate` equals the configured PLATFORM_ADMIN_TOKEN."""
    return constant_time_equals(candidate, settings.platform_admin_token)


# --- jwt ---------------------------------------------------------------------

MFA_CHALLENGE_TTL_SECONDS = 300

def _ttl(typ: TokenType) -> int:
    if typ == "access":
        return settings.jwt_access_ttl_seconds
    if typ == "mfa":
        return MFA_CHALLENGE_TTL_SECONDS
    return settings.jwt_refresh_ttl_seconds


def issue_token(
    *,
    subject: UUID | str,
    tenant_id: UUID | str | None,
    product_id: UUID | str | None,
    typ: TokenType = "access",
    extra: dict[str, Any] | None = None,
    ttl_seconds: int | None = None,
) -> tuple[str, str, datetime]:
    """Return `(jwt_string, jti, expires_at)`. Encodes:
    `sub` (user), `tid` (tenant), `pid` (product), `typ`, `iat`, `exp`, `jti`.

    `ttl_seconds` overrides the platform-wide default — services pass a
    per-product TTL here (e.g. for refresh tokens whose lifetime is
    configurable per Product.settings.auth.refresh_ttl_days).
    """
    now = datetime.now(UTC)
    exp = now + timedelta(seconds=ttl_seconds if ttl_seconds is not None else _ttl(typ))
    jti = str(uuid4())
    payload: dict[str, Any] = {
        "sub": str(subject),
        "tid": str(tenant_id) if tenant_id else None,
        "pid": str(product_id) if product_id else None,
        "typ": typ,
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
        "jti": jti,
    }
    if extra:
        payload.update(extra)
    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return token, jti, exp


def decode_token(token: str, *, expected_type: TokenType | None = None) -> dict[str, Any]:
    payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    if expected_type is not None and payload.get("typ") != expected_type:
        raise jwt.InvalidTokenError(f"expected token type {expected_type}, got {payload.get('typ')}")
    return payload
