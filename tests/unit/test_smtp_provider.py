"""EMAIL_PROVIDER=smtp: a real multipart message goes out through smtplib."""

import smtplib
from typing import Any

import pytest

from app.core.config import settings
from app.providers import notifications


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host: str, port: int, timeout: float = 0, context: Any = None) -> None:
        self.host, self.port = host, port
        self.calls: list[tuple[str, Any]] = []
        FakeSMTP.instances.append(self)

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def starttls(self, context: Any = None) -> None:
        self.calls.append(("starttls", None))

    def login(self, user: str, password: str) -> None:
        self.calls.append(("login", user))

    def send_message(self, msg: Any) -> None:
        self.calls.append(("send", msg))


@pytest.mark.asyncio
async def test_smtp_send_builds_multipart_and_authenticates(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(settings, "email_provider", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_username", "hello@example.com")
    monkeypatch.setattr(settings, "smtp_password", "pw")
    monkeypatch.setattr(settings, "email_from_address", "hello@example.com")
    monkeypatch.setattr(settings, "email_from_name", "Acme")

    await notifications.send_email(
        to="a@b.com", template="mfa_otp", context={"code": "123456", "expires_minutes": 5}
    )

    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.example.com", 587)
    assert [c[0] for c in smtp.calls] == ["starttls", "login", "send"]
    msg = smtp.calls[-1][1]
    assert msg["To"] == "a@b.com" and "hello@example.com" in msg["From"]
    assert msg["From"].startswith("Acme")
    assert msg.is_multipart()
    assert "123456" in msg.get_body(("plain",)).get_content()


@pytest.mark.asyncio
async def test_smtp_without_host_is_a_typed_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "email_provider", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "email_from_address", "x@y.com")
    with pytest.raises(notifications.EmailDeliveryFailed):
        await notifications.send_email(to="a@b.com", template="mfa_otp", context={"code": "1"})


@pytest.mark.asyncio
async def test_smtp_implicit_tls_skips_starttls(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(settings, "email_provider", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 465)
    monkeypatch.setattr(settings, "smtp_ssl", True)
    monkeypatch.setattr(settings, "smtp_username", "u")
    monkeypatch.setattr(settings, "smtp_password", "p")
    monkeypatch.setattr(settings, "email_from_address", "hello@example.com")
    monkeypatch.setattr(settings, "platform_vault_product_slug", "")

    await notifications.send_email(to="a@b.com", template="mfa_otp", context={"code": "1"})

    smtp = FakeSMTP.instances[0]
    assert smtp.port == 465
    assert [c[0] for c in smtp.calls] == ["login", "send"]  # no STARTTLS on implicit TLS


@pytest.mark.asyncio
async def test_smtp_credentials_can_come_from_a_product_vault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relay password may live in a product's env vault instead of being
    copied into the platform's own environment."""
    from sqlalchemy import select

    from app.core.database import session_scope
    from app.core.tenant import bypass_product, bypass_tenant
    from app.models.product import Product
    from app.services import env_var as env_var_svc

    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            pid = await db.scalar(select(Product.id).where(Product.slug == "producta"))
        for key, value in {
            "SMTP_HOST": "vault.example.com", "SMTP_PORT": "465", "SMTP_SSL": "true",
            "SMTP_USERNAME": "vault-user", "SMTP_PASSWORD": "vault-pass",
        }.items():
            await env_var_svc.set_var(
                db, product_id=pid, key=key, value=value,
                is_secret=key == "SMTP_PASSWORD", actor_user_id=None,
            )
    monkeypatch.setattr(settings, "platform_vault_product_slug", "producta")
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "smtp_password", "")

    try:
        cfg = await notifications._smtp_config()
        assert (cfg.host, cfg.port, cfg.ssl) == ("vault.example.com", 465, True)
        assert (cfg.username, cfg.password) == ("vault-user", "vault-pass")
    finally:
        async with session_scope() as db:
            for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_SSL", "SMTP_USERNAME", "SMTP_PASSWORD"):
                await env_var_svc.delete_var(db, product_id=pid, key=key)
