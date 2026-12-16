"""Notification provider.

`EMAIL_PROVIDER=log` (default) only logs — safe for dev/test. `ses` sends via
Amazon SES (boto3) and `smtp` through any SMTP relay (smtplib); both run in a
worker thread so the event loop never blocks.

Never log secret values (OTP codes, invite/reset tokens, links). Logs carry
the template name and the context KEYS only.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.providers import email_templates

log = get_logger(__name__)


class EmailDeliveryFailed(AppError):
    status_code = 502
    code = "email_delivery_failed"


class EmailSuppressed(EmailDeliveryFailed):
    """The recipient is on SES's suppression list — a PERMANENT refusal.

    SES account-level suppression is enabled for BOUNCE and COMPLAINT, so AWS
    maintains this list itself: a hard bounce or a spam complaint adds the
    address automatically and later sends to it are refused. That is the
    bounce/complaint *handling*; we do not keep a second list of our own,
    because a duplicate would drift from the authoritative one.

    It subclasses EmailDeliveryFailed so existing callers keep working, but is
    raised separately so retry logic can tell "this will never work" from
    "try again later". Retrying a suppressed address does not just waste a
    call — repeatedly sending to known-bad addresses is what damages a
    sender reputation in the first place.
    """

#: Template content lives in ``email_templates`` — subject, text and HTML for
#: one email stay together there, and HTML cannot be carried by the
#: ``str.format`` bodies this dict used to hold (a stylesheet is full of braces,
#: so ``format_map`` either raises or eats the CSS).
TEMPLATES = email_templates.TEMPLATES
RenderedEmail = email_templates.RenderedEmail


def render(template: str, context: dict[str, Any]) -> RenderedEmail:
    """Return (subject, text, html). Unknown templates raise KeyError
    (programmer error). Missing context keys fall back to sensible defaults
    rather than raising — a half-rendered email still beats a 500 on signup.

    The configured brand (`Settings.brand_*`) is merged in UNDERNEATH the
    caller's context, so a caller can override any brand key per-send. This is
    the one funnel every email passes through, which is why branding is
    resolved here rather than in six template functions — and why no template
    hard-codes a product name.
    """
    return TEMPLATES[template]({**email_templates.brand_context(), **context})


def _ses_send(*, to: str, subject: str, body: str, html: str | None = None) -> None:
    import boto3  # type: ignore[import-untyped]  # lazy: only needed when EMAIL_PROVIDER=ses

    kwargs: dict[str, Any] = {"region_name": settings.aws_region}
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        kwargs["aws_access_key_id"] = settings.aws_access_key_id
        kwargs["aws_secret_access_key"] = settings.aws_secret_access_key
    client = boto3.client("sesv2", **kwargs)
    params: dict[str, Any] = {
        "FromEmailAddress": settings.email_from_address,
        "Destination": {"ToAddresses": [to]},
        "Content": {
            "Simple": {
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                # Both parts, so the text alternative is a real
                # alternative: plenty of clients and every screen reader use
                # it, and an HTML-only transactional mail scores worse on spam
                # filters than one that carries both.
                "Body": _body(body, html),
            }
        },
    }
    # Only when configured: naming a non-existent configuration set makes SES
    # reject the send outright, so an unset value must mean "omit", not "".
    if settings.ses_configuration_set:
        params["ConfigurationSetName"] = settings.ses_configuration_set
    client.send_email(**params)


def _smtp_send(*, to: str, subject: str, body: str, html: str | None = None) -> None:
    import smtplib
    import ssl
    from email.message import EmailMessage
    from email.utils import formataddr

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = (
        formataddr((settings.email_from_name, settings.email_from_address))
        if settings.email_from_name else settings.email_from_address
    )
    msg["To"] = to
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_starttls:
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(msg)


def _body(text: str, html: str | None) -> dict[str, Any]:
    parts: dict[str, Any] = {"Text": {"Data": text, "Charset": "UTF-8"}}
    if html:
        parts["Html"] = {"Data": html, "Charset": "UTF-8"}
    return parts


def _is_suppressed_recipient(exc: BaseException) -> bool:
    """True when SES refused because the address is on the suppression list.

    Matched on the botocore error code rather than the message, and without
    importing botocore (it is only present when EMAIL_PROVIDER=ses). SES
    reports a suppressed destination as ``MessageRejected`` with the reason in
    the message, and ``AccountSuppressionListError`` where it has a code of
    its own.
    """
    code = ""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str(response.get("Error", {}).get("Code", ""))
    if code in {"AccountSuppressionListError", "SuppressedDestination"}:
        return True
    text = f"{code} {exc}".lower()
    return "suppress" in text


async def send_email(*, to: str, template: str, context: dict[str, Any]) -> None:
    if settings.email_provider not in ("ses", "smtp"):
        log.info("notification.email", to=to, template=template,
                 context_keys=sorted(context))
        return
    if not settings.email_from_address:
        raise EmailDeliveryFailed("EMAIL_FROM_ADDRESS is not configured")
    if settings.email_provider == "smtp" and not settings.smtp_host:
        raise EmailDeliveryFailed("SMTP_HOST is not configured")
    message = render(template, context)
    sender = _smtp_send if settings.email_provider == "smtp" else _ses_send
    try:
        await asyncio.to_thread(
            sender, to=to, subject=message.subject,
            body=message.text, html=message.html,
        )
    except Exception as exc:  # boto/botocore raise many types; map to one AppError
        if _is_suppressed_recipient(exc):
            # Distinct log event on purpose: this is the signal that bounce /
            # complaint handling is actually working, and it is what to show
            # when asking AWS to re-review production access.
            log.warning("notification.email_suppressed", template=template,
                        error=type(exc).__name__)
            raise EmailSuppressed("recipient is suppressed after a bounce or complaint") from exc
        log.error("notification.email_failed", to=to, template=template,
                  error=type(exc).__name__)
        raise EmailDeliveryFailed("could not send email") from exc
    log.info("notification.email_sent", to=to, template=template)


async def send_sms(*, to: str, body: str) -> None:
    log.info("notification.sms", to=to)
