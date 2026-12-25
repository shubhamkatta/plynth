"""F6: replaying a long-revoked refresh token revokes the whole token family."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import structlog
from httpx import AsyncClient
from sqlalchemy import select, update

from app.core.database import session_scope
from app.core.security import decode_token
from app.core.tenant import bypass_product, bypass_tenant
from app.models.audit import AuditLog
from app.models.user import RefreshToken
from tests.conftest import auth, product_headers, register_tenant


async def _refresh(client: AsyncClient, token: str):  # type: ignore[no-untyped-def]
    return await client.post("/api/v1/auth/refresh", json={"refresh_token": token})


async def _second_session(client: AsyncClient, slug: str) -> dict:  # type: ignore[type-arg]
    r = await client.post(
        "/api/v1/auth/login",
        json={"email": f"owner@{slug}.example.com", "password": "S3cretPassword!"},
        headers=product_headers("producta"),
    )
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


async def _age_revocation(refresh_token: str, seconds: int) -> None:
    """Make a rotation look `seconds` old, past the grace window."""
    jti = decode_token(refresh_token, expected_type="refresh")["jti"]
    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            await db.execute(
                update(RefreshToken)
                .where(RefreshToken.jti == jti)
                .values(revoked_at=datetime.now(UTC) - timedelta(seconds=seconds))
            )


async def _audit_actions() -> list[str]:
    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            return list((await db.scalars(select(AuditLog.action))).all())


@pytest.mark.asyncio
async def test_replay_after_grace_revokes_every_active_token(client: AsyncClient) -> None:
    t1 = await register_tenant(client, slug="reuse1")
    phone = await _second_session(client, "reuse1")  # an unrelated, healthy session
    rotated = await _refresh(client, t1["refresh_token"])
    assert rotated.status_code == 200
    new_rt = rotated.json()["refresh_token"]

    await _age_revocation(t1["refresh_token"], seconds=60)
    with structlog.testing.capture_logs() as logs:
        replay = await _refresh(client, t1["refresh_token"])
    # Same response shape as before...
    assert replay.status_code == 401
    assert replay.json()["code"] == "unauthorized"
    # ...but the family is dead: the thief's successor AND the other session.
    assert (await _refresh(client, new_rt)).status_code == 401
    assert (await _refresh(client, phone["refresh_token"])).status_code == 401
    assert any(e["event"] == "auth.refresh_token_reuse_detected" for e in logs)
    assert "user.refresh_reuse_detected" in await _audit_actions()


@pytest.mark.asyncio
async def test_replay_inside_grace_window_is_just_a_401(client: AsyncClient) -> None:
    """The legitimate double-refresh: nothing else may be revoked."""
    t1 = await register_tenant(client, slug="reuse2")
    phone = await _second_session(client, "reuse2")
    rotated = await _refresh(client, t1["refresh_token"])
    new_rt = rotated.json()["refresh_token"]

    replay = await _refresh(client, t1["refresh_token"])  # milliseconds later
    assert replay.status_code == 401
    # Successor and the other device keep working.
    assert (await _refresh(client, new_rt)).status_code == 200
    assert (await _refresh(client, phone["refresh_token"])).status_code == 200
    assert "user.refresh_reuse_detected" not in await _audit_actions()


@pytest.mark.asyncio
async def test_truly_concurrent_refreshes_do_not_trigger_revocation(
    client: AsyncClient,
) -> None:
    t1 = await register_tenant(client, slug="reuse3")
    results = await asyncio.gather(*[_refresh(client, t1["refresh_token"]) for _ in range(3)])
    assert {r.status_code for r in results} <= {200, 401}
    winners = [r for r in results if r.status_code == 200]
    assert winners, "at least one concurrent refresh must succeed"
    assert "user.refresh_reuse_detected" not in await _audit_actions()
    # A token the client did receive is still usable.
    assert (await _refresh(client, winners[0].json()["refresh_token"])).status_code == 200


@pytest.mark.asyncio
async def test_expired_revoked_token_does_not_trigger_revocation(client: AsyncClient) -> None:
    t1 = await register_tenant(client, slug="reuse4")
    phone = await _second_session(client, "reuse4")
    await _refresh(client, t1["refresh_token"])
    jti = decode_token(t1["refresh_token"], expected_type="refresh")["jti"]
    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            await db.execute(
                update(RefreshToken)
                .where(RefreshToken.jti == jti)
                .values(
                    revoked_at=datetime.now(UTC) - timedelta(days=2),
                    expires_at=datetime.now(UTC) - timedelta(days=1),
                )
            )
    assert (await _refresh(client, t1["refresh_token"])).status_code == 401
    assert (await _refresh(client, phone["refresh_token"])).status_code == 200


@pytest.mark.asyncio
async def test_forged_or_unknown_jti_revokes_nothing(client: AsyncClient) -> None:
    t1 = await register_tenant(client, slug="reuse5")
    assert (await _refresh(client, "not.a.jwt")).status_code == 401
    # A validly signed refresh token whose jti was never stored.
    from app.core.security import issue_token

    me = await client.get("/api/v1/auth/me", headers=auth(t1["access_token"]))
    forged, _, _ = issue_token(
        subject=me.json()["id"], tenant_id=me.json()["tenant_id"],
        product_id=None, typ="refresh",
    )
    assert (await _refresh(client, forged)).status_code == 401
    assert (await _refresh(client, t1["refresh_token"])).status_code == 200


@pytest.mark.asyncio
async def test_reuse_of_one_users_token_does_not_touch_another_user(
    client: AsyncClient,
) -> None:
    a = await register_tenant(client, slug="reuse6a")
    b = await register_tenant(client, slug="reuse6b")
    await _refresh(client, a["refresh_token"])
    await _age_revocation(a["refresh_token"], seconds=60)
    assert (await _refresh(client, a["refresh_token"])).status_code == 401
    assert (await _refresh(client, b["refresh_token"])).status_code == 200
