"""APP_DEBUG=true must not put tracebacks on the wire in production.

Starlette's ServerErrorMiddleware returns a traceback page whenever
`debug=True`, *instead of* the app's registered 500 handler. So the custom
handler's generic envelope is only safe if debug is off.
"""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core import config
from app.main import create_app


def _app_with_boom(monkeypatch: pytest.MonkeyPatch, *, env: str, debug: bool) -> FastAPI:
    monkeypatch.setattr(config.settings, "app_env", env)
    monkeypatch.setattr(config.settings, "app_debug", debug)
    app = create_app()

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("internal-detail: SELECT secret FROM vault")

    return app


async def _get_boom(app: FastAPI) -> tuple[int, str]:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/boom")
        return r.status_code, r.text


@pytest.mark.asyncio
async def test_production_with_debug_on_still_returns_generic_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status, body = await _get_boom(_app_with_boom(monkeypatch, env="production", debug=True))
    assert status == 500
    assert "internal-detail" not in body
    assert "Traceback" not in body
    assert '"code":"internal_error"' in body.replace(" ", "")


@pytest.mark.asyncio
async def test_production_without_debug_returns_generic_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status, body = await _get_boom(_app_with_boom(monkeypatch, env="production", debug=False))
    assert status == 500
    assert "internal-detail" not in body


@pytest.mark.asyncio
async def test_development_debug_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local developers keep the interactive traceback page."""
    app = _app_with_boom(monkeypatch, env="development", debug=True)
    assert app.debug is True
    status, body = await _get_boom(app)
    assert status == 500
    assert "internal-detail" in body
