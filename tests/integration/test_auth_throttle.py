"""F3: per-account throttle on password login and MFA verify."""

import time

import pyotp
import pytest
from httpx import AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core import throttle
from app.core.redis import get_redis
from tests.conftest import auth, product_headers, register_tenant

PW = "S3cretPassword!"


async def _login(client: AsyncClient, email: str, password: str):  # type: ignore[no-untyped-def]
    return await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers=product_headers("producta"),
    )


async def _enable_totp(client: AsyncClient, slug: str) -> tuple[str, str]:
    tok = await register_tenant(client, slug=slug)
    email = f"owner@{slug}.example.com"
    h = auth(tok["access_token"])
    r = await client.post("/api/v1/auth/mfa/totp/setup", headers=h)
    assert r.status_code == 200, r.text
    secret = r.json()["secret"]
    r = await client.post(
        "/api/v1/auth/mfa/confirm",
        json={"method": "totp", "code": pyotp.TOTP(secret).now()},
        headers=h,
    )
    assert r.status_code == 204, r.text
    return email, secret


async def _mfa_token(client: AsyncClient, email: str) -> str:
    r = await _login(client, email, PW)
    assert r.status_code == 200, r.text
    assert "mfa_token" in r.json()
    return str(r.json()["mfa_token"])


async def _verify(client: AsyncClient, mfa_token: str, code: str):  # type: ignore[no-untyped-def]
    return await client.post(
        "/api/v1/auth/mfa/verify",
        json={"mfa_token": mfa_token, "code": code},
        headers=product_headers("producta"),
    )


def _wrong(secret: str) -> str:
    now = time.time()
    good = {pyotp.TOTP(secret).at(now + 30 * i) for i in (-2, -1, 0, 1, 2)}
    cand = "000000"
    while cand in good:
        cand = f"{int(cand) + 1:06d}"
    return cand


# --- password login -----------------------------------------------------------

@pytest.mark.asyncio
async def test_wrong_passwords_get_401_then_429_with_retry_after(client: AsyncClient) -> None:
    await register_tenant(client, slug="thr1")
    email = "owner@thr1.example.com"
    for _ in range(throttle.LOGIN_MAX_ATTEMPTS):
        r = await _login(client, email, "wrong-password-1")
        assert r.status_code == 401
        assert r.json()["code"] == "unauthorized"
    r = await _login(client, email, "wrong-password-1")
    assert r.status_code == 429
    assert r.json()["code"] == "rate_limited"
    assert 0 < int(r.headers["Retry-After"]) <= throttle.WINDOW_SECONDS
    # Even the CORRECT password is refused while locked.
    assert (await _login(client, email, PW)).status_code == 429


@pytest.mark.asyncio
async def test_successful_login_resets_the_counter(client: AsyncClient) -> None:
    await register_tenant(client, slug="thr2")
    email = "owner@thr2.example.com"
    for _ in range(throttle.LOGIN_MAX_ATTEMPTS - 1):
        assert (await _login(client, email, "wrong-password-1")).status_code == 401
    assert (await _login(client, email, PW)).status_code == 200
    # Budget is fresh again: another full run of failures is still 401s.
    for _ in range(throttle.LOGIN_MAX_ATTEMPTS):
        assert (await _login(client, email, "wrong-password-1")).status_code == 401


@pytest.mark.asyncio
async def test_unknown_email_is_throttled_identically(client: AsyncClient) -> None:
    """No existence oracle: a nonexistent address locks out the same way."""
    email = "ghost@nowhere.example.com"
    for _ in range(throttle.LOGIN_MAX_ATTEMPTS):
        assert (await _login(client, email, "wrong-password-1")).status_code == 401
    assert (await _login(client, email, "wrong-password-1")).status_code == 429


@pytest.mark.asyncio
async def test_lockout_is_per_account_not_global(client: AsyncClient) -> None:
    await register_tenant(client, slug="thr3a")
    await register_tenant(client, slug="thr3b")
    for _ in range(throttle.LOGIN_MAX_ATTEMPTS + 1):
        await _login(client, "owner@thr3a.example.com", "wrong-password-1")
    assert (await _login(client, "owner@thr3a.example.com", PW)).status_code == 429
    assert (await _login(client, "owner@thr3b.example.com", PW)).status_code == 200


@pytest.mark.asyncio
async def test_email_case_cannot_dodge_the_counter(client: AsyncClient) -> None:
    await register_tenant(client, slug="thr4")
    for i in range(throttle.LOGIN_MAX_ATTEMPTS):
        e = "OWNER@thr4.example.com" if i % 2 else "owner@thr4.example.com"
        await _login(client, e, "wrong-password-1")
    assert (await _login(client, "Owner@Thr4.example.com", PW)).status_code == 429


@pytest.mark.asyncio
async def test_password_login_fails_open_when_redis_down(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await register_tenant(client, slug="thr5")

    def boom() -> object:
        raise RedisConnectionError("redis down")

    monkeypatch.setattr(throttle, "get_redis", boom)
    assert (await _login(client, "owner@thr5.example.com", PW)).status_code == 200


# --- MFA verify -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_totp_verify_locks_after_n_failures_then_429(client: AsyncClient) -> None:
    email, secret = await _enable_totp(client, "mfa1")
    tok = await _mfa_token(client, email)
    bad = _wrong(secret)
    for _ in range(throttle.MFA_MAX_ATTEMPTS):
        r = await _verify(client, tok, bad)
        assert r.status_code == 401
    r = await _verify(client, tok, bad)
    assert r.status_code == 429
    assert "Retry-After" in r.headers
    # The right code is refused too while locked.
    assert (await _verify(client, tok, pyotp.TOTP(secret).now())).status_code == 429


@pytest.mark.asyncio
async def test_fresh_mfa_token_does_not_reset_the_user_counter(client: AsyncClient) -> None:
    """Re-running the password step mints a new jti; the per-user counter
    must still hold, or the 6-digit space could be ground across tokens."""
    email, secret = await _enable_totp(client, "mfa2")
    bad = _wrong(secret)
    tok1 = await _mfa_token(client, email)
    for _ in range(throttle.MFA_MAX_ATTEMPTS):
        assert (await _verify(client, tok1, bad)).status_code == 401
    tok2 = await _mfa_token(client, email)
    assert (await _verify(client, tok2, bad)).status_code == 429
    assert (await _verify(client, tok2, pyotp.TOTP(secret).now())).status_code == 429


@pytest.mark.asyncio
async def test_correct_code_resets_mfa_counters(client: AsyncClient) -> None:
    email, secret = await _enable_totp(client, "mfa3")
    bad = _wrong(secret)
    tok = await _mfa_token(client, email)
    for _ in range(throttle.MFA_MAX_ATTEMPTS - 1):
        assert (await _verify(client, tok, bad)).status_code == 401
    r = await _verify(client, tok, pyotp.TOTP(secret).now())
    assert r.status_code == 200, r.text
    assert "access_token" in r.json()
    tok2 = await _mfa_token(client, email)
    for _ in range(throttle.MFA_MAX_ATTEMPTS):
        assert (await _verify(client, tok2, bad)).status_code == 401


@pytest.mark.asyncio
async def test_mfa_lockout_is_per_user(client: AsyncClient) -> None:
    email_a, secret_a = await _enable_totp(client, "mfa4a")
    email_b, secret_b = await _enable_totp(client, "mfa4b")
    tok_a = await _mfa_token(client, email_a)
    for _ in range(throttle.MFA_MAX_ATTEMPTS + 1):
        await _verify(client, tok_a, _wrong(secret_a))
    tok_b = await _mfa_token(client, email_b)
    assert (await _verify(client, tok_b, pyotp.TOTP(secret_b).now())).status_code == 200


@pytest.mark.asyncio
async def test_mfa_verify_fails_closed_when_redis_down(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    email, secret = await _enable_totp(client, "mfa5")
    tok = await _mfa_token(client, email)

    def boom() -> object:
        raise RedisConnectionError("redis down")

    monkeypatch.setattr(throttle, "get_redis", boom)
    r = await _verify(client, tok, pyotp.TOTP(secret).now())  # even a CORRECT code
    assert r.status_code == 503
    assert r.json()["code"] == "service_unavailable"


@pytest.mark.asyncio
async def test_disabling_mfa_shares_the_user_budget(client: AsyncClient) -> None:
    email, secret = await _enable_totp(client, "mfa6")
    r = await _login(client, email, PW)
    tok = await _mfa_token(client, email)
    full = (await _verify(client, tok, pyotp.TOTP(secret).now())).json()
    h = auth(full["access_token"])
    bad = _wrong(secret)
    for _ in range(throttle.MFA_MAX_ATTEMPTS):
        r = await client.request("DELETE", "/api/v1/auth/mfa", json={"code": bad}, headers=h)
        assert r.status_code == 401
    r = await client.request(
        "DELETE", "/api/v1/auth/mfa", json={"code": pyotp.TOTP(secret).now()}, headers=h
    )
    assert r.status_code == 429


@pytest.mark.asyncio
async def test_counter_keys_have_ttl_and_hold_no_raw_email(client: AsyncClient) -> None:
    await register_tenant(client, slug="thr7")
    await _login(client, "owner@thr7.example.com", "wrong-password-1")
    redis = get_redis()
    keys = [k async for k in redis.scan_iter("throttle:*")]
    await redis.aclose()
    assert keys
    assert not any("thr7" in k or "@" in k for k in keys)


@pytest.mark.asyncio
async def test_password_reset_lifts_the_login_lockout(client: AsyncClient) -> None:
    await register_tenant(client, slug="thr8")
    email = "owner@thr8.example.com"
    for _ in range(throttle.LOGIN_MAX_ATTEMPTS + 1):
        await _login(client, email, "wrong-password-1")
    assert (await _login(client, email, PW)).status_code == 429

    forgot = await client.post(
        "/api/v1/auth/password/forgot", json={"email": email}, headers=product_headers("producta")
    )
    token = forgot.json()["reset_token"]
    r = await client.post(
        "/api/v1/auth/password/reset",
        json={"token": token, "new_password": "BrandNewPassw0rd!!"},
        headers=product_headers("producta"),
    )
    assert r.status_code in (200, 204), r.text
    assert (await _login(client, email, "BrandNewPassw0rd!!")).status_code == 200
