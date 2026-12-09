"""T-046: email-OTP MFA must fail loudly and typed when mail cannot be sent."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import settings
from app.providers import notifications
from app.services import mfa


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def ttl(self, key):
        return -2

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)


@pytest.fixture
def redis(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(mfa, "get_redis", lambda: r)
    return r


def _user():
    return SimpleNamespace(id=uuid4(), email="x@example.com", mfa_method=None)


async def test_undeliverable_otp_is_typed_and_leaves_no_code(redis, monkeypatch):
    async def boom(**_):
        raise notifications.EmailSuppressed("suppressed")

    monkeypatch.setattr(notifications, "send_email", boom)
    with pytest.raises(mfa.MfaEmailUnavailable) as ei:
        await mfa._send_otp(_user())
    assert ei.value.code == "mfa_email_unavailable"
    assert ei.value.status_code == 503
    assert ei.value.details["fallback"] == "totp"
    assert redis.data == {}  # no orphan code, no cooldown trap


async def test_delivered_otp_is_stored(redis, monkeypatch):
    async def ok(**_):
        return None

    monkeypatch.setattr(notifications, "send_email", ok)
    await mfa._send_otp(_user())
    assert len(redis.data) == 1


async def test_enrolment_refused_while_ses_sandboxed(redis, monkeypatch):
    monkeypatch.setattr(settings, "email_provider", "ses")
    monkeypatch.setattr(settings, "ses_sandbox", True)
    with pytest.raises(mfa.MfaEmailUnavailable) as ei:
        await mfa.setup_email(None, user=_user())
    assert ei.value.details["reason"] == "ses_sandbox"
    assert redis.data == {}
