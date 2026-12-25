"""High-severity RBAC fixes: no privilege escalation through role grants, and
no cross-tenant writes through role / tenant routes."""

import json
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.core import config
from tests.conftest import auth, platform_admin_headers, product_headers, register_tenant

PW = "AdminPassw0rd!!"


async def _user(client: AsyncClient, owner_tok: dict, email: str, role: str) -> dict:  # type: ignore[type-arg]
    r = await client.post(
        "/api/v1/users",
        json={"email": email, "role_codes": [role], "initial_password": PW},
        headers=auth(owner_tok["access_token"]),
    )
    assert r.status_code == 201, r.text
    lg = await client.post(
        "/api/v1/auth/login", json={"email": email, "password": PW},
        headers=product_headers("producta"),
    )
    assert lg.status_code == 200, lg.text
    h = auth(lg.json()["access_token"])
    me = (await client.get("/api/v1/auth/me", headers=h)).json()
    return {"h": h, "id": me["id"]}


async def _role_id(client: AsyncClient, h: dict, name: str) -> str:  # type: ignore[type-arg]
    roles = (await client.get("/api/v1/roles", headers=h)).json()
    return next(r["id"] for r in roles if r["name"] == name)


async def _perms(client: AsyncClient, h: dict) -> list[str]:  # type: ignore[type-arg]
    return list((await client.get("/api/v1/auth/me", headers=h)).json()["permissions"])


# --- H1: escalation ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_admin_cannot_create_an_owner_user(client: AsyncClient) -> None:
    owner = await register_tenant(client, slug="esc1")
    adm = await _user(client, owner, "adm@esc1.example.com", "admin")
    r = await client.post(
        "/api/v1/users",
        json={"email": "x@esc1.example.com", "role_codes": ["owner"], "initial_password": PW},
        headers=adm["h"],
    )
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "forbidden"


@pytest.mark.asyncio
async def test_admin_cannot_self_assign_owner(client: AsyncClient) -> None:
    owner = await register_tenant(client, slug="esc2")
    adm = await _user(client, owner, "adm@esc2.example.com", "admin")
    owner_role = await _role_id(client, adm["h"], "owner")
    r = await client.post(
        "/api/v1/roles/assign", json={"user_id": adm["id"], "role_id": owner_role}, headers=adm["h"]
    )
    assert r.status_code == 403, r.text
    assert "*:*" not in await _perms(client, adm["h"])


@pytest.mark.asyncio
async def test_admin_cannot_invite_owner_by_link(client: AsyncClient) -> None:
    owner = await register_tenant(client, slug="esc3")
    adm = await _user(client, owner, "adm@esc3.example.com", "admin")
    r = await client.post(
        "/api/v1/users/invites",
        json={"email": "y@esc3.example.com", "role_codes": ["owner"]}, headers=adm["h"],
    )
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_admin_cannot_mint_or_extend_a_role_with_wildcard(client: AsyncClient) -> None:
    owner = await register_tenant(client, slug="esc4")
    adm = await _user(client, owner, "adm@esc4.example.com", "admin")
    r = await client.post(
        "/api/v1/roles", json={"name": "sneaky", "permission_codes": ["*:*"]}, headers=adm["h"]
    )
    assert r.status_code == 403, r.text
    ok = await client.post(
        "/api/v1/roles", json={"name": "fine", "permission_codes": ["users:read"]},
        headers=adm["h"],
    )
    assert ok.status_code == 201, ok.text
    r = await client.patch(
        f"/api/v1/roles/{ok.json()['id']}", json={"permission_codes": ["users:*"]}, headers=adm["h"]
    )
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_owner_and_admin_can_still_grant_what_they_hold(client: AsyncClient) -> None:
    owner = await register_tenant(client, slug="esc5")
    adm = await _user(client, owner, "adm@esc5.example.com", "admin")
    # owner -> owner/admin/member are all fine
    for role in ("owner", "admin", "member"):
        r = await client.post(
            "/api/v1/users",
            json={"email": f"{role}x@esc5.example.com", "role_codes": [role], "initial_password": PW},
            headers=auth(owner["access_token"]),
        )
        assert r.status_code == 201, (role, r.text)
    # admin -> admin and member are fine (same authority), default role too
    for roles in (["admin"], ["member"], []):
        r = await client.post(
            "/api/v1/users",
            json={"email": f"a{len(roles)}{uuid4().hex[:4]}@esc5.example.com",
                  "role_codes": roles, "initial_password": PW},
            headers=adm["h"],
        )
        assert r.status_code == 201, (roles, r.text)


@pytest.mark.asyncio
async def test_limited_inviter_can_grant_working_roles_but_not_authority(
    client: AsyncClient,
) -> None:
    """The clinic_admin shape: holds users:write, invites staff whose roles
    carry permissions the inviter lacks (e.g. clinical reads)."""
    owner = await register_tenant(client, slug="esc6")
    ho = auth(owner["access_token"])
    for name, perms in (
        ("front_desk", ["users:write", "users:read"]),
        ("clinician", ["credits:read", "jobs:read", "storage:read"]),  # none held by front_desk
    ):
        r = await client.post(
            "/api/v1/roles", json={"name": name, "permission_codes": perms}, headers=ho
        )
        assert r.status_code == 201, r.text
    desk = await _user(client, owner, "desk@esc6.example.com", "front_desk")
    ok = await client.post(
        "/api/v1/users",
        json={"email": "c@esc6.example.com", "role_codes": ["clinician"], "initial_password": PW},
        headers=desk["h"],
    )
    assert ok.status_code == 201, ok.text
    for forbidden in ("owner", "admin"):
        r = await client.post(
            "/api/v1/users",
            json={"email": f"{forbidden}z@esc6.example.com", "role_codes": [forbidden],
                  "initial_password": PW},
            headers=desk["h"],
        )
        assert r.status_code == 403, (forbidden, r.text)


# --- H2: cross-tenant -------------------------------------------------------------

@pytest.mark.asyncio
async def test_admin_cannot_assign_roles_to_another_tenants_user(client: AsyncClient) -> None:
    a = await register_tenant(client, slug="iso1a")
    b = await register_tenant(client, slug="iso1b")
    adm = await _user(client, a, "adm@iso1a.example.com", "admin")
    b_member = await _user(client, b, "m@iso1b.example.com", "member")
    admin_role = await _role_id(client, adm["h"], "admin")
    r = await client.post(
        "/api/v1/roles/assign", json={"user_id": b_member["id"], "role_id": admin_role},
        headers=adm["h"],
    )
    assert r.status_code == 404, r.text
    assert "roles:write" not in await _perms(client, b_member["h"])


@pytest.mark.asyncio
async def test_other_tenants_custom_roles_are_untouchable(client: AsyncClient) -> None:
    a = await register_tenant(client, slug="iso2a")
    b = await register_tenant(client, slug="iso2b")
    adm = await _user(client, a, "adm@iso2a.example.com", "admin")
    rb = await client.post(
        "/api/v1/roles", json={"name": "bcustom", "permission_codes": ["users:read"]},
        headers=auth(b["access_token"]),
    )
    assert rb.status_code == 201
    rid = rb.json()["id"]
    r = await client.patch(f"/api/v1/roles/{rid}", json={"description": "pwned"}, headers=adm["h"])
    assert r.status_code == 404, r.text
    mine = await _user(client, a, "me@iso2a.example.com", "member")
    r = await client.post(
        "/api/v1/roles/assign", json={"user_id": mine["id"], "role_id": rid}, headers=adm["h"]
    )
    assert r.status_code == 404, r.text
    # the owner of that role can still edit it
    ok = await client.patch(
        f"/api/v1/roles/{rid}", json={"description": "mine"}, headers=auth(b["access_token"])
    )
    assert ok.status_code == 200, ok.text


@pytest.mark.asyncio
async def test_assign_within_own_tenant_and_scope_rules(client: AsyncClient) -> None:
    a = await register_tenant(client, slug="iso3a")
    b = await register_tenant(client, slug="iso3b")
    ha = auth(a["access_token"])
    member = await _user(client, a, "m@iso3a.example.com", "member")
    admin_role = await _role_id(client, ha, "admin")
    ok = await client.post(
        "/api/v1/roles/assign", json={"user_id": member["id"], "role_id": admin_role}, headers=ha
    )
    assert ok.status_code == 204, ok.text
    b_tid = (await client.get("/api/v1/auth/me", headers=auth(b["access_token"]))).json()["tenant_id"]
    bad = await client.post(
        "/api/v1/roles/assign",
        json={"user_id": member["id"], "role_id": admin_role, "scope_tenant_id": b_tid},
        headers=ha,
    )
    assert bad.status_code == 404, bad.text


@pytest.mark.asyncio
async def test_tenant_routes_reject_other_root_tenants(client: AsyncClient) -> None:
    a = await register_tenant(client, slug="iso4a")
    b = await register_tenant(client, slug="iso4b")
    ha = auth(a["access_token"])
    a_tid = (await client.get("/api/v1/auth/me", headers=ha)).json()["tenant_id"]
    b_tid = (await client.get("/api/v1/auth/me", headers=auth(b["access_token"]))).json()["tenant_id"]
    assert (await client.patch(f"/api/v1/tenants/{b_tid}", json={"name": "x"}, headers=ha)).status_code == 404
    assert (await client.post(f"/api/v1/tenants/{b_tid}/deactivate", headers=ha)).status_code == 404
    assert (await client.post(f"/api/v1/tenants/{b_tid}/activate", headers=ha)).status_code == 404
    # own tenant is unchanged behaviour
    ok = await client.patch(f"/api/v1/tenants/{a_tid}", json={"name": "Renamed"}, headers=ha)
    assert ok.status_code == 200, ok.text
    assert (await client.post(f"/api/v1/tenants/{a_tid}/deactivate", headers=ha)).status_code == 200
    # B untouched
    r = await client.get("/api/v1/tenants", headers=auth(b["access_token"]))
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_platform_admin_keeps_cross_tenant_reach(client: AsyncClient) -> None:
    a = await register_tenant(client, slug="iso5a")
    b = await register_tenant(client, slug="iso5b")
    b_tid = (await client.get("/api/v1/auth/me", headers=auth(b["access_token"]))).json()["tenant_id"]
    god = {**platform_admin_headers(), **product_headers("producta")}
    r = await client.patch(f"/api/v1/tenants/{b_tid}", json={"name": "ByOps"}, headers=god)
    assert r.status_code == 200, r.text
    me = (await client.get("/api/v1/auth/me", headers=auth(a["access_token"]))).json()
    owner_role = await _role_id(client, god, "owner")
    r = await client.post(
        "/api/v1/roles/assign", json={"user_id": me["id"], "role_id": owner_role}, headers=god
    )
    assert r.status_code == 204, r.text


# --- H3: mock webhooks in production -------------------------------------------------

@pytest.mark.asyncio
async def test_mock_billing_webhook_is_rejected_in_production(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await register_tenant(client, slug="mockprod")
    body = json.dumps({"type": "invoice.paid", "data": {"id": "in_forged", "amount_paid": 1}})
    monkeypatch.setattr(config.settings, "app_env", "production")
    r = await client.post("/api/v1/webhooks/billing", content=body)
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_signature"


@pytest.mark.asyncio
async def test_mock_billing_webhook_still_works_outside_production(client: AsyncClient) -> None:
    body = json.dumps({"type": "something.unknown", "data": {}})
    r = await client.post("/api/v1/webhooks/billing", content=body)
    assert r.status_code == 200
