"""Tests for FastAPI health, readiness, and HTTP security headers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

from app.api.dependencies import get_db_session
from app.config import Settings
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError


async def test_liveness_and_security_headers(test_settings: Settings) -> None:
    app = create_app(test_settings)
    app.state.settings = test_settings

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "current-affairs-brief",
        "timezone": "Asia/Kolkata",
    }
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert "camera=()" in response.headers["permissions-policy"]


async def test_readiness_returns_200_when_db_ok(test_settings: Settings) -> None:
    app = create_app(test_settings)
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=1)

    async def override_db() -> AsyncIterator[AsyncMock]:
        yield mock_session

    app.dependency_overrides[get_db_session] = override_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        response = await client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "connected"}


async def test_readiness_returns_503_without_leaking_sql_errors(test_settings: Settings) -> None:
    app = create_app(test_settings)
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(
        side_effect=OperationalError("SELECT 1", {}, Exception("password auth failed for upsc_app"))
    )

    async def override_db() -> AsyncIterator[AsyncMock]:
        yield mock_session

    app.dependency_overrides[get_db_session] = override_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        response = await client.get("/health/ready")

    assert response.status_code == 503
    payload = response.json()
    assert payload == {"status": "degraded", "database": "unavailable"}
    assert "upsc_app" not in response.text
    assert "password" not in response.text
