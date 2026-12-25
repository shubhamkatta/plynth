"""F1: production refuses to boot with default / weak secrets."""

import base64
import secrets

import pytest
from pydantic import ValidationError

from app.core.config import Settings

STRONG = secrets.token_hex(32)
KEY = base64.urlsafe_b64encode(b"\x01" * 32).rstrip(b"=").decode()


def make(**over: object) -> Settings:
    base: dict[str, object] = {
        "database_url": "postgresql+asyncpg://u:p@localhost:5432/x",
        "redis_url": "redis://localhost:6379/0",
        "app_env": "production",
        "jwt_secret": STRONG,
        "platform_admin_token": STRONG,
        "env_encryption_key": KEY,
    }
    base.update(over)
    return Settings(_env_file=None, **base)  # type: ignore[arg-type]


def test_production_with_strong_secrets_boots() -> None:
    assert make().is_production


def test_production_allows_unset_platform_admin_token() -> None:
    assert make(platform_admin_token="").platform_admin_token == ""


@pytest.mark.parametrize(
    "bad",
    [
        "change-me",
        "change-me-in-production-please",
        "CHANGE-ME-" + "x" * 40,  # known marker, long enough, wrong case
        "GENERATE_ME_openssl_rand_hex_32",
        "short",
        "a" * 31,
        "",
    ],
)
def test_production_rejects_weak_jwt_secret(bad: str) -> None:
    with pytest.raises(ValidationError) as ei:
        make(jwt_secret=bad)
    assert "JWT_SECRET" in str(ei.value)


@pytest.mark.parametrize(
    "bad", ["change-me-platform-admin-token", "GENERATE_ME_openssl_rand_hex_32", "tooshort"]
)
def test_production_rejects_weak_platform_admin_token(bad: str) -> None:
    with pytest.raises(ValidationError) as ei:
        make(platform_admin_token=bad)
    assert "PLATFORM_ADMIN_TOKEN" in str(ei.value)


def test_production_requires_env_encryption_key() -> None:
    with pytest.raises(ValidationError) as ei:
        make(env_encryption_key="")
    assert "ENV_ENCRYPTION_KEY" in str(ei.value)


def test_error_never_echoes_secret_values() -> None:
    with pytest.raises(ValidationError) as ei:
        make(jwt_secret="change-me-in-production-please", platform_admin_token="tooshort-secret")
    msg = str(ei.value)
    assert "change-me-in-production-please" not in msg
    assert "tooshort-secret" not in msg
    assert "input_value" not in msg


@pytest.mark.parametrize("env", ["development", "staging", "test"])
def test_non_production_keeps_permissive_defaults(env: str) -> None:
    s = make(
        app_env=env, jwt_secret="change-me", platform_admin_token="change-me", env_encryption_key=""
    )
    assert s.jwt_secret == "change-me"


def test_default_jwt_secret_still_loads_outside_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JWT_SECRET", raising=False)
    s = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://u:p@localhost:5432/x",
        redis_url="redis://localhost:6379/0",
    )
    assert s.jwt_secret == "change-me"  # permissive default outside production
