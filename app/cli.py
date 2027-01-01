"""Development CLI for local foundation and ingestion operations."""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date, datetime, timedelta

from app.config import get_settings
from app.database.repositories.delivery_repo import DeliveryRepository
from app.database.repositories.documents_repo import DailyDigestRepository, StudyNoteRepository
from app.database.repositories.ingestion_repo import ArticleRepository
from app.database.repositories.processing_repo import LLMUsageRepository, TopicRepository
from app.database.repositories.quiz_repo import QuizRepository, TelegramUserRepository
from app.database.repositories.system_repo import ProcessingJobRepository
from app.database.session import (
    create_engine_from_settings,
    create_session_factory,
    verify_database_connection,
)
from app.documents.generator import DailyDigestBuilder, StudyNotesGenerator
from app.documents.pipeline import NotesPipeline
from app.documents.storage import DocumentStorage
from app.documents.validator import NotesValidator
from app.ingestion.adapters import get_adapter
from app.ingestion.fetchers.http_fetcher import HttpFetcher
from app.ingestion.pipeline import IngestionPipeline
from app.ingestion.schemas import load_sources_config
from app.ingestion.storage import IngestionStorage
from app.llm.client import OpenRouterClient
from app.llm.model_router import ModelRouter
from app.logging import configure_logging, get_logger
from app.processing.classification import ArticleClassifier
from app.processing.consolidation import TopicConsolidator, TopicPipeline
from app.processing.taxonomy import TopicTaxonomyRegistry
from app.quizzes.evaluator import OPTION_LABELS, QuizSessionService, format_question_prompt
from app.quizzes.generator import QuizGenerator
from app.quizzes.pipeline import QuizOverwriteBlockedError, QuizPipeline
from app.quizzes.revision import RevisionService
from app.quizzes.validator import QuizAnswerVerifier
from app.scheduler.scheduler import compute_morning_run_time, run_scheduler_only
from app.services.daily_pipeline import DailyPipelineService
from app.services.maintenance import (
    cleanup_old_raw_html,
    compute_storage_stats,
    format_bytes,
)
from app.telegram.bot import _require_bot_token, run_bot_and_scheduler, run_bot_polling
from app.telegram.delivery import TelegramDeliveryService


async def _check_db() -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    logger = get_logger(__name__)

    engine = create_engine_from_settings(settings)
    try:
        connected = await verify_database_connection(engine)
    finally:
        await engine.dispose()

    if connected:
        logger.info(
            "database_connection_ok",
            target=settings.redacted_database_target(),
        )
        return 0

    logger.error(
        "database_connection_failed",
        target=settings.redacted_database_target(),
    )
    return 1


def _init_storage() -> int:
    settings = get_settings()
    settings.ensure_storage_dirs()
    print(f"Storage directories ready under: {settings.storage_dir}")
    return 0


async def _run_ingest(
    *,
    source_slug: str,
    target_date: date | None,
    lookback_days: int | None,
    use_sitemap: bool,
    dry_run: bool,
    force: bool,
) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    sources = load_sources_config(settings.sources_config_path)
    source_cfg = sources.get(source_slug)
    if source_cfg is None:
        print(f"Unknown source slug: {source_slug!r}", file=sys.stderr)
        return 2

    fetcher = HttpFetcher(
        allowed_hosts=set(source_cfg.allowed_hosts),
        timeout_seconds=settings.http_timeout_seconds,
        max_response_bytes=settings.http_max_response_bytes,
        user_agent=settings.ingest_user_agent,
        request_delay_seconds=source_cfg.request_delay_seconds,
    )
    adapter = get_adapter(source_cfg.adapter_name, source_cfg, fetcher)
    storage = IngestionStorage(settings.storage_dir)

    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            pipeline = IngestionPipeline(
                session=session,
                settings=settings,
                source_config=source_cfg,
                adapter=adapter,
                storage=storage,
            )
            result = await pipeline.run(
                target_date=target_date,
                lookback_days=lookback_days,
                use_sitemap=use_sitemap,
                dry_run=dry_run,
                force=force,
            )
            print(result.model_dump_json(indent=2))
            return 0 if result.failed_pages == 0 else 1
    finally:
        await engine.dispose()


async def _list_articles(target_date: date) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            repo = ArticleRepository(session)
            articles = await repo.list_by_date(target_date)
            print(f"Articles for {target_date.isoformat()}: {len(articles)}")
            for art in articles:
                print(f"  [{art.id}] ({art.extraction_status}) {art.title} -> {art.canonical_url}")
        return 0
    finally:
        await engine.dispose()


async def _run_classify(*, target_date: date, force: bool, dry_run: bool) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    router = ModelRouter.from_settings(settings)
    taxonomy = TopicTaxonomyRegistry.from_yaml(settings.taxonomy_config_path)

    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            usage_repo = LLMUsageRepository(session)
            llm_client = OpenRouterClient(
                settings=settings,
                router=router,
                usage_recorder=usage_repo.record_usage,
            )
            classifier = ArticleClassifier(llm_client=llm_client, taxonomy=taxonomy)
            consolidator = TopicConsolidator(llm_client=llm_client, taxonomy=taxonomy)
            pipeline = TopicPipeline(
                session=session,
                classifier=classifier,
                consolidator=consolidator,
            )
            result = await pipeline.run(target_date=target_date, force=force, dry_run=dry_run)
            print(result.model_dump_json(indent=2))
            return 0
    finally:
        await engine.dispose()


async def _list_topics(target_date: date) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            repo = TopicRepository(session)
            topics = await repo.list_by_date(target_date)
            print(f"Consolidated topics for {target_date.isoformat()}: {len(topics)}")
            for topic in topics:
                tags = ", ".join(topic.topic_tags)
                print(f"\n[{topic.display_order}] {topic.category} | {topic.title} ({tags})")
                if topic.summary:
                    print(f"    Summary: {topic.summary}")
                for link in topic.article_links:
                    marker = "*" if link.is_primary else "-"
                    print(f"    {marker} Article #{link.article_id}: {link.article.title}")
        return 0
    finally:
        await engine.dispose()


async def _llm_usage(target_date: date | None, days: int | None) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    since_date: date | None = None
    if target_date is None and days is not None:
        today_ist = datetime.now(settings.zoneinfo).date()
        since_date = today_ist - timedelta(days=max(days - 1, 0))

    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            repo = LLMUsageRepository(session)
            rows = await repo.summarize_usage(target_date=target_date, since_date=since_date)
            if target_date is not None:
                scope = target_date.isoformat()
            elif since_date is not None:
                scope = f"last {days} day(s), since {since_date.isoformat()}"
            else:
                scope = "ALL DATES"
            print(f"LLM usage summary ({scope}):")
            if not rows:
                print("  No LLM usage logged yet.")
                return 0
            tot_calls = 0
            tot_ok = 0
            tot_in = 0
            tot_out = 0
            tot_usd = 0.0
            for r in rows:
                tot_calls += r.total_calls
                tot_ok += r.successful_calls
                tot_in += r.input_tokens
                tot_out += r.output_tokens
                tot_usd += float(r.estimated_cost_usd)
                print(
                    f"  {r.task_type:20s} | {r.model_name:32s} | {r.prompt_version:21s} | "
                    f"calls={r.successful_calls}/{r.total_calls} | "
                    f"in={r.input_tokens} out={r.output_tokens} | "
                    f"usd=${r.estimated_cost_usd:.6f}"
                )
            print("-" * 124)
            print(
                f"  {'TOTAL':20s} | {'':32s} | {'':21s} | "
                f"calls={tot_ok}/{tot_calls} | "
                f"in={tot_in} out={tot_out} | "
                f"usd=${tot_usd:.6f}"
            )
        return 0
    finally:
        await engine.dispose()


async def _run_generate_notes(
    *,
    target_date: date,
    force: bool,
    render_pdf: bool,
    verify: bool,
) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    router = ModelRouter.from_settings(settings)
    storage = DocumentStorage(settings.storage_dir)

    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            usage_repo = LLMUsageRepository(session)
            llm_client = OpenRouterClient(
                settings=settings,
                router=router,
                usage_recorder=usage_repo.record_usage,
            )
            verify_enabled = verify and settings.verify_notes_enabled
            validator = NotesValidator(
                llm_client=llm_client if verify_enabled else None,
                verify_enabled=verify_enabled,
            )
            generator = StudyNotesGenerator(llm_client=llm_client, validator=validator)
            digest_builder = DailyDigestBuilder(brand_name="Current Affairs Brief")
            pipeline = NotesPipeline(
                session=session,
                generator=generator,
                digest_builder=digest_builder,
                storage=storage,
            )
            result = await pipeline.run(
                target_date=target_date,
                force=force,
                render_pdf=render_pdf,
            )
            print(result.model_dump_json(indent=2))
            return 0 if result.error_message is None else 1
    finally:
        await engine.dispose()


async def _run_render_pdf(*, target_date: date) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    storage = DocumentStorage(settings.storage_dir)

    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            # No LLM calls are executed by render_pdf_from_stored_html
            dummy_validator = NotesValidator(llm_client=None, verify_enabled=False)
            dummy_client = OpenRouterClient(
                settings=settings, router=ModelRouter.from_settings(settings)
            )
            pipeline = NotesPipeline(
                session=session,
                generator=StudyNotesGenerator(llm_client=dummy_client, validator=dummy_validator),
                digest_builder=DailyDigestBuilder(brand_name="Current Affairs Brief"),
                storage=storage,
            )
            result = await pipeline.render_pdf_from_stored_html(target_date=target_date)
            print(result.model_dump_json(indent=2))
            return 0 if result.error_message is None else 1
    finally:
        await engine.dispose()


async def _digest_info(*, target_date: date) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            digest_repo = DailyDigestRepository(session)
            note_repo = StudyNoteRepository(session)
            digest = await digest_repo.get_by_date(target_date)
            if digest is None:
                print(f"No digest found for {target_date.isoformat()}")
                return 0
            print(f"Digest for {target_date.isoformat()} (v{digest.version})")
            print(f"  Status:   {digest.status}")
            print(f"  Topics:   {digest.topic_count} | Articles: {digest.article_count}")
            print(f"  HTML:     {digest.html_path}")
            print(f"  PDF:      {digest.pdf_path}")
            if digest.pdf_sha256:
                print(f"  SHA-256:  {digest.pdf_sha256}")
            if digest.error_message:
                print(f"  Error:    {digest.error_message}")
            notes = await note_repo.list_current_for_date(target_date)
            for item in digest.topic_index_json:
                tid = item.get("topic_id")
                note = notes.get(tid) if isinstance(tid, int) else None
                status = note.validation_status if note else item.get("validation_status", "?")
                ver = note.version if note else item.get("note_version", "?")
                print(f"  - [{item.get('category')}] {item.get('title')} (v{ver}, {status})")
        return 0
    finally:
        await engine.dispose()


def _parse_option_choice(raw: str) -> int | None:
    cleaned = raw.strip().upper()
    mapping = {"A": 0, "B": 1, "C": 2, "D": 3, "1": 0, "2": 1, "3": 2, "4": 3}
    return mapping.get(cleaned)


async def _run_generate_quiz(
    *,
    target_date: date,
    target_count: int | None,
    force: bool,
    discard_attempts: bool,
    verify: bool,
) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    router = ModelRouter.from_settings(settings)

    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            usage_repo = LLMUsageRepository(session)
            llm_client = OpenRouterClient(
                settings=settings,
                router=router,
                usage_recorder=usage_repo.record_usage,
            )
            verify_enabled = verify and settings.verify_quiz_enabled
            verifier = QuizAnswerVerifier(
                llm_client=llm_client if verify_enabled else None,
                verify_enabled=verify_enabled,
            )
            generator = QuizGenerator(llm_client=llm_client, verifier=verifier)
            pipeline = QuizPipeline(
                session=session,
                generator=generator,
                default_target_count=settings.quiz_target_count,
                min_questions=settings.quiz_min_questions,
            )
            try:
                result = await pipeline.run(
                    target_date=target_date,
                    target_count=target_count,
                    force=force,
                    discard_attempts=discard_attempts,
                )
            except QuizOverwriteBlockedError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(result.model_dump_json(indent=2))
            return 0 if result.quiz_status in ("ready", "verified", "generated") else 1
    finally:
        await engine.dispose()


async def _quiz_info(*, target_date: date, show_answers: bool) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            repo = QuizRepository(session)
            quiz = await repo.get_by_date(target_date, include_questions=True)
            if quiz is None:
                print(f"No quiz found for {target_date.isoformat()}")
                return 0
            print(f"{quiz.title} (id={quiz.id})")
            print(f"  Status:    {quiz.status}")
            print(f"  Questions: {quiz.question_count} | Prompt: {quiz.prompt_version}")
            if quiz.error_message:
                print(f"  Note:      {quiz.error_message}")
            type_counts: dict[str, int] = {}
            diff_counts: dict[str, int] = {}
            for q in quiz.questions:
                type_counts[q.question_type] = type_counts.get(q.question_type, 0) + 1
                diff_counts[q.difficulty] = diff_counts.get(q.difficulty, 0) + 1
            print(f"  Types:     {dict(sorted(type_counts.items()))}")
            print(f"  Diff:      {dict(sorted(diff_counts.items()))}")
            for q in quiz.questions:
                print(
                    f"\n  Q{q.question_order}. [{q.question_type} | {q.difficulty} | "
                    f"{q.verification_status}] {q.question_text}"
                )
                if show_answers:
                    ans = OPTION_LABELS[q.correct_option_index]
                    print(f"      Answer: {ans}) {q.options_json[q.correct_option_index]}")
                    print(f"      Verify: {q.verification_notes}")
        return 0
    finally:
        await engine.dispose()


async def _take_quiz(*, target_date: date, force_new: bool) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            user_repo = TelegramUserRepository(session)
            user = await user_repo.get_or_create_local_cli_user()
            svc = QuizSessionService(session)
            try:
                attempt, resumed = await svc.start_or_resume_attempt(
                    target_date=target_date,
                    user_id=user.id,
                    force_new=force_new,
                )
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 1

            if resumed:
                print(
                    f"Resuming attempt #{attempt.attempt_number} for {target_date.isoformat()} "
                    f"({attempt.correct_count} correct so far)."
                )
            else:
                print(
                    f"Starting attempt #{attempt.attempt_number} for {target_date.isoformat()} "
                    f"({attempt.total_questions} questions). Enter A-D (or 1-4), or 'q' to quit."
                )

            while True:
                question, pos, total = await svc.get_next_question(attempt)
                if question is None:
                    break
                print("\n" + "=" * 72)
                print(format_question_prompt(question, number=pos, total=total))
                print("=" * 72)
                while True:
                    try:
                        raw = input("Your answer (A-D / 1-4, or q to pause): ")
                    except (EOFError, KeyboardInterrupt):
                        print("\nPaused. Progress is saved; re-run `take-quiz` to resume.")
                        return 0
                    if raw.strip().lower() in ("q", "quit", "exit"):
                        print("Paused. Progress is saved; re-run `take-quiz` to resume.")
                        return 0
                    choice = _parse_option_choice(raw)
                    if choice is not None:
                        break
                    print("Please enter A, B, C, D (or 1-4), or q to pause.")

                res = await svc.submit_answer(
                    attempt_id=attempt.id,
                    question_id=question.id,
                    selected_option_index=choice,
                )
                ans_label = OPTION_LABELS[res.correct_option_index]
                if res.is_correct:
                    print(f"\nCorrect! ({ans_label}) {res.correct_option_text}")
                else:
                    print(f"\nIncorrect. Correct answer: {ans_label}) {res.correct_option_text}")
                    if res.distractor_explanation:
                        print(f"Why your choice was wrong: {res.distractor_explanation}")
                print(f"Explanation: {res.explanation}")
                for ev in question.source_evidence_json:
                    title = ev.get("title") or f"Article #{ev.get('article_id')}"
                    url = ev.get("url") or ""
                    print(f"Source: {title} {url}".strip())

                if res.attempt_completed:
                    print(
                        f"\nQuiz complete! Final score: {res.correct_count}/{res.total_questions} "
                        f"({res.percentage:.1f}%). Run `quiz-review --date "
                        f"{target_date.isoformat()}` to review mistakes."
                    )
                    return 0
        return 0
    finally:
        await engine.dispose()


async def _quiz_score(*, target_date: date | None) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            user = await TelegramUserRepository(session).get_or_create_local_cli_user()
            summary = await RevisionService(session).get_attempt_summary(
                user_id=user.id, target_date=target_date
            )
            if summary is None:
                print("No quiz attempts found.")
                return 0
            print(
                f"Quiz {summary.target_date.isoformat()} — Attempt #{summary.attempt_number} "
                f"[{summary.status}]"
            )
            print(
                f"  Score: {summary.correct_count}/{summary.total_questions} "
                f"({summary.percentage:.1f}%) | Answered: {summary.answered_count}"
            )
            if summary.accuracy_by_type:
                print(f"  By type:       {summary.accuracy_by_type}")
            if summary.accuracy_by_difficulty:
                print(f"  By difficulty: {summary.accuracy_by_difficulty}")
        return 0
    finally:
        await engine.dispose()


async def _quiz_review(*, target_date: date | None) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            user = await TelegramUserRepository(session).get_or_create_local_cli_user()
            items = await RevisionService(session).get_incorrect_review(
                user_id=user.id, target_date=target_date
            )
            if not items:
                print("No incorrect answers found to review.")
                return 0
            print(f"Incorrect answers to review: {len(items)}")
            for item in items:
                print(
                    f"\n[{item.target_date.isoformat()} #{item.attempt_number} | "
                    f"Q{item.question_order} | {item.question_type}] {item.question_text}"
                )
                print(
                    f"  Your choice: {item.selected_option_label}) "
                    f"{item.options_json[item.selected_option_index]}"
                )
                print(
                    f"  Correct:     {item.correct_option_label}) "
                    f"{item.options_json[item.correct_option_index]}"
                )
                if item.distractor_explanation:
                    print(f"  Note:        {item.distractor_explanation}")
                print(f"  Explanation: {item.explanation}")
                for ev in item.source_evidence:
                    title = ev.get("title") or f"Article #{ev.get('article_id')}"
                    url = ev.get("url") or ""
                    print(f"  Source:      {title} {url}".strip())
        return 0
    finally:
        await engine.dispose()


async def _quiz_history(*, limit: int) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            user = await TelegramUserRepository(session).get_or_create_local_cli_user()
            attempts = await RevisionService(session).list_history(user_id=user.id, limit=limit)
            if not attempts:
                print("No quiz history found.")
                return 0
            print(f"Quiz attempt history ({len(attempts)}):")
            for att in attempts:
                pct = (
                    (att.correct_count / att.total_questions * 100.0)
                    if att.total_questions
                    else 0.0
                )
                print(
                    f"  {att.quiz.target_date.isoformat()} | #{att.attempt_number:<2} | "
                    f"{att.status:11s} | {att.correct_count}/{att.total_questions} ({pct:5.1f}%)"
                )
        return 0
    finally:
        await engine.dispose()


def _run_bot() -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    run_bot_polling(settings)
    return 0


async def _send_morning(*, target_date: date, force: bool) -> int:
    from telegram import Bot

    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    token = _require_bot_token(settings)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with Bot(token=token) as bot:
            svc = TelegramDeliveryService(
                bot=bot,
                session_factory=session_factory,
                storage=DocumentStorage(settings.storage_dir),
            )
            outcome = await svc.send_morning_digest(target_date=target_date, force=force)
        print(outcome)
        return 0 if outcome.status in ("sent", "skipped_duplicate") else 1
    finally:
        await engine.dispose()


async def _send_evening(*, target_date: date, force: bool) -> int:
    from telegram import Bot

    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    token = _require_bot_token(settings)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with Bot(token=token) as bot:
            svc = TelegramDeliveryService(
                bot=bot,
                session_factory=session_factory,
                storage=DocumentStorage(settings.storage_dir),
            )
            outcome = await svc.send_evening_quiz(target_date=target_date, force=force)
        print(outcome)
        return (
            0 if outcome.status in ("sent", "skipped_duplicate", "skipped_already_completed") else 1
        )
    finally:
        await engine.dispose()


async def _telegram_status() -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            user = await TelegramUserRepository(session).get_active_user()
            if user is None:
                print("Registered active Telegram user: none (run `run-bot` and send /start)")
            else:
                print(
                    f"Registered active Telegram user: chat_id={user.telegram_chat_id} "
                    f"username={user.username!r} active={user.is_active}"
                )
            deliveries = await DeliveryRepository(session).list_recent(limit=15)
            print(f"Recent deliveries ({len(deliveries)}):")
            for d in deliveries:
                print(
                    f"  {d.target_date.isoformat()} | {d.delivery_type:14s} | "
                    f"{d.status:8s} | attempts={d.attempts} | msg_id={d.telegram_message_id}"
                )
        return 0
    finally:
        await engine.dispose()


def _run_all() -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    run_bot_and_scheduler(settings)
    return 0


def _run_scheduler() -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    run_scheduler_only(settings)
    return 0


async def _run_morning_cycle(*, target_date: date | None, deliver: bool, force: bool) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        svc = DailyPipelineService(settings=settings, session_factory=session_factory)
        result = await svc.run_morning_cycle(target_date=target_date, deliver=deliver, force=force)
        print(result.model_dump_json(indent=2))
        return 0 if result.status in ("completed", "no_content", "partial") else 1
    finally:
        await engine.dispose()


async def _run_evening_cycle(*, target_date: date | None, force: bool) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        svc = DailyPipelineService(settings=settings, session_factory=session_factory)
        result = await svc.run_evening_cycle(target_date=target_date, force=force)
        print(result.model_dump_json(indent=2))
        return (
            0 if result.status in ("sent", "skipped_duplicate", "skipped_already_completed") else 1
        )
    finally:
        await engine.dispose()


async def _job_status(*, target_date: date | None, limit: int) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            repo = ProcessingJobRepository(session)
            jobs = (
                await repo.list_by_date(target_date)
                if target_date is not None
                else await repo.list_recent(limit=limit)
            )
            scope = target_date.isoformat() if target_date else f"latest {limit}"
            print(f"Processing jobs ({scope}): {len(jobs)}")
            for job in jobs:
                err = f" | err={job.error_message[:80]}" if job.error_message else ""
                print(
                    f"  {job.target_date.isoformat()} | {job.stage:16s} | "
                    f"{job.status:9s} | retries={job.retry_count}{err}"
                )
        return 0
    finally:
        await engine.dispose()


def _cleanup_storage(*, retention_days: int, apply: bool) -> int:
    from pathlib import Path

    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    stats = compute_storage_stats(settings.storage_dir, backups_dir=Path("./backups"))
    print("Storage usage:")
    for bucket in stats:
        print(
            f"  {bucket.name:12s} | {bucket.file_count:5d} files | "
            f"{format_bytes(bucket.total_bytes):>10s} | {bucket.path}"
        )

    res = cleanup_old_raw_html(
        settings.storage_dir,
        retention_days=retention_days,
        apply=apply,
    )
    mode = "DRY-RUN" if res.dry_run else "APPLIED"
    print(
        f"\nRaw HTML cleanup [{mode}] (retention={res.retention_days}d): "
        f"candidates={len(res.candidates)}, deleted={res.deleted_count}, "
        f"bytes={format_bytes(res.reclaimed_bytes)}"
    )
    for path in res.candidates[:20]:
        print(f"  - {path}")
    if len(res.candidates) > 20:
        print(f"  ... and {len(res.candidates) - 20} more")
    if res.dry_run and res.candidates:
        print("Re-run with --apply to delete the candidate files above.")
    return 0


async def _doctor() -> int:
    from pathlib import Path

    from sqlalchemy import select, text

    from app.database.models.content import DailyDigest
    from app.database.models.quiz import Quiz

    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    m_h, m_m = compute_morning_run_time(
        settings.morning_delivery_time, settings.morning_pipeline_lead_minutes
    )
    print("Current Affairs Brief — Diagnostics")
    print(f"  Env / App:        {settings.app_env} / {settings.app_name}")
    print(f"  Config file:      {settings.app_config_path}")
    print(f"  Timezone:         {settings.timezone}")
    print(
        f"  Schedule:         digest trigger={m_h:02d}:{m_m:02d} "
        f"(delivery={settings.morning_delivery_time}) | "
        f"evening={settings.evening_delivery_time} | "
        f"catch_up={settings.scheduler_catch_up_on_start}"
    )
    print(
        f"  Secrets set:      OPENROUTER_API_KEY="
        f"{'yes' if settings.openrouter_api_key else 'no'} | "
        f"TELEGRAM_BOT_TOKEN={'yes' if settings.telegram_bot_token else 'no'} | "
        f"TELEGRAM_ALLOWED_CHAT_ID="
        f"{'yes' if settings.telegram_allowed_chat_id is not None else 'no'}"
    )
    print(f"  DB target:        {settings.redacted_database_target()}")

    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        connected = await verify_database_connection(engine)
        print(f"  DB connected:     {'yes' if connected else 'NO'}")
        if not connected:
            return 1

        today_ist = datetime.now(settings.zoneinfo).date()
        since_30 = today_ist - timedelta(days=29)
        async with session_factory() as session:
            rev_res = await session.execute(text("SELECT version_num FROM alembic_version"))
            rev = rev_res.scalar_one_or_none()
            print(f"  Alembic head:     {rev or 'unknown'}")

            user = await TelegramUserRepository(session).get_active_user()
            if user is None:
                print("  Telegram user:    none registered")
            else:
                pinned = settings.telegram_allowed_chat_id == user.telegram_chat_id
                print(
                    f"  Telegram user:    registered (chat_id={user.telegram_chat_id}, "
                    f"allowlist_match={pinned})"
                )

            dig = (
                await session.execute(
                    select(DailyDigest).order_by(DailyDigest.target_date.desc()).limit(1)
                )
            ).scalar_one_or_none()
            print(
                f"  Latest digest:    {dig.target_date.isoformat()} ({dig.status}, v{dig.version})"
                if dig
                else "  Latest digest:    none"
            )

            qz = (
                await session.execute(select(Quiz).order_by(Quiz.target_date.desc()).limit(1))
            ).scalar_one_or_none()
            print(
                f"  Latest quiz:      {qz.target_date.isoformat()} "
                f"({qz.status}, {qz.question_count} questions)"
                if qz
                else "  Latest quiz:      none"
            )

            usage = await LLMUsageRepository(session).summarize_usage(since_date=since_30)
            usd_30 = sum(float(r.estimated_cost_usd) for r in usage)
            calls_30 = sum(r.total_calls for r in usage)
            print(f"  LLM last 30d:     {calls_30} calls, est. ${usd_30:.6f} USD")

        print("  Storage:")
        for bucket in compute_storage_stats(settings.storage_dir, backups_dir=Path("./backups")):
            print(
                f"    {bucket.name:12s} {bucket.file_count:5d} files  "
                f"{format_bytes(bucket.total_bytes):>10s}"
            )
        return 0
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Current Affairs Brief foundation, ingestion & classification CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check-db", help="Verify PostgreSQL connectivity")
    subparsers.add_parser("init-storage", help="Create local storage subdirectories")

    ingest_parser = subparsers.add_parser("ingest", help="Ingest daily current-affairs articles")
    ingest_parser.add_argument(
        "--source", default="insights_ias", help="Source slug from sources.yaml"
    )
    ingest_parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Target IST date (YYYY-MM-DD)"
    )
    ingest_parser.add_argument("--days", type=int, default=None, help="Lookback window in days")
    ingest_parser.add_argument("--sitemap", action="store_true", help="Discover via XML sitemap")
    ingest_parser.add_argument(
        "--dry-run", action="store_true", help="Run without writing DB or files"
    )
    ingest_parser.add_argument(
        "--force", action="store_true", help="Re-fetch and update existing pages"
    )

    list_parser = subparsers.add_parser(
        "list-articles", help="List stored articles for an IST date"
    )
    list_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )

    classify_parser = subparsers.add_parser(
        "classify", help="Classify articles and consolidate topics for an IST date"
    )
    classify_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )
    classify_parser.add_argument(
        "--force", action="store_true", help="Reclassify and reconsolidate even if cached"
    )
    classify_parser.add_argument(
        "--dry-run", action="store_true", help="Run LLM classification without writing to DB"
    )

    topics_parser = subparsers.add_parser(
        "list-topics", help="Display consolidated current-affairs topics for an IST date"
    )
    topics_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )

    usage_parser = subparsers.add_parser("llm-usage", help="Display LLM token and cost summary")
    usage_parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Optional IST date filter"
    )
    usage_parser.add_argument(
        "--days", type=int, default=None, help="Optional rolling lookback window in IST days"
    )

    notes_parser = subparsers.add_parser(
        "generate-notes", help="Generate detailed briefing notes, HTML, and PDF for an IST date"
    )
    notes_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )
    notes_parser.add_argument(
        "--force", action="store_true", help="Regenerate notes even if source hash matches"
    )
    notes_parser.add_argument(
        "--no-pdf", action="store_true", help="Skip WeasyPrint PDF conversion (HTML only)"
    )
    notes_parser.add_argument(
        "--no-verify", action="store_true", help="Skip Tier-2 LLM factual verification"
    )

    pdf_parser = subparsers.add_parser(
        "render-pdf", help="Re-render PDF from stored HTML without calling LLMs"
    )
    pdf_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )

    info_parser = subparsers.add_parser(
        "digest-info", help="Display daily digest status, paths, and note verification summary"
    )
    info_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )

    gen_quiz_parser = subparsers.add_parser(
        "generate-quiz", help="Generate and blind-verify daily MCQs for an IST date"
    )
    gen_quiz_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )
    gen_quiz_parser.add_argument(
        "--count", type=int, default=None, help="Target MCQ count (default from config)"
    )
    gen_quiz_parser.add_argument(
        "--force", action="store_true", help="Regenerate quiz even if a ready quiz already exists"
    )
    gen_quiz_parser.add_argument(
        "--discard-attempts",
        action="store_true",
        help="Allow --force to delete existing quiz attempts and responses",
    )
    gen_quiz_parser.add_argument(
        "--no-verify", action="store_true", help="Skip Tier-2 blind-solve verification"
    )

    quiz_info_parser = subparsers.add_parser(
        "quiz-info", help="Show quiz metadata, type/difficulty breakdown, and question list"
    )
    quiz_info_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )
    quiz_info_parser.add_argument(
        "--show-answers", action="store_true", help="Reveal verified answer keys (spoilers)"
    )

    take_quiz_parser = subparsers.add_parser(
        "take-quiz", help="Interactively take or resume a daily quiz in the terminal"
    )
    take_quiz_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )
    take_quiz_parser.add_argument(
        "--new", action="store_true", help="Start a fresh attempt instead of resuming"
    )

    score_parser = subparsers.add_parser(
        "quiz-score", help="Show latest quiz score and accuracy breakdown"
    )
    score_parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Optional IST date filter"
    )

    review_parser = subparsers.add_parser(
        "quiz-review", help="Review incorrectly answered questions with explanations and sources"
    )
    review_parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Optional IST date filter"
    )

    history_parser = subparsers.add_parser(
        "quiz-history", help="Display past quiz attempts across dates"
    )
    history_parser.add_argument("--limit", type=int, default=20, help="Maximum attempts to display")

    subparsers.add_parser("run-bot", help="Start the Telegram bot in long-polling mode")

    morning_parser = subparsers.add_parser(
        "send-morning", help="Send the morning PDF briefing via Telegram"
    )
    morning_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )
    morning_parser.add_argument(
        "--force", action="store_true", help="Resend even if already marked sent"
    )

    evening_parser = subparsers.add_parser(
        "send-evening", help="Send the evening interactive quiz via Telegram"
    )
    evening_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )
    evening_parser.add_argument(
        "--force", action="store_true", help="Resend even if already marked sent"
    )

    subparsers.add_parser(
        "telegram-status", help="Show active Telegram registration and recent deliveries"
    )

    subparsers.add_parser(
        "run-all", help="Run Telegram bot polling and APScheduler cron jobs together"
    )
    subparsers.add_parser("run-scheduler", help="Run APScheduler cron jobs without bot polling")

    morning_cycle_parser = subparsers.add_parser(
        "run-morning",
        help="Run the full morning/noon pipeline cycle (ingest -> notes/PDF -> quiz -> deliver)",
    )
    morning_cycle_parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Optional IST date (YYYY-MM-DD)"
    )
    morning_cycle_parser.add_argument(
        "--no-deliver", action="store_true", help="Skip Telegram delivery and failure alerts"
    )
    morning_cycle_parser.add_argument(
        "--force", action="store_true", help="Force re-run cached stages"
    )

    evening_cycle_parser = subparsers.add_parser(
        "run-evening", help="Run the evening zero-LLM quiz delivery cycle"
    )
    evening_cycle_parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Optional IST date (YYYY-MM-DD)"
    )
    evening_cycle_parser.add_argument(
        "--force", action="store_true", help="Resend even if already marked sent"
    )

    job_status_parser = subparsers.add_parser(
        "job-status", help="Display processing_jobs stage execution history"
    )
    job_status_parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Optional IST date filter"
    )
    job_status_parser.add_argument("--limit", type=int, default=30, help="Max rows without --date")

    cleanup_parser = subparsers.add_parser(
        "cleanup-storage",
        help="Inspect storage usage and prune old raw HTML snapshots (dry-run by default)",
    )
    cleanup_parser.add_argument(
        "--raw-retention-days",
        type=int,
        default=30,
        help="Delete storage/raw files older than N days (default: 30)",
    )
    cleanup_parser.add_argument(
        "--apply", action="store_true", help="Actually delete candidate files (default is dry-run)"
    )

    subparsers.add_parser("doctor", help="Run secret-safe system health and readiness diagnostics")

    args = parser.parse_args(argv)
    if args.command == "check-db":
        return asyncio.run(_check_db())
    if args.command == "init-storage":
        return _init_storage()
    if args.command == "ingest":
        return asyncio.run(
            _run_ingest(
                source_slug=args.source,
                target_date=args.date,
                lookback_days=args.days,
                use_sitemap=args.sitemap,
                dry_run=args.dry_run,
                force=args.force,
            )
        )
    if args.command == "list-articles":
        return asyncio.run(_list_articles(args.date))
    if args.command == "classify":
        return asyncio.run(
            _run_classify(target_date=args.date, force=args.force, dry_run=args.dry_run)
        )
    if args.command == "list-topics":
        return asyncio.run(_list_topics(args.date))
    if args.command == "llm-usage":
        return asyncio.run(_llm_usage(args.date, args.days))
    if args.command == "generate-notes":
        return asyncio.run(
            _run_generate_notes(
                target_date=args.date,
                force=args.force,
                render_pdf=not args.no_pdf,
                verify=not args.no_verify,
            )
        )
    if args.command == "render-pdf":
        return asyncio.run(_run_render_pdf(target_date=args.date))
    if args.command == "digest-info":
        return asyncio.run(_digest_info(target_date=args.date))
    if args.command == "generate-quiz":
        return asyncio.run(
            _run_generate_quiz(
                target_date=args.date,
                target_count=args.count,
                force=args.force,
                discard_attempts=args.discard_attempts,
                verify=not args.no_verify,
            )
        )
    if args.command == "quiz-info":
        return asyncio.run(_quiz_info(target_date=args.date, show_answers=args.show_answers))
    if args.command == "take-quiz":
        return asyncio.run(_take_quiz(target_date=args.date, force_new=args.new))
    if args.command == "quiz-score":
        return asyncio.run(_quiz_score(target_date=args.date))
    if args.command == "quiz-review":
        return asyncio.run(_quiz_review(target_date=args.date))
    if args.command == "quiz-history":
        return asyncio.run(_quiz_history(limit=args.limit))
    if args.command == "run-bot":
        return _run_bot()
    if args.command == "send-morning":
        return asyncio.run(_send_morning(target_date=args.date, force=args.force))
    if args.command == "send-evening":
        return asyncio.run(_send_evening(target_date=args.date, force=args.force))
    if args.command == "telegram-status":
        return asyncio.run(_telegram_status())
    if args.command == "run-all":
        return _run_all()
    if args.command == "run-scheduler":
        return _run_scheduler()
    if args.command == "run-morning":
        return asyncio.run(
            _run_morning_cycle(target_date=args.date, deliver=not args.no_deliver, force=args.force)
        )
    if args.command == "run-evening":
        return asyncio.run(_run_evening_cycle(target_date=args.date, force=args.force))
    if args.command == "job-status":
        return asyncio.run(_job_status(target_date=args.date, limit=args.limit))
    if args.command == "cleanup-storage":
        return _cleanup_storage(retention_days=args.raw_retention_days, apply=args.apply)
    if args.command == "doctor":
        return asyncio.run(_doctor())
    return 1


if __name__ == "__main__":
    sys.exit(main())
