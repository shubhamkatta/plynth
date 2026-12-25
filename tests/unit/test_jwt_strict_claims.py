"""F9: decode_token requires exp, iat, sub, jti and typ."""

import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import jwt
import pytest

from app.core.config import settings
from app.core.security import decode_token, issue_token


def forge(**drop: Any) -> str:
    """A validly *signed* token, minus the named claims."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": str(uuid4()),
        "tid": None,
        "pid": str(uuid4()),
        "typ": "access",
        "iat": now,
        "exp": now + 600,
        "jti": str(uuid4()),
    }
    for k in drop:
        claims.pop(k)
    return jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)


@pytest.mark.parametrize("missing", ["exp", "iat", "sub", "jti", "typ"])
def test_signed_token_missing_a_required_claim_is_rejected(missing: str) -> None:
    with pytest.raises(jwt.MissingRequiredClaimError) as ei:
        decode_token(forge(**{missing: None}))
    assert ei.value.claim == missing


@pytest.mark.parametrize("missing", ["exp", "iat", "sub", "jti", "typ"])
def test_missing_claim_is_a_pyjwt_error_so_callers_return_401(missing: str) -> None:
    # Every caller catches jwt.PyJWTError -> Unauthorized.
    with pytest.raises(jwt.PyJWTError):
        decode_token(forge(**{missing: None}), expected_type="access")


def test_complete_forged_token_is_accepted_only_because_it_is_complete() -> None:
    assert decode_token(forge(), expected_type="access")["typ"] == "access"


@pytest.mark.parametrize("typ", ["access", "refresh", "mfa"])
def test_every_issued_token_type_still_decodes(typ: str) -> None:
    tok, jti, _ = issue_token(subject=uuid4(), tenant_id=uuid4(), product_id=uuid4(), typ=typ)  # type: ignore[arg-type]
    payload = decode_token(tok, expected_type=typ)  # type: ignore[arg-type]
    assert payload["jti"] == jti
    for claim in ("exp", "iat", "sub", "jti", "typ"):
        assert claim in payload


def test_tokens_with_null_tenant_or_product_still_decode() -> None:
    tok, _, _ = issue_token(subject=uuid4(), tenant_id=None, product_id=None)
    assert decode_token(tok)["tid"] is None


def test_existing_protections_unchanged() -> None:
    now = datetime.now(UTC)
    expired = jwt.encode(
        {"sub": "x", "typ": "access", "jti": "j", "iat": int((now - timedelta(hours=2)).timestamp()),
         "exp": int((now - timedelta(hours=1)).timestamp())},
        settings.jwt_secret, algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(jwt.ExpiredSignatureError):
        decode_token(expired)
    bad_sig = jwt.encode({"sub": "x"}, "some-other-secret-that-is-long-enough!!", algorithm="HS256")
    with pytest.raises(jwt.PyJWTError):
        decode_token(bad_sig)
    none_alg = jwt.encode({"sub": "x"}, key="", algorithm="none")
    with pytest.raises(jwt.PyJWTError):
        decode_token(none_alg)
    tok, _, _ = issue_token(subject=uuid4(), tenant_id=None, product_id=None, typ="refresh")
    with pytest.raises(jwt.InvalidTokenError):
        decode_token(tok, expected_type="access")


@pytest.mark.asyncio
async def test_forged_token_without_jti_is_401_not_500(client) -> None:  # type: ignore[no-untyped-def]
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": forge(jti=None, typ=None)})
    assert r.status_code == 401
    r = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": jwt.encode(
            {"sub": str(uuid4()), "typ": "refresh", "iat": int(time.time()),
             "exp": int(time.time()) + 60},
            settings.jwt_secret, algorithm=settings.jwt_algorithm)},
    )
    assert r.status_code == 401
    r = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {forge(exp=None)}"})
    assert r.status_code == 401
