"""Per-account attempt throttling for credential-guessing surfaces.

The global middleware limiter (`app/middleware/rate_limit.py`) is per IP and
per path, so a 6-digit TOTP or a password can be ground down from many IPs.
This module adds a counter keyed by *what is being guessed* (an email, a user
id, an MFA challenge jti) instead of by who is guessing.

Design:

* **Reserve-then-verify.** `hit()` increments the counter *before* the secret
  is checked and refuses once the limit is exceeded; the caller `clear()`s it
  on success. Counting up front (rather than recording failures after the
  fact) closes the race where a burst of parallel guesses all pass a
  "not locked yet?" check before any failure is recorded.
* **Fixed window.** The first attempt starts a `window_seconds` TTL; once the
  count passes `limit` the key stays locked until that TTL expires, and
  `Retry-After` is the remaining TTL. `SET NX EX` runs before `INCR` so a key
  can never exist without an expiry (no permanent lockout if we crash
  between the two calls).
* **Redis outage is a per-call-site decision** (`fail_closed`): MFA fails
  closed (503), password login fails open (logged). The rationale is
  written next to each call site.
"""

import hashlib
from uuid import UUID

import structlog
from redis.exceptions import RedisError

from app.core.exceptions import RateLimited, ServiceUnavailable
from app.core.redis import get_redis

log = structlog.get_logger("throttle")

LOGIN_MAX_ATTEMPTS = 10
MFA_MAX_ATTEMPTS = 5
WINDOW_SECONDS = 15 * 60


def email_ident(product_id: UUID | str, email: str) -> str:
    """Stable, non-reversible identifier for an email within a product.

    Hashed so raw addresses never become Redis keys or log fields. Keyed on
    the *normalised address* whether or not an account exists, so the
    throttle (and its 429) cannot be used to probe which emails are
    registered.
    """
    digest = hashlib.sha256(f"{product_id}:{email.strip().lower()}".encode()).hexdigest()
    return digest[:32]


def _key(scope: str, ident: str) -> str:
    return f"throttle:{scope}:{ident}"


async def hit(
    scope: str,
    ident: str,
    *,
    limit: int,
    window_seconds: int = WINDOW_SECONDS,
    fail_closed: bool,
) -> None:
    """Count one attempt; raise `RateLimited` (429 + Retry-After) past `limit`.

    On a Redis error: `fail_closed=True` raises `ServiceUnavailable` (503),
    `fail_closed=False` logs and lets the attempt through.
    """
    key = _key(scope, ident)
    try:
        redis = get_redis()
        async with redis.pipeline(transaction=True) as pipe:
            pipe.set(key, 0, ex=window_seconds, nx=True)
            pipe.incr(key)
            pipe.ttl(key)
            _, count, ttl = await pipe.execute()
    except (RedisError, OSError) as exc:
        log.error("throttle.unavailable", scope=scope, fail_closed=fail_closed, error=type(exc).__name__)
        if fail_closed:
            raise ServiceUnavailable("verification temporarily unavailable, try again shortly") from exc
        return
    if int(count) > limit:
        retry_after = int(ttl) if int(ttl) > 0 else window_seconds
        log.warning("throttle.locked", scope=scope, ident=ident, retry_after=retry_after)
        raise RateLimited(
            "too many attempts, try again later",
            headers={"Retry-After": str(retry_after)},
        )


async def clear(scope: str, ident: str) -> None:
    """Forget the counter after a successful verification. Best effort: a
    Redis error here must not turn a successful login into a failure."""
    try:
        await get_redis().delete(_key(scope, ident))
    except (RedisError, OSError) as exc:
        log.warning("throttle.clear_failed", scope=scope, error=type(exc).__name__)
