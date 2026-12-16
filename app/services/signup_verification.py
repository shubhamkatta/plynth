"""Signup email verification.

When `features.signup_email_verification` is on, registering creates the
account INACTIVE and emails a 6-digit code. Entering it proves the person
controls the address (the cheapest strong bot/abuse filter there is), switches
the account on, and — if the product also requires MFA — enrols email-code MFA
in the same step, because the code just entered IS a verified email factor.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import jwt
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import RateLimited, Unauthorized
from app.core.security import decode_token, issue_token
from app.core.tenant import bypass_product, bypass_tenant
from app.models.user import User
from app.schemas.auth import SignupVerificationRequired
from app.services import audit
from app.services import auth as auth_svc
from app.services import mfa as mfa_svc

NAMESPACE = "signup"
TEMPLATE = "signup_verification"
EXPIRES_MINUTES = mfa_svc.MFA_OTP_TTL // 60


async def begin(user: User, *, tolerate_cooldown: bool = False) -> SignupVerificationRequired:
    """Send a code and return the token the client must present with it.

    `tolerate_cooldown`: a login right after signup finds the code still
    fresh. Return the challenge and let the user use the code already in their
    inbox instead of bouncing them with a 429."""
    try:
        await mfa_svc._send_otp(user, namespace=NAMESPACE, template=TEMPLATE)
    except RateLimited:
        if not tolerate_cooldown:
            raise
    return _challenge(user)


def _challenge(user: User) -> SignupVerificationRequired:
    token, _, exp = issue_token(
        subject=user.id, tenant_id=user.tenant_id,
        product_id=user.product_id, typ="verify",
    )
    return SignupVerificationRequired(
        verification_token=token, verification_token_expires_at=exp, email=user.email,
    )


async def _pending_user(db: AsyncSession, token: str) -> User:
    try:
        payload = decode_token(token, expected_type="verify")
    except jwt.PyJWTError as exc:
        raise Unauthorized(f"invalid verification token: {exc}") from exc
    with bypass_product(), bypass_tenant():
        user = await db.get(User, UUID(payload["sub"]))
    # Only a never-verified, still-inactive signup may be switched on here — an
    # admin-deactivated account must not be able to reactivate itself.
    if (
        user is None
        or user.deleted_at is not None
        or user.is_active
        or user.is_verified
    ):
        raise Unauthorized("this signup can't be verified")
    return user


async def resend(db: AsyncSession, *, verification_token: str) -> SignupVerificationRequired:
    user = await _pending_user(db, verification_token)
    return await begin(user)


async def verify(
    db: AsyncSession,
    *,
    verification_token: str,
    code: str,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> tuple[User, str, str, datetime]:
    user = await _pending_user(db, verification_token)
    await mfa_svc._verify_otp(user, code, namespace=NAMESPACE)

    user.is_active = True
    user.is_verified = True
    enrolled = False
    if not user.mfa_method and await auth_svc.feature_enabled(
        db, user.product_id, "mfa_required"
    ):
        user.mfa_method = "email"
        user.mfa_enabled_at = datetime.now(UTC)
        enrolled = True
    await db.flush()
    await audit.record(
        db, action="user.email_verified", actor_user_id=user.id,
        resource_type="user", resource_id=user.id, actor_ip=ip_address,
        diff={"mfa_enrolled": enrolled},
    )
    await auth_svc._send_welcome_email(
        db, product_id=user.product_id, email=user.email, full_name=user.full_name,
    )
    return await auth_svc.complete_login(
        db, user=user, user_agent=user_agent, ip_address=ip_address,
        audit_diff={"mfa_method": user.mfa_method, "signup_verified": True},
    )
