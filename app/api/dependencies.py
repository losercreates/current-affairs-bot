"""Shared FastAPI dependencies."""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield an async database session from the app state session factory."""
    session_factory = request.app.state.db_session_factory
    async with session_factory() as session:
        yield session
