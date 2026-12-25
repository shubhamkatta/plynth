"""F7: unknown-email logins cost the same as wrong-password ones; no raw emails in logs."""

import statistics
import time

import pytest
import structlog
from httpx import AsyncClient

from app.core import security
from app.services import auth as auth_svc
from tests.conftest import product_headers, register_tenant

PW = "S3cretPassword!"


async def _login(client: AsyncClient, email: str, password: str):  # type: ignore[no-untyped-def]
    return await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers=product_headers("producta"),
    )


@pytest.mark.asyncio
async def test_unknown_email_runs_one_argon2_verification(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"real": 0}
    real_hasher = security._hasher

    class CountingHasher:
        def verify(self, h: str, p: str) -> bool:
            calls["real"] += 1
            return real_hasher.verify(h, p)

        def hash(self, p: str) -> str:
            return real_hasher.hash(p)

    monkeypatch.setattr(security, "_hasher", CountingHasher())
    monkeypatch.setattr(security, "_dummy_hash", None)
    r = await _login(client, "ghost@nowhere.example.com", "wrong-password-1")
    assert r.status_code == 401
    assert calls["real"] == 1  # previously 0: returned before hashing


@pytest.mark.asyncio
async def test_unknown_and_wrong_password_responses_are_identical(client: AsyncClient) -> None:
    await register_tenant(client, slug="tim1")
    a = await _login(client, "ghost@nowhere.example.com", "wrong-password-1")
    b = await _login(client, "owner@tim1.example.com", "wrong-password-1")
    assert (a.status_code, a.json()) == (b.status_code, b.json())


@pytest.mark.asyncio
async def test_inactive_user_also_pays_the_hash_cost(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import update

    from app.core.database import session_scope
    from app.core.tenant import bypass_product, bypass_tenant
    from app.models.user import User

    await register_tenant(client, slug="tim2")
    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            await db.execute(
                update(User).where(User.email == "owner@tim2.example.com").values(is_active=False)
            )
    seen: list[str] = []
    monkeypatch.setattr(auth_svc, "verify_password_dummy", lambda p: seen.append(p))
    r = await _login(client, "owner@tim2.example.com", PW)
    assert r.status_code == 401
    assert seen == [PW]


@pytest.mark.asyncio
async def test_timing_gap_is_closed(client: AsyncClient) -> None:
    """Loose guard (CI timing is noisy): before the fix this ratio was ~10x
    (3 ms vs 34 ms). Distinct addresses keep the F3 counter out of the way."""
    await register_tenant(client, slug="tim3")

    async def median(make_email) -> float:  # type: ignore[no-untyped-def]
        out = []
        for i in range(7):
            s = time.perf_counter()
            await _login(client, make_email(i), "wrong-password-1")
            out.append(time.perf_counter() - s)
        return statistics.median(out)

    missing = await median(lambda i: f"ghost{i}@nowhere.example.com")
    wrong = await median(lambda i: "owner@tim3.example.com")
    assert missing > wrong * 0.5, (missing, wrong)


@pytest.mark.asyncio
async def test_failed_login_logs_hash_not_address(client: AsyncClient) -> None:
    await register_tenant(client, slug="tim4")
    with structlog.testing.capture_logs() as logs:
        await _login(client, "owner@tim4.example.com", "wrong-password-1")
        await _login(client, "Ghost@Nowhere.example.com", "wrong-password-1")
    failed = [e for e in logs if e["event"] == "login.failed"]
    assert len(failed) == 2
    for e in failed:
        assert "email" not in e
        assert e["email_hash"].startswith("sha256:")
    blob = repr(logs)
    assert "owner@tim4.example.com" not in blob
    assert "nowhere.example.com" not in blob.lower()
    # stable + case-insensitive, so repeated failures are still correlatable
    assert security.redact_email("A@B.com") == security.redact_email(" a@b.COM ")
    assert security.redact_email("a@b.com") != security.redact_email("c@b.com")
