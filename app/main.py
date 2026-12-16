"""FastAPI application factory, lifespan management, and security headers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from app import __version__
from app.api.routes.health import router as health_router
from app.config import Settings, get_settings
from app.database.session import (
    create_engine_from_settings,
    create_session_factory,
    verify_database_connection,
)
from app.logging import configure_logging, get_logger


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Apply strict default HTTP security headers to all API responses."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'none'; frame-ancestors 'none'",
        )
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )
        return response


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    cfg = settings or get_settings()
    configure_logging(log_level=cfg.log_level, log_format=cfg.log_format)
    logger = get_logger(__name__)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg.ensure_storage_dirs()
        engine = create_engine_from_settings(cfg)
        session_factory = create_session_factory(engine)
        app.state.settings = cfg
        app.state.db_engine = engine
        app.state.db_session_factory = session_factory

        db_ok = await verify_database_connection(engine)
        logger.info(
            "application_started",
            app_env=cfg.app_env,
            timezone=cfg.timezone,
            database_target=cfg.redacted_database_target(),
            database_connected=db_ok,
        )
        try:
            yield
        finally:
            await engine.dispose()
            logger.info("application_stopped")

    is_prod = cfg.app_env == "production"
    app = FastAPI(
        title=cfg.app_name,
        version=__version__,
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        openapi_url=None if is_prod else "/openapi.json",
        lifespan=lifespan,
    )
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(health_router)
    return app
