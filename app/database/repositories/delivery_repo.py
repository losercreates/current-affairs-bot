"""Repository for idempotent Telegram delivery history."""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import select

from app.database.models.operations import Delivery
from app.database.repositories.base import BaseRepository


class DeliveryRepository(BaseRepository[Delivery]):
    """Persistence operations for scheduled deliveries and failure alerts."""

    model = Delivery

    async def get_scheduled(
        self,
        delivery_type: str,
        target_date: date,
        chat_id: int,
    ) -> Delivery | None:
        """Fetch an existing scheduled delivery row by `(delivery_type, target_date, chat_id)`."""
        stmt = select(Delivery).where(
            Delivery.delivery_type == delivery_type,
            Delivery.target_date == target_date,
            Delivery.telegram_chat_id == chat_id,
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_or_create_scheduled(
        self,
        delivery_type: str,
        target_date: date,
        chat_id: int,
    ) -> tuple[Delivery, bool]:
        """Fetch or create a pending scheduled delivery record (`morning_digest`/`evening_quiz`)."""
        if delivery_type not in ("morning_digest", "evening_quiz"):
            raise ValueError(f"Unsupported scheduled delivery_type={delivery_type!r}")
        existing = await self.get_scheduled(delivery_type, target_date, chat_id)
        if existing is not None:
            return existing, False

        delivery = Delivery(
            delivery_type=delivery_type,
            target_date=target_date,
            telegram_chat_id=chat_id,
            status="pending",
            attempts=0,
        )
        self.add(delivery)
        await self.flush()
        return delivery, True

    async def create_failure_alert(self, target_date: date, chat_id: int) -> Delivery:
        """Create a new failure-alert delivery record."""
        delivery = Delivery(
            delivery_type="failure_alert",
            target_date=target_date,
            telegram_chat_id=chat_id,
            status="pending",
            attempts=0,
        )
        self.add(delivery)
        await self.flush()
        return delivery

    async def mark_sent(
        self,
        delivery: Delivery,
        *,
        telegram_message_id: int | None,
    ) -> Delivery:
        """Record successful delivery."""
        delivery.status = "sent"
        delivery.attempts += 1
        delivery.telegram_message_id = telegram_message_id
        delivery.delivered_at = datetime.now(UTC)
        delivery.error_message = None
        await self.flush()
        return delivery

    async def mark_failed(self, delivery: Delivery, *, error_message: str) -> Delivery:
        """Record a failed delivery attempt."""
        delivery.status = "failed"
        delivery.attempts += 1
        delivery.error_message = error_message[:1000]
        await self.flush()
        return delivery

    async def list_recent(self, *, limit: int = 20) -> list[Delivery]:
        """List recent delivery records newest first."""
        stmt = (
            select(Delivery).order_by(Delivery.created_at.desc(), Delivery.id.desc()).limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())
