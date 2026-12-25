"""F2: platform-admin token comparison is constant-time and every use is logged."""

import hmac

import pytest
import structlog
from httpx import AsyncClient

from app.core import dependencies, security
from tests.conftest import platform_admin_headers, product_headers

ADMIN = {**platform_admin_headers(), **product_headers("producta")}


def test_constant_time_equals_semantics() -> None:
    assert security.constant_time_equals("abc", "abc")
    assert not security.constant_time_equals("abc", "abd")
    assert not security.constant_time_equals("abc", "abcd")
    # unset secret must never be satisfiable, even by an empty header
    assert not security.constant_time_equals("", "")
    assert not security.constant_time_equals(None, "abc")
    assert not security.constant_time_equals("abc", None)
    # non-ASCII must not raise (str compare_digest would TypeError)
    assert not security.constant_time_equals("pässword", "password")
    assert security.constant_time_equals("pässword", "pässword")


def test_uses_hmac_compare_digest_on_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, object]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(security.hmac, "compare_digest", spy)
    assert security.is_platform_admin_token(platform_admin_headers()["X-Platform-Admin-Token"])
    assert calls and all(isinstance(x, bytes) for pair in calls for x in pair)


@pytest.mark.asyncio
async def test_valid_token_still_works_and_is_logged(client: AsyncClient) -> None:
    with structlog.testing.capture_logs() as logs:
        r = await client.get("/api/v1/tenants", headers=ADMIN)
    assert r.status_code == 200, r.text
    events = [e for e in logs if e["event"] == "platform_admin.authenticated"]
    assert events, logs
    e = events[0]
    assert e["log_level"] == "warning"
    assert e["path"] == "/api/v1/tenants"
    assert "ip" in e
    # the secret itself must never reach the log
    assert platform_admin_headers()["X-Platform-Admin-Token"] not in repr(logs)


@pytest.mark.asyncio
async def test_wrong_token_rejected_on_admin_route_and_logged(client: AsyncClient) -> None:
    with structlog.testing.capture_logs() as logs:
        r = await client.get(
            "/api/v1/admin/products", headers={"X-Platform-Admin-Token": "nope"}
        )
    assert r.status_code == 401
    assert any(e["event"] == "platform_admin.rejected" for e in logs)
    assert not any(e["event"] == "platform_admin.authenticated" for e in logs)


@pytest.mark.asyncio
async def test_wrong_token_on_tenant_route_is_not_god_mode(client: AsyncClient) -> None:
    r = await client.get(
        "/api/v1/tenants",
        headers={"X-Platform-Admin-Token": "wrong", **product_headers("producta")},
    )
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_non_ascii_token_header_is_401_not_500(client: AsyncClient) -> None:
    r = await client.get(
        "/api/v1/admin/products",
        headers={"X-Platform-Admin-Token": "päss".encode("latin-1")},
    )
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_unset_admin_token_is_not_matchable(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dependencies.settings, "platform_admin_token", "")
    monkeypatch.setattr(security.settings, "platform_admin_token", "")
    r = await client.get(
        "/api/v1/tenants",
        headers={"X-Platform-Admin-Token": "", **product_headers("producta")},
    )
    assert r.status_code == 401
