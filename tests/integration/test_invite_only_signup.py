"""Invite-only early access: `Product.settings.features.invite_only`.

The point of the flag is to run a hand-picked trial cohort — an operator
approves each prospect by issuing an invite, and nobody else can start a
trial. So the behaviour that matters is a pair:

- the two public signup routes are closed, AND
- accepting an invite still works.

That second half is the fragile one. `invite_svc.accept` creates the account
by calling the very same `auth_svc.register_individual` the public route uses,
so a gate placed one layer too deep would silently close the only remaining
door and leave the product with no way in at all.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.core.database import session_scope
from app.core.tenant import bypass_product, bypass_tenant
from app.models.invite import InviteToken
from app.models.product import Product
from tests.conftest import auth, product_headers, register_tenant
from tests.integration.test_auth_google import mock_google_ok

PW = "a-long-enough-password-1"
ADMIN = {"X-Platform-Admin-Token": "test-platform-admin-token"}


def _token(link: str) -> str:
    return link.split("token=", 1)[1]


@asynccontextmanager
async def features(slug: str, **flags: Any) -> AsyncIterator[None]:
    """Set `settings.features.*` on a product, then put it back.

    Restoring is not optional: the `products` table is preserved between
    tests (conftest `PRESERVED_TABLES`), so a leaked `invite_only` would 403
    every `register_tenant` in the rest of the suite.
    """
    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            product = await db.scalar(select(Product).where(Product.slug == slug))
            assert product is not None
            original = deepcopy(product.settings or {})
            product.settings = {
                **original,
                "features": {**original.get("features", {}), **flags},
            }
    try:
        yield
    finally:
        async with session_scope() as db:
            with bypass_product(), bypass_tenant():
                product = await db.scalar(select(Product).where(Product.slug == slug))
                product.settings = original


async def _admin_invite(client: AsyncClient, slug: str, email: str, **extra: Any) -> dict:
    r = await client.post(
        f"/api/v1/admin/products/{slug}/invites",
        json={"email": email, **extra}, headers=ADMIN,
    )
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.asyncio
async def test_open_signup_is_the_default(client: AsyncClient) -> None:
    """No flag set → self-service signup works exactly as before.

    Guards the rollout: the flag is opt-in per product, so turning it on for
    one product must not change any other product or deployment.
    """
    r = await client.post(
        "/api/v1/auth/register-individual",
        json={"email": "open@example.com", "password": PW, "full_name": "Open"},
        headers=product_headers(),
    )
    assert r.status_code == 201, r.text
    assert r.json()["access_token"]


@pytest.mark.asyncio
async def test_invite_only_closes_both_public_signup_routes(client: AsyncClient) -> None:
    async with features("producta", invite_only=True):
        b2c = await client.post(
            "/api/v1/auth/register-individual",
            json={"email": "walkin@example.com", "password": PW, "full_name": "Walk In"},
            headers=product_headers(),
        )
        b2b = await client.post(
            "/api/v1/auth/register",
            json={
                "tenant_name": "Walk In Co", "tenant_slug": "walkin",
                "email": "walkin-b2b@example.com", "password": PW, "full_name": "Walk In",
            },
            headers=product_headers(),
        )

    for r in (b2c, b2b):
        assert r.status_code == 403, r.text
        # A distinct code, so a client can show "request access" rather than
        # a generic permission error.
        assert r.json()["code"] == "signup_closed"

    # And no account was created on the way out.
    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            from app.models.user import User

            leaked = await db.scalar(
                select(User.id).where(User.email.in_(
                    ["walkin@example.com", "walkin-b2b@example.com"]
                ))
            )
    assert leaked is None


@pytest.mark.asyncio
async def test_invite_only_still_lets_an_invited_prospect_in(client: AsyncClient) -> None:
    """The regression that would make the flag unusable.

    `accept` reaches the account-creation code through a different door than
    the public route; closing signup must not close that one too.
    """
    async with features("producta", invite_only=True):
        inv = await _admin_invite(
            client, "producta", "chosen@example.com",
            full_name="Chosen One", plan_code="practice", send_email=False,
        )

        refused = await client.post(
            "/api/v1/auth/register-individual",
            json={"email": "chosen@example.com", "password": PW, "full_name": "Chosen One"},
            headers=product_headers(),
        )
        assert refused.status_code == 403  # the invite is the ONLY door

        acc = await client.post(
            "/api/v1/auth/invites/accept",
            json={"token": _token(inv["link"]), "password": PW},
        )
        assert acc.status_code == 201, acc.text

        me = await client.get("/api/v1/auth/me", headers=auth(acc.json()["access_token"]))
        assert me.status_code == 200
        assert me.json()["email"] == "chosen@example.com"

        # They landed on their own tenant with a live subscription — i.e. the
        # trial the cohort is being let in for, not a shell account.
        sub = await client.get(
            "/api/v1/subscription", headers=auth(acc.json()["access_token"])
        )
        assert sub.status_code == 200, sub.text


@pytest.mark.asyncio
async def test_invite_only_overrides_google_auto_provision(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Google is the other self-signup door. Invite-only shuts it too.

    Otherwise a product that opted into auto-provisioning earlier would stay
    wide open through Google while its own signup form said no.

    The platform creds must be set, or this passes for the wrong reason: an
    unconfigured platform also answers 401. `assert_all_called` below is what
    proves the refusal happened AFTER talking to Google, i.e. on the flag.
    """
    monkeypatch.setattr(settings, "google_client_id", "test-client-id")
    monkeypatch.setattr(settings, "google_client_secret", "test-client-secret")

    async with features("producta", invite_only=True, google_auto_provision=True):
        with respx.mock(assert_all_called=True) as mock:
            mock_google_ok(mock, email="sidedoor@example.com", name="Side Door")
            r = await client.post(
                "/api/v1/auth/google",
                json={"code": "auth-code-xyz", "redirect_uri": "https://producta.app/cb"},
                headers=product_headers(),
            )
    assert r.status_code == 401
    assert "no account" in r.json()["message"]


@pytest.mark.asyncio
async def test_invite_listing_is_the_cohort_view(client: AsyncClient) -> None:
    """One row per invite with a derived status, newest first, no token."""
    # pending
    await _admin_invite(client, "producta", "pending@example.com", send_email=False)
    # accepted
    acc_inv = await _admin_invite(client, "producta", "accepted@example.com", send_email=False)
    acc = await client.post(
        "/api/v1/auth/invites/accept",
        json={"token": _token(acc_inv["link"]), "password": PW},
    )
    assert acc.status_code == 201, acc.text
    # revoked — a second invite for the same email supersedes the first
    await _admin_invite(client, "producta", "revoked@example.com", send_email=False)
    await _admin_invite(client, "producta", "revoked@example.com", send_email=False)
    # expired
    await _admin_invite(client, "producta", "expired@example.com", send_email=False)
    async with session_scope() as db:
        with bypass_product(), bypass_tenant():
            row = await db.scalar(
                select(InviteToken).where(InviteToken.email == "expired@example.com")
            )
            row.expires_at = datetime.now(UTC) - timedelta(minutes=1)

    r = await client.get("/api/v1/admin/products/producta/invites", headers=ADMIN)
    assert r.status_code == 200, r.text
    rows = r.json()

    by_email: dict[str, list[str]] = {}
    for row in rows:
        by_email.setdefault(row["email"], []).append(row["status"])

    assert by_email["pending@example.com"] == ["pending"]
    assert by_email["accepted@example.com"] == ["accepted"]
    assert by_email["expired@example.com"] == ["expired"]
    # Two for the same email: the newer is live, the older was revoked.
    assert sorted(by_email["revoked@example.com"]) == ["pending", "revoked"]

    # Newest first.
    created = [row["created_at"] for row in rows]
    assert created == sorted(created, reverse=True)

    # The token never leaves the server — only its hash is stored.
    assert "token" not in rows[0] and "token_hash" not in rows[0]

    pending_only = await client.get(
        "/api/v1/admin/products/producta/invites?status=pending", headers=ADMIN
    )
    assert pending_only.status_code == 200
    assert {row["status"] for row in pending_only.json()} == {"pending"}
    assert "accepted@example.com" not in {row["email"] for row in pending_only.json()}


@pytest.mark.asyncio
async def test_invite_listing_is_platform_admin_only_and_product_scoped(
    client: AsyncClient,
) -> None:
    await _admin_invite(client, "producta", "a-side@example.com", send_email=False)

    no_admin = await client.get("/api/v1/admin/products/producta/invites")
    assert no_admin.status_code in (401, 403)

    # A tenant owner's own token is not a platform-admin token.
    tok = await register_tenant(client, slug="nosy")
    as_user = await client.get(
        "/api/v1/admin/products/producta/invites", headers=auth(tok["access_token"])
    )
    assert as_user.status_code in (401, 403)

    # Another product's listing does not show producta's invites.
    other = await client.get("/api/v1/admin/products/productb/invites", headers=ADMIN)
    assert other.status_code == 200
    assert "a-side@example.com" not in {row["email"] for row in other.json()}

    missing = await client.get("/api/v1/admin/products/nope/invites", headers=ADMIN)
    assert missing.status_code == 404
