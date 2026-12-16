"""Per-product signup/login hardening: Turnstile captcha, signup email code,
required login MFA. Every flag is opt-in, so the first test in each group pins
the unchanged default."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx
from httpx import AsyncClient

from app.core.config import settings
from app.providers import captcha, notifications
from tests.conftest import product_headers, register_tenant
from tests.integration.test_invite_only_signup import features

PW = "a-long-enough-password-1"
API = "/api/v1/auth"


@pytest.fixture
def mailbox(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def fake_send(*, to: str, template: str, context: dict[str, Any]) -> None:
        sent.append({"to": to, "template": template, **context})

    monkeypatch.setattr(notifications, "send_email", fake_send)
    return sent


def _code(mailbox: list[dict[str, Any]], template: str) -> str:
    return [m for m in mailbox if m["template"] == template][-1]["code"]


async def _signup(client: AsyncClient, email: str, **headers: str) -> httpx.Response:
    return await client.post(
        f"{API}/register-individual",
        json={"email": email, "password": PW, "full_name": "T"},
        headers={**product_headers(), **headers},
    )


# --- captcha ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_captcha_is_off_by_default(client: AsyncClient) -> None:
    assert (await _signup(client, "nocaptcha@example.com")).status_code == 201


@pytest.mark.asyncio
@respx.mock
async def test_captcha_guards_signup_login_and_forgot(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "turnstile_secret_key", "secret")
    await register_tenant(client, slug="capt", email="owner@capt.example.com")
    route = respx.post(captcha.SITEVERIFY_URL)
    async with features("producta", captcha=True):
        # No token at all -> refused before anything is created or checked.
        for path, body in (
            ("register-individual", {"email": "x@example.com", "password": PW}),
            ("login", {"email": "owner@capt.example.com", "password": "S3cretPassword!"}),
            ("password/forgot", {"email": "owner@capt.example.com"}),
        ):
            r = await client.post(f"{API}/{path}", json=body, headers=product_headers())
            assert r.status_code == 400 and r.json()["code"] == "captcha_failed", path

        # Cloudflare says no.
        route.respond(200, json={"success": False, "error-codes": ["invalid-input-response"]})
        r = await client.post(
            f"{API}/login",
            json={"email": "owner@capt.example.com", "password": "S3cretPassword!"},
            headers={**product_headers(), "X-Captcha-Token": "bad"},
        )
        assert r.status_code == 400

        # Cloudflare says yes.
        route.respond(200, json={"success": True})
        r = await client.post(
            f"{API}/login",
            json={"email": "owner@capt.example.com", "password": "S3cretPassword!"},
            headers={**product_headers(), "X-Captcha-Token": "good"},
        )
        assert r.status_code == 200, r.text
        sent = route.calls.last.request.content.decode()
        assert "secret=secret" in sent and "response=good" in sent


@pytest.mark.asyncio
@respx.mock
async def test_captcha_fails_closed_when_cloudflare_is_unreachable(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "turnstile_secret_key", "secret")
    respx.post(captcha.SITEVERIFY_URL).mock(side_effect=httpx.ConnectError("down"))
    async with features("producta", captcha=True):
        r = await _signup(client, "down@example.com", **{"X-Captcha-Token": "t"})
    assert r.status_code == 503 and r.json()["code"] == "captcha_unavailable"


@pytest.mark.asyncio
async def test_captcha_flag_without_secret_refuses_rather_than_opens(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "turnstile_secret_key", "")
    async with features("producta", captcha=True):
        r = await _signup(client, "nosecret@example.com", **{"X-Captcha-Token": "t"})
    assert r.status_code == 503


# --- signup email verification ----------------------------------------------

@pytest.mark.asyncio
async def test_signup_with_email_verification(
    client: AsyncClient, mailbox: list[dict[str, Any]]
) -> None:
    async with features("producta", signup_email_verification=True, mfa_required=True):
        r = await _signup(client, "new@example.com")
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["verification_required"] is True and "access_token" not in body
        assert [m["template"] for m in mailbox] == ["signup_verification"]  # no welcome yet

        # Inactive until verified: the verification token is not a session, and
        # a login with the right password just restarts verification.
        again = await client.post(
            f"{API}/login", json={"email": "new@example.com", "password": PW},
            headers=product_headers(),
        )
        assert again.json()["verification_required"] is True
        bad_pw = await client.post(
            f"{API}/login", json={"email": "new@example.com", "password": "wrong-password-1"},
            headers=product_headers(),
        )
        assert bad_pw.status_code == 401

        token = again.json()["verification_token"]
        wrong = await client.post(
            f"{API}/register/verify",
            json={"verification_token": token, "code": "000000"},
        )
        assert wrong.status_code == 401

        ok = await client.post(
            f"{API}/register/verify",
            json={"verification_token": token, "code": _code(mailbox, "signup_verification")},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["access_token"]
        assert "welcome" in [m["template"] for m in mailbox]

        # The code just entered enrolled email MFA, so the next login challenges.
        nxt = await client.post(
            f"{API}/login", json={"email": "new@example.com", "password": PW},
            headers=product_headers(),
        )
        assert nxt.json()["mfa_required"] is True and nxt.json()["mfa_method"] == "email"


@pytest.mark.asyncio
async def test_signup_code_is_burned_after_too_many_wrong_guesses(
    client: AsyncClient, mailbox: list[dict[str, Any]]
) -> None:
    async with features("producta", signup_email_verification=True):
        token = (await _signup(client, "brute@example.com")).json()["verification_token"]
        real = _code(mailbox, "signup_verification")
        wrong = "000000" if real != "000000" else "111111"
        for _ in range(5):
            r = await client.post(
                f"{API}/register/verify", json={"verification_token": token, "code": wrong}
            )
            assert r.status_code == 401
        # The right code no longer works: the attacker got 5 tries, not a million.
        r = await client.post(
            f"{API}/register/verify", json={"verification_token": token, "code": real}
        )
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_verification_token_cannot_touch_an_active_account(client: AsyncClient) -> None:
    """A `verify` token only ever acts on a never-verified, still-inactive
    signup — never on a live (or admin-deactivated-then-verified) account."""
    from sqlalchemy import select

    from app.core.database import session_scope
    from app.core.security import issue_token
    from app.core.tenant import bypass_product, bypass_tenant
    from app.models.user import User

    await register_tenant(client, slug="live", email="owner@live.example.com")
    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            u = await db.scalar(select(User).where(User.email == "owner@live.example.com"))
            vtoken, _, _ = issue_token(
                subject=u.id, tenant_id=u.tenant_id, product_id=u.product_id, typ="verify"
            )
    r = await client.post(f"{API}/register/resend", json={"verification_token": vtoken})
    assert r.status_code == 401


# --- required login MFA ------------------------------------------------------

@pytest.mark.asyncio
async def test_mfa_is_not_forced_by_default(client: AsyncClient) -> None:
    await register_tenant(client, slug="nomfa", email="owner@nomfa.example.com")
    r = await client.post(
        f"{API}/login",
        json={"email": "owner@nomfa.example.com", "password": "S3cretPassword!"},
        headers=product_headers(),
    )
    assert r.status_code == 200 and "access_token" in r.json()


@pytest.mark.asyncio
async def test_required_mfa_forces_enrolment_at_login(
    client: AsyncClient, mailbox: list[dict[str, Any]]
) -> None:
    await register_tenant(client, slug="forced", email="owner@forced.example.com")
    creds = {"email": "owner@forced.example.com", "password": "S3cretPassword!"}
    async with features("producta", mfa_required=True):
        r = await client.post(f"{API}/login", json=creds, headers=product_headers())
        assert r.status_code == 200
        body = r.json()
        assert body["mfa_enroll_required"] is True and "access_token" not in body

        # The enrolment token is not a session.
        me = await client.get(
            f"{API}/me", headers={**product_headers(), "Authorization": f"Bearer {body['enroll_token']}"}
        )
        assert me.status_code == 401

        et = body["enroll_token"]
        sent = await client.post(f"{API}/mfa/enroll/email", json={"enroll_token": et})
        assert sent.status_code == 204, sent.text
        done = await client.post(
            f"{API}/mfa/enroll/confirm",
            json={"enroll_token": et, "method": "email", "code": _code(mailbox, "mfa_otp")},
        )
        assert done.status_code == 200 and done.json()["access_token"]

        # Second login now challenges instead of enrolling.
        again = await client.post(f"{API}/login", json=creds, headers=product_headers())
        assert again.json()["mfa_required"] is True


@pytest.mark.asyncio
async def test_required_mfa_totp_enrolment(client: AsyncClient) -> None:
    import pyotp

    await register_tenant(client, slug="totpf", email="owner@totpf.example.com")
    creds = {"email": "owner@totpf.example.com", "password": "S3cretPassword!"}
    async with features("producta", mfa_required=True):
        et = (await client.post(f"{API}/login", json=creds, headers=product_headers())).json()["enroll_token"]
        setup = await client.post(f"{API}/mfa/enroll/totp", json={"enroll_token": et})
        assert setup.status_code == 200
        code = pyotp.TOTP(setup.json()["secret"]).now()
        done = await client.post(
            f"{API}/mfa/enroll/confirm",
            json={"enroll_token": et, "method": "totp", "code": code},
        )
        assert done.status_code == 200, done.text


# --- public config -----------------------------------------------------------

@pytest.mark.asyncio
async def test_security_config_reflects_flags(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "turnstile_site_key", "site-key")
    off = (await client.get(f"{API}/security-config", headers=product_headers())).json()
    assert off == {"captcha": None, "mfa_required": False, "signup_email_verification": False}
    async with features(
        "producta", captcha=True, mfa_required=True, signup_email_verification=True
    ):
        on = (await client.get(f"{API}/security-config", headers=product_headers())).json()
    assert on["captcha"] == {"provider": "turnstile", "site_key": "site-key"}
    assert on["mfa_required"] and on["signup_email_verification"]


@pytest.mark.asyncio
@respx.mock
async def test_turnstile_secret_can_come_from_the_platform_vault(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import select

    from app.core.database import session_scope
    from app.core.tenant import bypass_product, bypass_tenant
    from app.models.product import Product
    from app.services import env_var as env_var_svc

    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            pid = await db.scalar(select(Product.id).where(Product.slug == "producta"))
        await env_var_svc.set_var(
            db, product_id=pid, key="TURNSTILE_SECRET_KEY", value="vault-secret",
            is_secret=True, actor_user_id=None,
        )
    monkeypatch.setattr(settings, "turnstile_secret_key", "")
    monkeypatch.setattr(settings, "platform_vault_product_slug", "producta")
    route = respx.post(captcha.SITEVERIFY_URL).respond(200, json={"success": True})
    try:
        async with features("producta", captcha=True):
            r = await _signup(client, "vault@example.com", **{"X-Captcha-Token": "t"})
        assert r.status_code == 201, r.text
        assert "secret=vault-secret" in route.calls.last.request.content.decode()
    finally:
        async with session_scope() as db:
            await env_var_svc.delete_var(db, product_id=pid, key="TURNSTILE_SECRET_KEY")
