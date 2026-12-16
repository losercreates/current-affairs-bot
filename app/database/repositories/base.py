"""Generic typed async repository base class."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.database.base import Base


class BaseRepository[ModelT: Base]:
    """Minimal shared persistence helper for SQLAlchemy async sessions."""

    model: type[ModelT]

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, entity_id: int) -> ModelT | None:
        """Fetch an entity by primary key."""
        return await self._session.get(self.model, entity_id)

    def add(self, entity: ModelT) -> ModelT:
        """Stage a new entity in the current session."""
        self._session.add(entity)
        return entity

    async def flush(self) -> None:
        """Flush staged changes to the database."""
        await self._session.flush()
