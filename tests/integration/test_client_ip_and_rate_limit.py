"""F4: client-IP derivation is explicit about which proxies it trusts."""

import pytest
from httpx import AsyncClient
from starlette.requests import Request

from app.core import client_ip as client_ip_mod  # noqa: F401  (module must exist)
from app.core.client_ip import client_ip
from app.core.config import settings


def make_request(peer: str | None, xff: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": headers,
        "client": (peer, 1234) if peer else None,
    }
    return Request(scope)


# --- helper: default is safe -----------------------------------------------------

def test_default_ignores_xff_entirely(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "trusted_proxy_count", 0)
    assert client_ip(make_request("172.18.0.5", "6.6.6.6")) == "172.18.0.5"
    assert client_ip(make_request("172.18.0.5")) == "172.18.0.5"
    assert client_ip(make_request(None, "6.6.6.6")) is None


# --- helper: right-most untrusted ---------------------------------------------------

def test_one_trusted_proxy_takes_the_entry_the_proxy_appended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "trusted_proxy_count", 1)
    assert client_ip(make_request("172.18.0.5", "203.0.113.9")) == "203.0.113.9"


def test_client_prepended_spoof_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Client sends `XFF: 6.6.6.6`; the proxy appends the real peer. The
    left-most entry is attacker-controlled; the right-most untrusted is not."""
    monkeypatch.setattr(settings, "trusted_proxy_count", 1)
    assert client_ip(make_request("172.18.0.5", "6.6.6.6, 203.0.113.9")) == "203.0.113.9"


def test_two_trusted_proxies_cloudflare_then_caddy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "trusted_proxy_count", 2)
    # chain: client -> cloudflare edge -> caddy (peer)
    assert (
        client_ip(make_request("172.18.0.5", "6.6.6.6, 203.0.113.9, 162.158.1.1"))
        == "203.0.113.9"
    )


def test_no_xff_or_too_short_chain_falls_back_to_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "trusted_proxy_count", 2)
    assert client_ip(make_request("172.18.0.5")) == "172.18.0.5"
    # Header names fewer proxies than we were told to trust: misconfiguration
    # or a direct hit. Never guess from the header; use the TCP peer.
    assert client_ip(make_request("172.18.0.5", "203.0.113.9")) == "172.18.0.5"


def test_garbage_xff_entry_falls_back_to_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "trusted_proxy_count", 1)
    assert client_ip(make_request("172.18.0.5", "not-an-ip")) == "172.18.0.5"
    assert client_ip(make_request("172.18.0.5", "<script>")) == "172.18.0.5"
    assert client_ip(make_request("172.18.0.5", "")) == "172.18.0.5"


def test_ipv6_is_normalised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "trusted_proxy_count", 1)
    assert client_ip(make_request("172.18.0.5", "2001:DB8::1")) == "2001:db8::1"


# --- middleware: the actual reproduction ----------------------------------------------

@pytest.mark.asyncio
async def test_rotating_xff_cannot_dodge_the_limiter_by_default(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "rate_limit_per_minute", 3)
    monkeypatch.setattr(settings, "trusted_proxy_count", 0)
    codes = [
        (await client.get("/api/v1/auth/me", headers={"X-Forwarded-For": f"10.9.9.{i}"})).status_code
        for i in range(8)
    ]
    assert codes[:3] == [401, 401, 401]
    assert set(codes[3:]) == {429}, codes


@pytest.mark.asyncio
async def test_rotating_leftmost_xff_cannot_dodge_when_proxy_trusted(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "rate_limit_per_minute", 3)
    monkeypatch.setattr(settings, "trusted_proxy_count", 1)
    # The attacker rotates the left-most entry; the proxy-appended right-most
    # one (the real client) is constant.
    codes = [
        (
            await client.get(
                "/api/v1/auth/me", headers={"X-Forwarded-For": f"10.9.9.{i}, 203.0.113.9"}
            )
        ).status_code
        for i in range(8)
    ]
    assert set(codes[3:]) == {429}, codes


@pytest.mark.asyncio
async def test_distinct_real_clients_get_distinct_buckets_when_proxy_trusted(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "rate_limit_per_minute", 3)
    monkeypatch.setattr(settings, "trusted_proxy_count", 1)
    for i in range(8):
        r = await client.get("/api/v1/auth/me", headers={"X-Forwarded-For": f"203.0.113.{i}"})
        assert r.status_code == 401  # each real client has its own bucket


@pytest.mark.asyncio
async def test_login_failure_log_and_audit_use_the_shared_helper(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import structlog

    from tests.conftest import product_headers, register_tenant

    await register_tenant(client, slug="ipl")
    monkeypatch.setattr(settings, "trusted_proxy_count", 1)
    with structlog.testing.capture_logs() as logs:
        r = await client.post(
            "/api/v1/auth/login",
            json={"email": "owner@ipl.example.com", "password": "wrong-password-1"},
            headers={**product_headers("producta"), "X-Forwarded-For": "6.6.6.6, 203.0.113.77"},
        )
    assert r.status_code == 401
    failed = [e for e in logs if e["event"] == "login.failed"]
    assert failed and failed[0]["ip"] == "203.0.113.77"
