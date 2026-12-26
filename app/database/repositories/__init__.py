"""Database repository layer."""

from app.database.repositories.base import BaseRepository
from app.database.repositories.delivery_repo import DeliveryRepository
from app.database.repositories.documents_repo import DailyDigestRepository, StudyNoteRepository
from app.database.repositories.ingestion_repo import ArticleRepository
from app.database.repositories.processing_repo import (
    LLMUsageRepository,
    LLMUsageSummaryRow,
    TopicLinkSpec,
    TopicRepository,
    TopicWriteSpec,
)
from app.database.repositories.quiz_repo import (
    QuestionWriteSpec,
    QuizAttemptRepository,
    QuizRepository,
    TelegramUserRepository,
)
from app.database.repositories.system_repo import ProcessingJobRepository, SourceRepository

__all__ = [
    "ArticleRepository",
    "BaseRepository",
    "DailyDigestRepository",
    "DeliveryRepository",
    "LLMUsageRepository",
    "LLMUsageSummaryRow",
    "ProcessingJobRepository",
    "QuestionWriteSpec",
    "QuizAttemptRepository",
    "QuizRepository",
    "SourceRepository",
    "StudyNoteRepository",
    "TelegramUserRepository",
    "TopicLinkSpec",
    "TopicRepository",
    "TopicWriteSpec",
]
