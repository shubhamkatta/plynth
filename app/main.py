"""FastAPI application factory."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api import pages
from app.api.v1.router import api_router
from app.core.config import settings
from app.core.database import engine
from app.core.error_handlers import register_handlers
from app.core.logging import configure_logging, get_logger
from app.core.redis import get_redis
from app.middleware.rate_limit import RateLimitMiddleware
from app.middleware.request_context import RequestContextMiddleware

log = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    log.info("startup", env=settings.app_env, version="0.1.0")
    yield
    await engine.dispose()
    log.info("shutdown")


def create_app() -> FastAPI:
    # /docs + /openapi.json hand attackers a full map of every route,
    # payload, header, and error code. Auth still gates the endpoints, but
    # leaving the schema public costs us reconnaissance hardening for no
    # operational benefit. Hide in production; ops can flip the env var
    # `EXPOSE_OPENAPI=true` for a one-off (e.g. importing into Postman).
    expose_openapi = (not settings.is_production) or settings.expose_openapi
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        # Starlette answers unhandled errors with a traceback page whenever
        # debug=True, bypassing our generic 500 handler, so debug can never
        # be on in production no matter what APP_DEBUG says.
        debug=settings.app_debug and not settings.is_production,
        lifespan=lifespan,
        docs_url="/docs"        if expose_openapi else None,
        openapi_url="/openapi.json" if expose_openapi else None,
        redoc_url=None,
    )

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)

    register_handlers(app)

    @app.get("/health", tags=["meta"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready", tags=["meta"])
    async def ready() -> JSONResponse:
        """Can this process do real work? A DB query and a Redis ping, each
        with a deadline, so a wedged pool answers 503 quickly instead of
        hanging. The container health check calls this (``/health`` only
        proves the event loop turns; it kept passing while logins hung)."""

        async def db() -> None:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))

        try:
            await asyncio.wait_for(db(), timeout=3)
            await asyncio.wait_for(get_redis().ping(), timeout=3)
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    app.include_router(api_router, prefix=settings.api_prefix)
    app.include_router(pages.router)
    return app


app = create_app()
