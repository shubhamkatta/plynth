"""Auth flows: register, login, refresh, logout, password change.

Every auth flow is scoped to a Product. `register` and `login` take an
explicit `product_id` from the route's `RequireProduct` dependency.
"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from typing import Any
from uuid import UUID, uuid4

import jwt
import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import throttle
from app.core.config import settings
from app.core.database import session_scope
from app.core.exceptions import Conflict, NotFound, SignupClosed, Unauthorized
from app.core.security import (
    decode_token,
    hash_password,
    issue_token,
    needs_rehash,
    redact_email,
    verify_password,
    verify_password_dummy,
)
from app.core.tenant import (
    bypass_product,
    bypass_tenant,
    set_current_product,
    set_current_tenant,
)
from app.models.product import Product
from app.models.tenant import Tenant, TenantType
from app.models.user import PasswordResetToken, RefreshToken, User
from app.services import audit, rbac
from app.services import tenant as tenant_svc
from app.services.subscription import start_trial

log = structlog.get_logger("auth")


async def _refresh_ttl_seconds(db: AsyncSession, product_id: UUID) -> int:
    """Per-product refresh-token TTL. Reads
    `Product.settings.auth.refresh_ttl_days` if set, otherwise falls back
    to the platform-wide `JWT_REFRESH_TTL_SECONDS` (30 days by default).

    Bounded to [1 day, 365 days] to prevent typos from creating tokens
    that effectively never expire or expire immediately."""
    with bypass_product(), bypass_tenant():
        product = await db.get(Product, product_id)
    if product is not None:
        days = (product.settings or {}).get("auth", {}).get("refresh_ttl_days")
        if isinstance(days, int) and 1 <= days <= 365:
            return days * 86400
    return settings.jwt_refresh_ttl_seconds


async def _audit_in_new_tx(**kwargs: Any) -> None:
    """Write an audit entry in a fresh transaction so it survives the caller
    rolling back on exception (e.g. failed login)."""
    async with session_scope() as tx:
        await audit.record(tx, **kwargs)


async def _send_welcome_email(
    db: AsyncSession, *, product_id: UUID, email: str, full_name: str | None
) -> None:
    """Best-effort welcome mail after a successful registration.

    **This can never fail a registration.** The account already exists and the
    trial has already started by the time this runs; a mail provider outage
    turning that into a 502 would mean the caller believes signup failed while
    it actually succeeded — the worst possible outcome, because retrying then
    hits "user already exists". Same reasoning as the password-reset caller,
    which swallows `EmailDeliveryFailed` for its own (different) reason.

    `EmailSuppressed` subclasses `EmailDeliveryFailed`, so one except covers
    both: an address on the suppression list after an earlier bounce is still
    not a reason to refuse someone an account.

    The body already existed (`providers/email_templates._welcome`, registered
    in `TEMPLATES`) — nothing ever called it. Signup therefore never depended
    on email and was not broken; this is the missing nicety, not a bug fix.
    """
    # Local import, matching the password-reset caller below: the providers
    # package is imported at call time so tests can patch the module attribute
    # and so services/providers stay decoupled at import.
    from app.providers import notifications

    with bypass_product(), bypass_tenant():
        product = await db.get(Product, product_id)
    product_name = product.name if product else None
    app_url = ((product.settings if product else None) or {}).get("app_url")
    link = str(app_url).rstrip("/") if app_url else settings.public_base_url.rstrip("/")
    try:
        await notifications.send_email(
            to=email.lower(),
            template="welcome",
            context={
                "name": full_name or email,
                "product_name": product_name,
                "link": link,
            },
        )
    except notifications.EmailDeliveryFailed as exc:
        log.warning("register.welcome_email_not_delivered", error=type(exc).__name__)


async def register(
    db: AsyncSession,
    *,
    product_id: UUID,
    tenant_name: str,
    tenant_slug: str,
    email: str,
    password: str,
    full_name: str | None,
    tenant_type: TenantType = TenantType.COMPANY,
    pending_email_verification: bool = False,
) -> tuple[User, Tenant]:
    """Create a new root tenant + its owner user + a trial subscription
    in the given product.

    `pending_email_verification` creates the user INACTIVE and holds back the
    welcome mail: the account only comes alive once the signup code is
    accepted (see `services/signup_verification.py`)."""
    tenant = await tenant_svc.create_tenant(
        db, product_id=product_id, name=tenant_name, slug=tenant_slug, type=tenant_type,
    )
    set_current_product(product_id)
    set_current_tenant(tenant.id)

    user = User(
        product_id=product_id,
        tenant_id=tenant.id,
        email=email.lower(),
        password_hash=hash_password(password),
        full_name=full_name,
        is_active=not pending_email_verification,
        is_verified=False,
    )
    db.add(user)
    await db.flush()

    await rbac.ensure_system_roles_for_product(db, product_id=product_id)
    await rbac.assign_role_by_name(db, user=user, role_name="owner")
    await start_trial(db, tenant_id=tenant.id, product_id=product_id)
    await audit.record(
        db,
        action="user.register",
        actor_user_id=user.id,
        resource_type="user",
        resource_id=user.id,
        diff={"email": email, "tenant_type": tenant_type.value},
    )
    # Last, and never fatal: see `_send_welcome_email`. Covers both B2B
    # register and B2C `register_individual`, which routes through here.
    if not pending_email_verification:
        await _send_welcome_email(
            db, product_id=product_id, email=email, full_name=full_name
        )
    return user, tenant


def _derive_individual_slug() -> str:
    """`usr-` + 8 hex chars from uuid4. Collisions in production are
    handled by the unique constraint on (product_id, slug) — the caller
    retries with a fresh slug."""
    return f"usr-{uuid4().hex[:8]}"


def _derive_individual_name(email: str, full_name: str | None) -> str:
    if full_name and full_name.strip():
        return full_name.strip()
    # Fall back to the email local-part with a friendly capitalisation.
    local = email.split("@", 1)[0]
    return local.replace(".", " ").replace("_", " ").replace("-", " ").title() or "User"


async def product_features(db: AsyncSession, product_id: UUID) -> dict[str, Any]:
    """`Product.settings.features` for this product, or {} if unset."""
    with bypass_product(), bypass_tenant():
        product = await db.get(Product, product_id)
    if product is None:
        return {}
    features = (product.settings or {}).get("features") or {}
    return features if isinstance(features, dict) else {}


async def feature_enabled(db: AsyncSession, product_id: UUID, name: str) -> bool:
    """A boolean `Product.settings.features.<name>`; False when unset, so every
    product that has not opted in behaves exactly as before."""
    return bool((await product_features(db, product_id)).get(name, False))


async def self_signup_allowed(db: AsyncSession, product_id: UUID) -> bool:
    """False when the product runs invite-only (`features.invite_only`).

    Default is True: open signup stays the behaviour for every product that
    has not opted in, so turning this on is per-product and never global.
    """
    return not (await product_features(db, product_id)).get("invite_only", False)


async def require_self_signup(db: AsyncSession, product_id: UUID) -> None:
    """Gate the self-service signup routes. Raises `SignupClosed` (403).

    Deliberately NOT called from `register`/`register_individual` themselves:
    accepting an invite goes through those same functions, and an invite IS
    the approval. Only the public signup entry points call this.
    """
    if not await self_signup_allowed(db, product_id):
        raise SignupClosed(
            "signup is invite-only right now; request access and we'll send you a link"
        )


async def register_individual(
    db: AsyncSession,
    *,
    product_id: UUID,
    email: str,
    password: str,
    full_name: str | None,
    pending_email_verification: bool = False,
) -> tuple[User, Tenant]:
    """B2C signup. Creates a private tenant-of-1 with `type=individual`
    (the user is the sole owner; same primitives as a B2B register).

    Slug is derived as `usr-<8hex>`; one retry on the astronomical
    chance of collision."""
    for _ in range(3):
        slug = _derive_individual_slug()
        try:
            return await register(
                db,
                product_id=product_id,
                tenant_name=_derive_individual_name(email, full_name),
                tenant_slug=slug,
                email=email,
                password=password,
                full_name=full_name,
                tenant_type=TenantType.INDIVIDUAL,
                pending_email_verification=pending_email_verification,
            )
        except Conflict:
            # Slug collision — try again with a fresh one.
            continue
    raise Conflict("could not derive a unique slug after retries (extreme bad luck)")


async def verify_credentials(
    db: AsyncSession,
    *,
    product_id: UUID,
    email: str,
    password: str,
    tenant_slug: str | None,
    ip_address: str | None = None,
) -> User:
    """Verify email/password credentials. Returns user on success.

    Throttled per (product, email): `LOGIN_MAX_ATTEMPTS` attempts per 15
    minutes, then 429 + Retry-After. Keyed on the address whether or not an
    account exists, so the lockout reveals nothing about who is registered.
    Redis being down FAILS OPEN here on purpose: a password is protected by
    Argon2 and the per-IP limiter, and failing closed would turn a cache
    outage into a login outage for every user (MFA, which has a 6-digit
    secret, fails closed instead — see `services/mfa.py`).
    """
    throttle_ident = throttle.email_ident(product_id, email)
    await throttle.hit(
        "login", throttle_ident, limit=throttle.LOGIN_MAX_ATTEMPTS, fail_closed=False
    )
    with bypass_product(), bypass_tenant():
        stmt = (
            select(User)
            .join(Tenant, Tenant.id == User.tenant_id)
            .where(
                User.email == email.lower(),
                User.product_id == product_id,
                User.deleted_at.is_(None),
            )
        )
        if tenant_slug:
            stmt = stmt.where(Tenant.slug == tenant_slug)
        user = await db.scalar(stmt)

    # A signup that never entered its emailed code is inactive-and-unverified.
    # With the password right, hand it back so login can restart verification
    # (instead of a dead-end "invalid credentials"); wrong password still fails.
    pending_verification = (
        user is not None
        and not user.is_active
        and not user.is_verified
        and await feature_enabled(db, product_id, "signup_email_verification")
    )
    if user is None or (not user.is_active and not pending_verification):
        # Same Argon2 cost as the wrong-password path (see verify_password_dummy).
        verify_password_dummy(password)
        log.warning(
            "login.failed", email_hash=redact_email(email), reason="user_missing_or_inactive",
            ip=ip_address, product_id=str(product_id),
        )
        if user is not None:
            await _audit_in_new_tx(
                action="user.login_failed", actor_user_id=user.id,
                actor_ip=ip_address, resource_type="user", resource_id=user.id,
                tenant_id=user.tenant_id, product_id=user.product_id,
                diff={"reason": "inactive_user"},
            )
        raise Unauthorized("invalid credentials")
    if not verify_password(password, user.password_hash):
        log.warning(
            "login.failed", email_hash=redact_email(email), reason="bad_password",
            ip=ip_address, product_id=str(product_id),
        )
        await _audit_in_new_tx(
            action="user.login_failed", actor_user_id=user.id,
            actor_ip=ip_address, resource_type="user", resource_id=user.id,
            tenant_id=user.tenant_id, product_id=user.product_id,
            diff={"reason": "bad_password"},
        )
        raise Unauthorized("invalid credentials")

    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)

    await throttle.clear("login", throttle_ident)
    return user


async def complete_login(
    db: AsyncSession,
    *,
    user: User,
    user_agent: str | None = None,
    ip_address: str | None = None,
    audit_action: str = "user.login",
    audit_diff: dict[str, Any] | None = None,
) -> tuple[User, str, str, datetime]:
    """Issue access + refresh tokens, persist, update last_login_at, audit."""
    set_current_product(user.product_id)
    set_current_tenant(user.tenant_id)
    access_token, _, access_exp = issue_token(
        subject=user.id, tenant_id=user.tenant_id,
        product_id=user.product_id, typ="access",
    )
    refresh_token, jti, refresh_exp = issue_token(
        subject=user.id, tenant_id=user.tenant_id,
        product_id=user.product_id, typ="refresh",
        ttl_seconds=await _refresh_ttl_seconds(db, user.product_id),
    )
    db.add(
        RefreshToken(
            product_id=user.product_id,
            user_id=user.id,
            jti=jti,
            expires_at=refresh_exp,
            user_agent=user_agent,
            ip_address=ip_address,
        )
    )
    user.last_login_at = datetime.now(UTC)
    await db.flush()
    await audit.record(
        db, action=audit_action, actor_user_id=user.id, resource_type="user",
        resource_id=user.id, actor_ip=ip_address, diff=audit_diff,
    )
    return user, access_token, refresh_token, access_exp


async def login(
    db: AsyncSession,
    *,
    product_id: UUID,
    email: str,
    password: str,
    tenant_slug: str | None,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> tuple[User, str, str, datetime]:
    """Verify credentials, issue access + refresh tokens."""
    user = await verify_credentials(
        db, product_id=product_id, email=email, password=password,
        tenant_slug=tenant_slug, ip_address=ip_address,
    )
    return await complete_login(
        db, user=user, user_agent=user_agent, ip_address=ip_address,
    )


# A refresh token that was *just* rotated may legitimately arrive a second time:
# a mobile app firing two refreshes at once, or retrying after a dropped
# response. Replays inside this window keep the old behaviour (plain 401, no
# further action). A replay after it is treated as theft.
REFRESH_REUSE_GRACE = timedelta(seconds=10)


async def _revoke_family_on_reuse(record: RefreshToken, *, ip_address: str | None) -> None:
    """A long-revoked refresh token was presented again: either the legitimate
    client or a thief holds a stale copy, and we cannot tell which. Revoke
    every active refresh token for the user so the next refresh by *either*
    party fails and the real user must re-authenticate.

    Runs in its own transaction: the caller is about to raise `Unauthorized`,
    which rolls the request's transaction back and would otherwise undo the
    revocation and its audit row.
    """
    now = datetime.now(UTC)
    async with session_scope() as tx:
        result = await tx.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == record.user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        revoked = int(getattr(result, "rowcount", 0) or 0)
        with bypass_product(), bypass_tenant():
            user = await tx.get(User, record.user_id)
        log.warning(
            "auth.refresh_token_reuse_detected",
            user_id=str(record.user_id), product_id=str(record.product_id),
            ip=ip_address, revoked_active_tokens=revoked,
        )
        await audit.record(
            tx, action="user.refresh_reuse_detected", actor_user_id=record.user_id,
            actor_ip=ip_address, resource_type="user", resource_id=record.user_id,
            tenant_id=user.tenant_id if user else None, product_id=record.product_id,
            diff={"revoked_active_tokens": revoked},
        )


async def refresh(
    db: AsyncSession, *, refresh_token: str, ip_address: str | None = None
) -> tuple[User, str, str, datetime]:
    try:
        payload = decode_token(refresh_token, expected_type="refresh")
    except jwt.PyJWTError as exc:
        raise Unauthorized(f"invalid refresh token: {exc}") from exc

    jti = payload["jti"]
    user_id = UUID(payload["sub"])

    record = await db.scalar(select(RefreshToken).where(RefreshToken.jti == jti))
    now = datetime.now(UTC)
    if (
        record is not None
        and record.revoked_at is not None
        and record.expires_at > now
        and now - record.revoked_at > REFRESH_REUSE_GRACE
    ):
        # Same 401 either way; the family revocation is a side effect only.
        await _revoke_family_on_reuse(record, ip_address=ip_address)
    if record is None or record.revoked_at is not None or record.expires_at <= now:
        raise Unauthorized("refresh token revoked or expired")

    user = await db.get(User, user_id)
    if user is None or not user.is_active:
        raise Unauthorized("user inactive")

    # Rotate: revoke old, issue new.
    record.revoked_at = datetime.now(UTC)
    set_current_product(user.product_id)
    set_current_tenant(user.tenant_id)
    access_token, _, access_exp = issue_token(
        subject=user.id, tenant_id=user.tenant_id,
        product_id=user.product_id, typ="access",
    )
    new_refresh, new_jti, new_exp = issue_token(
        subject=user.id, tenant_id=user.tenant_id,
        product_id=user.product_id, typ="refresh",
        ttl_seconds=await _refresh_ttl_seconds(db, user.product_id),
    )
    db.add(RefreshToken(
        product_id=user.product_id, user_id=user.id, jti=new_jti, expires_at=new_exp,
    ))
    await db.flush()
    return user, access_token, new_refresh, access_exp


async def logout(
    db: AsyncSession,
    *,
    user: User,
    refresh_token: str | None,
    all_sessions: bool,
) -> None:
    now = datetime.now(UTC)
    if all_sessions:
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
    elif refresh_token:
        try:
            payload = decode_token(refresh_token, expected_type="refresh")
        except jwt.PyJWTError:
            return
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.jti == payload["jti"], RefreshToken.user_id == user.id)
            .values(revoked_at=now)
        )
    await audit.record(
        db, action="user.logout", actor_user_id=user.id, resource_type="user",
        resource_id=user.id, diff={"all_sessions": all_sessions},
    )


async def change_password(
    db: AsyncSession, *, user: User, current_password: str, new_password: str
) -> None:
    if not verify_password(current_password, user.password_hash):
        raise Unauthorized("current password incorrect")
    if current_password == new_password:
        raise Conflict("new password must differ from current")
    user.password_hash = hash_password(new_password)
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    await audit.record(
        db, action="user.password_change", actor_user_id=user.id, resource_type="user",
        resource_id=user.id,
    )


# --- forgot / reset password ------------------------------------------------

PASSWORD_RESET_TTL_HOURS = 1


def _hash_token(raw: str) -> str:
    """SHA-256 hex digest. We only persist this — never the raw token."""
    return sha256(raw.encode("utf-8")).hexdigest()


async def request_password_reset(
    db: AsyncSession,
    *,
    product_id: UUID,
    email: str,
    ip_address: str | None = None,
) -> tuple[str | None, datetime | None]:
    """Mint a single-use reset token for the given email in the product.

    Returns (raw_token, expires_at) when a token was issued, or (None, None)
    if the email doesn't match any user — the caller should ALWAYS return
    the same 200 envelope to avoid leaking which emails are registered.

    Until SMTP is wired, the caller may surface the raw token to the
    inviter in non-production environments (see route handler).
    """
    with bypass_product(), bypass_tenant():
        user = await db.scalar(
            select(User).where(
                User.product_id == product_id,
                User.email == email.lower(),
                User.deleted_at.is_(None),
                User.is_active.is_(True),
            )
        )
    if user is None:
        # Don't audit — leaking via audit log would mirror the timing-leak
        # of telling the caller. We log at debug level only.
        log.debug(
            "password_reset.unknown_email",
            email_hash=redact_email(email), product_id=str(product_id),
        )
        return None, None

    raw_token = token_urlsafe(32)
    expires_at = datetime.now(UTC) + timedelta(hours=PASSWORD_RESET_TTL_HOURS)
    db.add(PasswordResetToken(
        product_id=product_id,
        user_id=user.id,
        token_hash=_hash_token(raw_token),
        expires_at=expires_at,
        requested_ip=ip_address,
    ))
    await db.flush()
    await audit.record(
        db, action="user.password_reset_requested", actor_user_id=user.id,
        resource_type="user", resource_id=user.id,
        tenant_id=user.tenant_id, product_id=product_id,
        diff={"ip": ip_address},
    )
    return raw_token, expires_at


async def send_password_reset_email(
    db: AsyncSession, *, product_id: UUID, email: str, raw_token: str
) -> None:
    """Email the reset link `<product settings.app_url>/reset?token=…`. Without
    an `app_url` there is no page to link to, so we log and skip rather than
    send a dead link."""
    from app.models.product import Product
    from app.providers import notifications

    with bypass_product(), bypass_tenant():
        product = await db.get(Product, product_id)
    app_url = ((product.settings if product else None) or {}).get("app_url")
    if not app_url:
        log.warning("password_reset.no_app_url", product_id=str(product_id))
        return
    try:
        await notifications.send_email(
            to=email.lower(), template="password_reset",
            context={
                "link": f"{str(app_url).rstrip('/')}/reset?token={raw_token}",
                "expires_minutes": 60,
            },
        )
    except notifications.EmailDeliveryFailed as exc:
        # The route's whole contract is "always 200, never reveal whether the
        # address exists" — so a delivery failure must not become a 502. It
        # would break the contract twice over: a normal flow would start
        # erroring, and the error/success split would tell an attacker which
        # addresses are deliverable, which is the leak the neutral envelope
        # exists to prevent. The token is already minted and valid, so a
        # retry from the user simply works.
        log.warning(
            "password_reset.email_not_delivered", error=type(exc).__name__
        )


async def confirm_password_reset(
    db: AsyncSession, *, token: str, new_password: str
) -> User:
    """Validate the token, set the new password, mark token used, and
    revoke every refresh token for the user (force re-login)."""
    token_hash = _hash_token(token)
    now = datetime.now(UTC)
    with bypass_product(), bypass_tenant():
        record = await db.scalar(
            select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
        )
    if record is None:
        raise NotFound("reset token not found")
    if record.used_at is not None:
        raise Unauthorized("reset token already used")
    if record.expires_at <= now:
        raise Unauthorized("reset token expired")

    with bypass_product(), bypass_tenant():
        user = await db.scalar(select(User).where(User.id == record.user_id))
    if user is None or not user.is_active or user.deleted_at is not None:
        raise Unauthorized("user inactive or missing")

    user.password_hash = hash_password(new_password)
    record.used_at = now
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await db.flush()
    await audit.record(
        db, action="user.password_reset", actor_user_id=user.id,
        resource_type="user", resource_id=user.id,
        tenant_id=user.tenant_id, product_id=user.product_id,
    )
    # Proving control of the mailbox is a stronger signal than the failed
    # guesses that locked the account: lift the login throttle so the person
    # who just reset isn't told to wait out the rest of the 15 minutes.
    await throttle.clear("login", throttle.email_ident(user.product_id, user.email))
    return user


# --- Google OAuth login -----------------------------------------------------

GOOGLE_TOKEN_URL    = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"


async def verify_google_credentials(
    db: AsyncSession,
    *,
    product_id: UUID,
    code: str,
    redirect_uri: str,
    ip_address: str | None = None,
) -> tuple[User, dict[str, Any]]:
    """OAuth2 authorization-code verification. Returns (user, audit_context)."""
    import httpx

    from app.services import env_var as env_svc

    client_id = await env_svc.get_value_or_default(
        db, product_id=product_id, key="GOOGLE_CLIENT_ID",
        default=settings.google_client_id,
    )
    client_secret = await env_svc.get_value_or_default(
        db, product_id=product_id, key="GOOGLE_CLIENT_SECRET",
        default=settings.google_client_secret,
    )
    if not client_id or not client_secret:
        raise Unauthorized("Google login is not configured on this platform")

    async with httpx.AsyncClient(timeout=10.0) as http:
        token_resp = await http.post(GOOGLE_TOKEN_URL, data={
            "code":          code,
            "client_id":     client_id,
            "client_secret": client_secret,
            "redirect_uri":  redirect_uri,
            "grant_type":    "authorization_code",
        })
        if token_resp.status_code != 200:
            log.warning(
                "google.token_exchange_failed",
                status=token_resp.status_code,
                body=token_resp.text[:300],
                redirect_uri_forwarded=redirect_uri,
                client_id_tail=client_id[-16:] if client_id else None,
                code_prefix=code[:8] if code else None,
            )
            raise Unauthorized(
                "google code exchange failed",
                details={
                    "google_body":        token_resp.text[:300],
                    "redirect_uri_sent":  redirect_uri,
                    "client_id_tail":     client_id[-16:] if client_id else None,
                },
            )
        access = token_resp.json().get("access_token")
        if not access:
            raise Unauthorized("google response missing access_token")

        info_resp = await http.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access}"},
        )
        if info_resp.status_code != 200:
            raise Unauthorized("google userinfo failed")
        info = info_resp.json()

    email = (info.get("email") or "").lower()
    if not email or not info.get("email_verified", False):
        raise Unauthorized("google account has no verified email")
    full_name = info.get("name")

    with bypass_product(), bypass_tenant():
        user = await db.scalar(
            select(User).where(
                User.product_id == product_id,
                User.email == email,
                User.deleted_at.is_(None),
            )
        )

    if user is None:
        features = await product_features(db, product_id)
        # Auto-provisioning IS self-signup, so invite-only overrides the opt-in:
        # otherwise Google would stay an open side door into a closed product.
        if features.get("invite_only", False) or not features.get(
            "google_auto_provision", False
        ):
            raise Unauthorized("no account for this email; ask an admin to invite you")
        user, _tenant = await register_individual(
            db,
            product_id=product_id,
            email=email,
            password=token_urlsafe(32),
            full_name=full_name,
        )

    if not user.is_active:
        raise Unauthorized("user inactive")

    return user, {"google_sub": info.get("sub")}


async def login_with_google(
    db: AsyncSession,
    *,
    product_id: UUID,
    code: str,
    redirect_uri: str,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> tuple[User, str, str, datetime]:
    """Full Google OAuth login = verify + complete."""
    user, google_ctx = await verify_google_credentials(
        db, product_id=product_id, code=code,
        redirect_uri=redirect_uri, ip_address=ip_address,
    )
    return await complete_login(
        db, user=user, user_agent=user_agent, ip_address=ip_address,
        audit_action="user.login_google", audit_diff=google_ctx,
    )
