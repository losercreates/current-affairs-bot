"""Export all ORM models so Alembic autogenerate discovers every table."""

from app.database.models.content import ArticleTopic, DailyDigest, StudyNote, Topic, TopicCategory
from app.database.models.ingestion import Article, ExtractionStatus, Source
from app.database.models.operations import (
    Delivery,
    JobStage,
    JobStatus,
    LLMUsageLog,
    ProcessingJob,
    TelegramUser,
)
from app.database.models.quiz import Question, Quiz, QuizAttempt, QuizResponse

__all__ = [
    "Article",
    "ArticleTopic",
    "DailyDigest",
    "Delivery",
    "ExtractionStatus",
    "JobStage",
    "JobStatus",
    "LLMUsageLog",
    "ProcessingJob",
    "Question",
    "Quiz",
    "QuizAttempt",
    "QuizResponse",
    "Source",
    "StudyNote",
    "TelegramUser",
    "Topic",
    "TopicCategory",
]
