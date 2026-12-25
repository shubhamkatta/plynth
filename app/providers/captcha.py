"""Cloudflare Turnstile verification.

The client renders the Turnstile widget and sends the resulting token in the
`X-Captcha-Token` header. We verify it server-side with the secret key; the
token is single-use and short-lived on Cloudflare's side.

Fails CLOSED: if Cloudflare cannot be reached the request is refused, because
"captcha down" must not become "captcha off" for a bot.
"""

from __future__ import annotations

import httpx

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger

log = get_logger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


class CaptchaFailed(AppError):
    status_code = 400
    code = "captcha_failed"


class CaptchaUnavailable(AppError):
    status_code = 503
    code = "captcha_unavailable"


async def verify(token: str | None, *, remote_ip: str | None = None) -> None:
    """Return None when the token is valid; raise otherwise."""
    from app.services import env_var as env_var_svc

    secret = (
        await env_var_svc.overlay_platform_vault(
            {"TURNSTILE_SECRET_KEY": settings.turnstile_secret_key}
        )
    )["TURNSTILE_SECRET_KEY"]
    if not secret:
        # A product switched captcha on without the platform being configured.
        log.error("captcha.secret_missing")
        raise CaptchaUnavailable("captcha is not configured")
    if not token:
        raise CaptchaFailed("complete the captcha and try again")
    data = {"secret": secret, "response": token}
    if remote_ip:
        data["remoteip"] = remote_ip
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(SITEVERIFY_URL, data=data)
            resp.raise_for_status()
            body = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("captcha.unreachable", error=type(exc).__name__)
        raise CaptchaUnavailable("captcha check is temporarily unavailable") from exc
    if not body.get("success"):
        log.info("captcha.rejected", codes=body.get("error-codes"))
        raise CaptchaFailed("captcha check failed; please try again")
