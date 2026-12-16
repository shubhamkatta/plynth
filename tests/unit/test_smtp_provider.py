"""EMAIL_PROVIDER=smtp: a real multipart message goes out through smtplib."""

import smtplib
from typing import Any

import pytest

from app.core.config import settings
from app.providers import notifications


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host: str, port: int, timeout: float = 0) -> None:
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
    monkeypatch.setattr(settings, "email_provider", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_username", "hello@example.com")
    monkeypatch.setattr(settings, "smtp_password", "pw")
    monkeypatch.setattr(settings, "email_from_address", "hello@example.com")
    monkeypatch.setattr(settings, "email_from_name", "Mayva")

    await notifications.send_email(
        to="a@b.com", template="mfa_otp", context={"code": "123456", "expires_minutes": 5}
    )

    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.example.com", 587)
    assert [c[0] for c in smtp.calls] == ["starttls", "login", "send"]
    msg = smtp.calls[-1][1]
    assert msg["To"] == "a@b.com" and "hello@example.com" in msg["From"]
    assert msg["From"].startswith("Mayva")
    assert msg.is_multipart()
    assert "123456" in msg.get_body(("plain",)).get_content()


@pytest.mark.asyncio
async def test_smtp_without_host_is_a_typed_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "email_provider", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "email_from_address", "x@y.com")
    with pytest.raises(notifications.EmailDeliveryFailed):
        await notifications.send_email(to="a@b.com", template="mfa_otp", context={"code": "1"})
