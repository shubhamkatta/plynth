"""F8: LIKE wildcards in a storage `prefix` must match literally."""

import pytest
from httpx import AsyncClient

from app.services.storage import _escape_like
from tests.conftest import auth, register_tenant


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("plain", "plain"),
        ("a_b", "a\\_b"),
        ("100%", "100\\%"),
        ("back\\slash", "back\\\\slash"),
        ("\\%_", "\\\\\\%\\_"),  # backslash escaped first, not double-escaped
        ("", ""),
    ],
)
def test_escape_like(raw: str, escaped: str) -> None:
    assert _escape_like(raw) == escaped


async def _seed(client: AsyncClient, tok: dict, keys: list[str]) -> dict[str, str]:  # type: ignore[type-arg]
    h = auth(tok["access_token"])
    r = await client.post("/api/v1/storage/collections", json={"name": "prefs"}, headers=h)
    assert r.status_code == 201, r.text
    for k in keys:
        r = await client.put(f"/api/v1/storage/prefs/{k}", json={"value": {"k": k}}, headers=h)
        assert r.status_code == 200, r.text
    return h


async def _list(client: AsyncClient, h: dict[str, str], prefix: str) -> list[str]:
    r = await client.get("/api/v1/storage/prefs", params={"prefix": prefix}, headers=h)
    assert r.status_code == 200, r.text
    return sorted(i["key"] for i in r.json()["items"])


@pytest.mark.asyncio
async def test_underscore_in_prefix_is_not_a_wildcard(client: AsyncClient) -> None:
    tok = await register_tenant(client, slug="like1")
    h = await _seed(client, tok, ["a_b", "a_c", "axb", "azz"])
    assert await _list(client, h, "a_") == ["a_b", "a_c"]  # was: all four


@pytest.mark.asyncio
async def test_percent_and_backslash_prefixes_match_nothing_extra(client: AsyncClient) -> None:
    tok = await register_tenant(client, slug="like2")
    h = await _seed(client, tok, ["alpha", "beta", "a_b"])
    assert await _list(client, h, "%") == []  # was: every key
    assert await _list(client, h, "a%") == []
    assert await _list(client, h, "\\") == []
    assert await _list(client, h, "_") == []  # was: every key


@pytest.mark.asyncio
async def test_ordinary_prefixes_still_work(client: AsyncClient) -> None:
    tok = await register_tenant(client, slug="like3")
    h = await _seed(client, tok, ["user.1", "user.2", "other"])
    assert await _list(client, h, "user.") == ["user.1", "user.2"]
    assert await _list(client, h, "") != []  # empty prefix = no filter (unchanged)
    assert await _list(client, h, "nope") == []


@pytest.mark.asyncio
async def test_prefix_scan_still_tenant_scoped(client: AsyncClient) -> None:
    a = await register_tenant(client, slug="like4a")
    b = await register_tenant(client, slug="like4b")
    ha = await _seed(client, a, ["shared_key"])
    hb = await _seed(client, b, ["other_key"])
    assert await _list(client, ha, "s") == ["shared_key"]
    assert await _list(client, hb, "s") == []
