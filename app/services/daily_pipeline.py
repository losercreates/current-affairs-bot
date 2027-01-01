"""Decoupled daily pipeline orchestration with retries, resumability, and advisory locks."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.database.models.ingestion import Article, ExtractionStatus
from app.database.models.operations import Delivery
from app.database.models.quiz import Quiz
from app.database.repositories.documents_repo import DailyDigestRepository, StudyNoteRepository
from app.database.repositories.processing_repo import LLMUsageRepository, TopicRepository
from app.database.repositories.quiz_repo import TelegramUserRepository
from app.documents.generator import DailyDigestBuilder, StudyNotesGenerator
from app.documents.pipeline import NotesPipeline
from app.documents.storage import DocumentStorage
from app.documents.validator import NotesValidator
from app.ingestion.adapters import get_adapter
from app.ingestion.fetchers.http_fetcher import BlockedSourceError, FetchError, HttpFetcher
from app.ingestion.pipeline import IngestionPipeline
from app.ingestion.schemas import load_sources_config
from app.ingestion.storage import IngestionStorage
from app.llm.client import LLMCallFailedError, OpenRouterClient
from app.llm.model_router import ModelRouter
from app.logging import get_logger, redact_string
from app.processing.classification import ArticleClassifier
from app.processing.consolidation import TopicConsolidator, TopicPipeline
from app.processing.taxonomy import TopicTaxonomyRegistry
from app.quizzes.generator import QuizGenerator
from app.quizzes.pipeline import QuizPipeline
from app.quizzes.validator import QuizAnswerVerifier
from app.telegram.delivery import DeliveryOutcome, TelegramDeliveryService
from telegram import Bot

logger = get_logger(__name__)

# Stable 63-bit integer key for PostgreSQL session-level advisory locking across processes.
ADVISORY_LOCK_KEY = 612839471029384

_TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    httpx.TimeoutException,
    httpx.TransportError,
    FetchError,
    LLMCallFailedError,
)
_NON_RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (BlockedSourceError,)


class StageOutcome(BaseModel):
    """Execution outcome of one stage within a daily cycle."""

    stage: str
    status: str  # completed | skipped | failed | partial
    attempts: int = 1
    detail: str | None = None


class MorningCycleResult(BaseModel):
    """End-to-end result of the morning/noon ingestion, notes, PDF, quiz, and delivery cycle."""

    target_date: date | None = None
    status: str  # completed | partial | no_content | locked | failed
    stages: list[StageOutcome] = Field(default_factory=list)
    delivery_status: str | None = None
    error_message: str | None = None


class EveningCycleResult(BaseModel):
    """Result of the evening zero-LLM quiz delivery cycle."""

    target_date: date
    status: str  # sent | skipped_duplicate | locked | failed
    delivery_status: str | None = None
    error_message: str | None = None


async def run_with_transient_retry[T](
    action: Callable[[], Awaitable[T]],
    *,
    stage_name: str,
    max_attempts: int = 2,
    backoff_seconds: float = 10.0,
    retryable_exceptions: tuple[type[BaseException], ...] = _TRANSIENT_EXCEPTIONS,
    non_retryable_exceptions: tuple[type[BaseException], ...] = _NON_RETRYABLE_EXCEPTIONS,
) -> tuple[T, int]:
    """Run an async stage callable, retrying only transient errors with bounded backoff."""
    attempts = 0
    while True:
        attempts += 1
        try:
            return await action(), attempts
        except non_retryable_exceptions:
            raise
        except retryable_exceptions as exc:
            if attempts >= max_attempts:
                raise
            delay = backoff_seconds * attempts
            logger.warning(
                "pipeline_stage_transient_retry",
                stage=stage_name,
                attempt=attempts,
                max_attempts=max_attempts,
                delay_s=delay,
                error=redact_string(str(exc))[:300],
            )
            if delay > 0:
                await asyncio.sleep(delay)


async def try_acquire_pg_advisory_lock(session: AsyncSession, key: int = ADVISORY_LOCK_KEY) -> bool:
    """Try acquiring a non-blocking PostgreSQL session-level advisory lock."""
    res = await session.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
    return bool(res.scalar_one())


async def release_pg_advisory_lock(session: AsyncSession, key: int = ADVISORY_LOCK_KEY) -> None:
    """Release a PostgreSQL session-level advisory lock held by `session`."""
    await session.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})


class DailyPipelineService:
    """Coordinates full morning and evening cycles independently of any scheduler."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        bot: Bot | Any | None = None,
        use_pg_advisory_lock: bool = True,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._bot = bot
        self._use_pg_advisory_lock = use_pg_advisory_lock
        self._in_process_lock = asyncio.Lock()
        self._doc_storage = DocumentStorage(settings.storage_dir)

    @contextlib.asynccontextmanager
    async def _acquire_cycle_lock(self):
        if self._in_process_lock.locked():
            yield False
            return

        async with self._in_process_lock:
            if not self._use_pg_advisory_lock:
                yield True
                return

            async with self._session_factory() as lock_session:
                acquired = await try_acquire_pg_advisory_lock(lock_session)
                if not acquired:
                    yield False
                    return
                try:
                    yield True
                finally:
                    with contextlib.suppress(Exception):
                        await release_pg_advisory_lock(lock_session)

    def _build_delivery_service(self, bot: Bot | Any) -> TelegramDeliveryService:
        return TelegramDeliveryService(
            bot=bot,
            session_factory=self._session_factory,
            storage=self._doc_storage,
        )

    @contextlib.asynccontextmanager
    async def _telegram_bot_ctx(self):
        if self._bot is not None:
            yield self._bot
            return
        token = (
            self._settings.telegram_bot_token.get_secret_value().strip()
            if self._settings.telegram_bot_token is not None
            else ""
        )
        if not token:
            yield None
            return
        async with Bot(token=token) as temp_bot:
            yield temp_bot

    async def _send_alert_safely(self, target_date: date, stage: str, error_summary: str) -> None:
        async with self._telegram_bot_ctx() as bot:
            if bot is None:
                logger.warning(
                    "failure_alert_skipped_no_bot_token",
                    target_date=target_date.isoformat(),
                    stage=stage,
                )
                return
            try:
                await self._build_delivery_service(bot).send_failure_alert(
                    target_date=target_date,
                    stage=stage,
                    error_summary=error_summary,
                )
            except Exception as exc:
                logger.warning(
                    "failure_alert_send_error",
                    stage=stage,
                    error=redact_string(str(exc))[:300],
                )

    async def _run_ingest(self, *, target_date: date | None, force: bool) -> int:
        sources = load_sources_config(self._settings.sources_config_path)
        active_sources = [cfg for cfg in sources.values() if cfg.is_active]
        ing_storage = IngestionStorage(self._settings.storage_dir)
        total_stored = 0
        for source_cfg in active_sources:
            fetcher = HttpFetcher(
                allowed_hosts=set(source_cfg.allowed_hosts),
                timeout_seconds=self._settings.http_timeout_seconds,
                max_response_bytes=self._settings.http_max_response_bytes,
                user_agent=self._settings.ingest_user_agent,
                request_delay_seconds=source_cfg.request_delay_seconds,
            )
            adapter = get_adapter(source_cfg.adapter_name, source_cfg, fetcher)
            async with self._session_factory() as session:
                pipeline = IngestionPipeline(
                    session=session,
                    settings=self._settings,
                    source_config=source_cfg,
                    adapter=adapter,
                    storage=ing_storage,
                )
                res = await pipeline.run(
                    target_date=target_date,
                    lookback_days=self._settings.ingest_default_lookback_days,
                    force=force,
                )
                total_stored += res.stored_articles
        return total_stored

    async def _resolve_morning_target_date(self, explicit_date: date | None) -> date | None:
        if explicit_date is not None:
            return explicit_date

        today_ist = datetime.now(self._settings.zoneinfo).date()
        cutoff = today_ist - timedelta(days=self._settings.ingest_default_lookback_days)
        async with self._session_factory() as session:
            stmt = (
                select(Article.published_date_ist)
                .where(
                    Article.extraction_status == ExtractionStatus.EXTRACTED.value,
                    Article.published_date_ist.is_not(None),
                    Article.published_date_ist >= cutoff,
                )
                .distinct()
                .order_by(Article.published_date_ist.desc())
            )
            candidate_dates = [d for d in (await session.execute(stmt)).scalars().all() if d]
            if not candidate_dates:
                return None

            user = await TelegramUserRepository(session).get_active_user()
            if user is None:
                return candidate_dates[0]

            sent_stmt = select(Delivery.target_date).where(
                Delivery.delivery_type == "morning_digest",
                Delivery.telegram_chat_id == user.telegram_chat_id,
                Delivery.status == "sent",
                Delivery.target_date.in_(candidate_dates),
            )
            sent_dates = set((await session.execute(sent_stmt)).scalars().all())
            for cand in candidate_dates:
                if cand not in sent_dates:
                    return cand
            return None

    async def _resolve_evening_target_date(self, explicit_date: date | None) -> date:
        if explicit_date is not None:
            return explicit_date

        today_ist = datetime.now(self._settings.zoneinfo).date()
        cutoff = today_ist - timedelta(days=self._settings.ingest_default_lookback_days)
        async with self._session_factory() as session:
            stmt = (
                select(Quiz.target_date)
                .where(
                    Quiz.status.in_(("ready", "verified")),
                    Quiz.target_date >= cutoff,
                )
                .order_by(Quiz.target_date.desc())
            )
            quiz_dates = list((await session.execute(stmt)).scalars().all())
            if not quiz_dates:
                return today_ist

            user = await TelegramUserRepository(session).get_active_user()
            if user is None:
                return quiz_dates[0]

            sent_stmt = select(Delivery.target_date).where(
                Delivery.delivery_type == "evening_quiz",
                Delivery.telegram_chat_id == user.telegram_chat_id,
                Delivery.status == "sent",
                Delivery.target_date.in_(quiz_dates),
            )
            sent_dates = set((await session.execute(sent_stmt)).scalars().all())
            for cand in quiz_dates:
                if cand not in sent_dates:
                    return cand
            return today_ist

    async def _run_classify(self, *, target_date: date, force: bool) -> Any:
        router = ModelRouter.from_settings(self._settings)
        taxonomy = TopicTaxonomyRegistry.from_yaml(self._settings.taxonomy_config_path)
        async with self._session_factory() as session:
            llm_client = OpenRouterClient(
                settings=self._settings,
                router=router,
                usage_recorder=LLMUsageRepository(session).record_usage,
            )
            pipeline = TopicPipeline(
                session=session,
                classifier=ArticleClassifier(llm_client=llm_client, taxonomy=taxonomy),
                consolidator=TopicConsolidator(llm_client=llm_client, taxonomy=taxonomy),
            )
            return await pipeline.run(target_date=target_date, force=force)

    async def _run_notes_and_pdf(self, *, target_date: date, force: bool) -> Any:
        router = ModelRouter.from_settings(self._settings)
        async with self._session_factory() as session:
            digest_repo = DailyDigestRepository(session)
            digest = await digest_repo.get_by_date(target_date)
            topics = await TopicRepository(session).list_by_date(target_date)
            notes = await StudyNoteRepository(session).list_current_for_date(target_date)

            all_notes_ready = bool(topics) and all(t.id in notes for t in topics)
            html_exists = (
                digest is not None
                and bool(digest.html_path)
                and self._doc_storage.resolve_relative(digest.html_path).is_file()
            )
            pdf_only_resume = (
                not force
                and digest is not None
                and digest.status == "html_ready"
                and html_exists
                and all_notes_ready
            )

            llm_client = OpenRouterClient(
                settings=self._settings,
                router=router,
                usage_recorder=LLMUsageRepository(session).record_usage,
            )
            verify_enabled = self._settings.verify_notes_enabled and not pdf_only_resume
            validator = NotesValidator(
                llm_client=llm_client if verify_enabled else None,
                verify_enabled=verify_enabled,
            )
            pipeline = NotesPipeline(
                session=session,
                generator=StudyNotesGenerator(llm_client=llm_client, validator=validator),
                digest_builder=DailyDigestBuilder(brand_name="Current Affairs Brief"),
                storage=self._doc_storage,
            )
            if pdf_only_resume:
                logger.info(
                    "resuming_pdf_only_from_stored_html", target_date=target_date.isoformat()
                )
                return await pipeline.render_pdf_from_stored_html(target_date=target_date)
            return await pipeline.run(target_date=target_date, force=force, render_pdf=True)

    async def _run_quiz(self, *, target_date: date, force: bool) -> Any:
        router = ModelRouter.from_settings(self._settings)
        async with self._session_factory() as session:
            llm_client = OpenRouterClient(
                settings=self._settings,
                router=router,
                usage_recorder=LLMUsageRepository(session).record_usage,
            )
            verify_enabled = self._settings.verify_quiz_enabled
            verifier = QuizAnswerVerifier(
                llm_client=llm_client if verify_enabled else None,
                verify_enabled=verify_enabled,
            )
            pipeline = QuizPipeline(
                session=session,
                generator=QuizGenerator(llm_client=llm_client, verifier=verifier),
                default_target_count=self._settings.quiz_target_count,
                min_questions=self._settings.quiz_min_questions,
            )
            return await pipeline.run(target_date=target_date, force=force)

    async def _deliver_morning(self, *, target_date: date, force: bool) -> DeliveryOutcome:
        async with self._telegram_bot_ctx() as bot:
            if bot is None:
                return DeliveryOutcome(
                    delivery_type="morning_digest",
                    target_date=target_date,
                    status="skipped_no_user",
                    error_message="TELEGRAM_BOT_TOKEN not configured.",
                )
            return await self._build_delivery_service(bot).send_morning_digest(
                target_date=target_date, force=force
            )

    async def _deliver_evening(self, *, target_date: date, force: bool) -> DeliveryOutcome:
        async with self._telegram_bot_ctx() as bot:
            if bot is None:
                return DeliveryOutcome(
                    delivery_type="evening_quiz",
                    target_date=target_date,
                    status="skipped_no_user",
                    error_message="TELEGRAM_BOT_TOKEN not configured.",
                )
            return await self._build_delivery_service(bot).send_evening_quiz(
                target_date=target_date, force=force
            )

    async def run_morning_cycle(
        self,
        *,
        target_date: date | None = None,
        deliver: bool = True,
        force: bool = False,
    ) -> MorningCycleResult:
        """Execute ingest -> classify -> notes/PDF -> quiz -> morning Telegram delivery."""
        async with self._acquire_cycle_lock() as acquired:
            if not acquired:
                logger.info("morning_cycle_skipped_locked")
                return MorningCycleResult(target_date=target_date, status="locked")

            stages: list[StageOutcome] = []
            had_partial_failure = False
            max_att = self._settings.scheduler_stage_max_attempts
            backoff = self._settings.scheduler_retry_backoff_seconds
            alert_date = target_date or datetime.now(self._settings.zoneinfo).date()

            # 1. Ingestion
            try:
                stored, tries = await run_with_transient_retry(
                    lambda: self._run_ingest(target_date=target_date, force=force),
                    stage_name="ingest",
                    max_attempts=max_att,
                    backoff_seconds=backoff,
                )
                stages.append(
                    StageOutcome(
                        stage="ingest",
                        status="completed",
                        attempts=tries,
                        detail=f"stored_articles={stored}",
                    )
                )
            except Exception as exc:
                safe_err = redact_string(str(exc))[:500]
                logger.error("morning_cycle_ingest_failed", error=safe_err)
                stages.append(StageOutcome(stage="ingest", status="failed", detail=safe_err))
                if deliver:
                    await self._send_alert_safely(alert_date, "ingest", safe_err)
                return MorningCycleResult(
                    target_date=target_date,
                    status="failed",
                    stages=stages,
                    error_message=safe_err,
                )

            # Resolve target IST date (newest unsent extracted date when target_date is None)
            resolved_date = await self._resolve_morning_target_date(target_date)
            if resolved_date is None:
                stages.append(
                    StageOutcome(
                        stage="resolve_date",
                        status="skipped",
                        detail="No unsent extracted articles in lookback window",
                    )
                )
                logger.info("morning_cycle_no_content")
                return MorningCycleResult(status="no_content", stages=stages)

            # 2. Classification & consolidation
            try:
                cls_res, tries = await run_with_transient_retry(
                    lambda: self._run_classify(target_date=resolved_date, force=force),
                    stage_name="classify",
                    max_attempts=max_att,
                    backoff_seconds=backoff,
                )
                if cls_res.articles_found == 0:
                    stages.append(
                        StageOutcome(
                            stage="classify",
                            status="skipped",
                            attempts=tries,
                            detail="0 extracted articles",
                        )
                    )
                    return MorningCycleResult(
                        target_date=resolved_date, status="no_content", stages=stages
                    )
                stages.append(
                    StageOutcome(
                        stage="classify",
                        status="completed",
                        attempts=tries,
                        detail=(
                            f"topics={cls_res.topics_created} cached={cls_res.skipped_unchanged}"
                        ),
                    )
                )
            except Exception as exc:
                safe_err = redact_string(str(exc))[:500]
                logger.error(
                    "morning_cycle_classify_failed",
                    target_date=resolved_date.isoformat(),
                    error=safe_err,
                )
                stages.append(StageOutcome(stage="classify", status="failed", detail=safe_err))
                if deliver:
                    await self._send_alert_safely(resolved_date, "classify", safe_err)
                return MorningCycleResult(
                    target_date=resolved_date,
                    status="failed",
                    stages=stages,
                    error_message=safe_err,
                )

            # 3. Study notes & PDF (graceful HTML fallback if PDF fails)
            try:
                notes_res, tries = await run_with_transient_retry(
                    lambda: self._run_notes_and_pdf(target_date=resolved_date, force=force),
                    stage_name="generate_notes_pdf",
                    max_attempts=max_att,
                    backoff_seconds=backoff,
                )
                if notes_res.error_message:
                    had_partial_failure = True
                    stages.append(
                        StageOutcome(
                            stage="generate_pdf",
                            status="partial",
                            attempts=tries,
                            detail=notes_res.error_message[:300],
                        )
                    )
                    if deliver:
                        await self._send_alert_safely(
                            resolved_date, "generate_pdf", notes_res.error_message
                        )
                else:
                    stages.append(
                        StageOutcome(
                            stage="generate_notes_pdf",
                            status="completed",
                            attempts=tries,
                            detail=(
                                f"status={notes_res.digest_status} "
                                f"cached={notes_res.notes_reused_cache}"
                            ),
                        )
                    )
            except Exception as exc:
                safe_err = redact_string(str(exc))[:500]
                logger.error(
                    "morning_cycle_notes_failed",
                    target_date=resolved_date.isoformat(),
                    error=safe_err,
                )
                stages.append(
                    StageOutcome(stage="generate_notes_pdf", status="failed", detail=safe_err)
                )
                if deliver:
                    await self._send_alert_safely(resolved_date, "generate_notes", safe_err)
                return MorningCycleResult(
                    target_date=resolved_date,
                    status="failed",
                    stages=stages,
                    error_message=safe_err,
                )

            # 4. Advance daily quiz generation (failure does not block morning PDF delivery)
            try:
                quiz_res, tries = await run_with_transient_retry(
                    lambda: self._run_quiz(target_date=resolved_date, force=force),
                    stage_name="generate_quiz",
                    max_attempts=max_att,
                    backoff_seconds=backoff,
                )
                if quiz_res.quiz_status == "failed":
                    had_partial_failure = True
                    msg = quiz_res.error_message or "Quiz generation returned failed status"
                    stages.append(
                        StageOutcome(
                            stage="generate_quiz", status="failed", attempts=tries, detail=msg
                        )
                    )
                    if deliver:
                        await self._send_alert_safely(resolved_date, "generate_quiz", msg)
                else:
                    stages.append(
                        StageOutcome(
                            stage="generate_quiz",
                            status="completed",
                            attempts=tries,
                            detail=(
                                f"status={quiz_res.quiz_status} "
                                f"verified={quiz_res.verified_count} "
                                f"cached={quiz_res.reused_cache}"
                            ),
                        )
                    )
            except Exception as exc:
                had_partial_failure = True
                safe_err = redact_string(str(exc))[:500]
                logger.error(
                    "morning_cycle_quiz_failed",
                    target_date=resolved_date.isoformat(),
                    error=safe_err,
                )
                stages.append(StageOutcome(stage="generate_quiz", status="failed", detail=safe_err))
                if deliver:
                    await self._send_alert_safely(resolved_date, "generate_quiz", safe_err)

            # 5. Morning Telegram delivery
            delivery_status: str | None = None
            if deliver:
                outcome = await self._deliver_morning(target_date=resolved_date, force=force)
                delivery_status = outcome.status
                if outcome.status in ("sent", "skipped_duplicate"):
                    stages.append(
                        StageOutcome(
                            stage="deliver_morning",
                            status="completed",
                            detail=outcome.status,
                        )
                    )
                else:
                    had_partial_failure = True
                    detail = outcome.error_message or outcome.status
                    stages.append(
                        StageOutcome(stage="deliver_morning", status="failed", detail=detail)
                    )
                    if outcome.status == "failed":
                        await self._send_alert_safely(resolved_date, "deliver_morning", detail)
            else:
                stages.append(
                    StageOutcome(stage="deliver_morning", status="skipped", detail="no-deliver")
                )

            final_status = "partial" if had_partial_failure else "completed"
            result = MorningCycleResult(
                target_date=resolved_date,
                status=final_status,
                stages=stages,
                delivery_status=delivery_status,
            )
            logger.info("morning_cycle_finished", **result.model_dump(mode="json"))
            return result

    async def run_evening_cycle(
        self,
        *,
        target_date: date | None = None,
        force: bool = False,
    ) -> EveningCycleResult:
        """Deliver the pre-generated evening quiz (strictly zero LLM calls)."""
        resolved_date = await self._resolve_evening_target_date(target_date)
        async with self._acquire_cycle_lock() as acquired:
            if not acquired:
                logger.info("evening_cycle_skipped_locked", target_date=resolved_date.isoformat())
                return EveningCycleResult(target_date=resolved_date, status="locked")

            outcome = await self._deliver_evening(target_date=resolved_date, force=force)
            if outcome.status in ("sent", "skipped_duplicate", "skipped_already_completed"):
                return EveningCycleResult(
                    target_date=resolved_date,
                    status=outcome.status,
                    delivery_status=outcome.status,
                )

            err = outcome.error_message or outcome.status
            await self._send_alert_safely(resolved_date, "deliver_evening", err)
            return EveningCycleResult(
                target_date=resolved_date,
                status="failed",
                delivery_status=outcome.status,
                error_message=err,
            )
