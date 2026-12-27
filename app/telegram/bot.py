"""Telegram Bot application builder and long-polling runner."""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telegram.ext import Application, CallbackQueryHandler, CommandHandler

from app.config import Settings
from app.database.session import create_engine_from_settings, create_session_factory
from app.documents.storage import DocumentStorage
from app.logging import get_logger
from app.telegram.handlers import BotContext, build_handlers
from telegram import BotCommand, Update

logger = get_logger(__name__)

_BOT_COMMANDS = [
    BotCommand("start", "Register your private chat"),
    BotCommand("today", "Get today's briefing PDF and topic index"),
    BotCommand("quiz", "Start or resume today's interactive quiz"),
    BotCommand("score", "View your latest quiz score and breakdown"),
    BotCommand("review", "Review incorrect answers with explanations"),
    BotCommand("history", "View previous quiz attempts"),
    BotCommand("help", "Show available commands"),
]


def _require_bot_token(settings: Settings) -> str:
    if (
        settings.telegram_bot_token is None
        or not settings.telegram_bot_token.get_secret_value().strip()
    ):
        raise ValueError("TELEGRAM_BOT_TOKEN must be configured in the environment or .env")
    return settings.telegram_bot_token.get_secret_value().strip()


async def _register_commands(app: Application) -> None:  # type: ignore[type-arg]
    await app.bot.set_my_commands(_BOT_COMMANDS)
    logger.info("telegram_bot_commands_registered", count=len(_BOT_COMMANDS))


def build_telegram_application(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    extra_post_init: object | None = None,
    post_shutdown: object | None = None,
) -> Application:  # type: ignore[type-arg]
    """Build a configured `python-telegram-bot` Application for polling."""
    token = _require_bot_token(settings)
    # Prevent HTTPX INFO logs from printing Telegram request URLs containing the bot token
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    async def _post_init(app: Application) -> None:  # type: ignore[type-arg]
        await _register_commands(app)
        if extra_post_init is not None:
            await extra_post_init(app)  # type: ignore[operator]

    builder = Application.builder().token(token).post_init(_post_init)
    if post_shutdown is not None:
        builder = builder.post_shutdown(post_shutdown)  # type: ignore[arg-type]
    app = builder.build()
    ctx = BotContext(
        settings=settings,
        session_factory=session_factory,
        storage=DocumentStorage(settings.storage_dir),
    )
    handlers = build_handlers(ctx)

    for cmd in ("start", "help", "today", "quiz", "score", "review", "history"):
        app.add_handler(CommandHandler(cmd, handlers[cmd]))  # type: ignore[arg-type]
    app.add_handler(CallbackQueryHandler(handlers["callback"]))  # type: ignore[arg-type]
    app.add_error_handler(handlers["error"])  # type: ignore[arg-type]
    return app


def run_bot_polling(settings: Settings) -> None:
    """Run the Telegram bot in long-polling mode for local development."""
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)

    async def _shutdown(_app: Application) -> None:  # type: ignore[type-arg]
        await engine.dispose()

    app = build_telegram_application(settings, session_factory, post_shutdown=_shutdown)
    logger.info("telegram_bot_polling_starting")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


def run_bot_and_scheduler(settings: Settings) -> None:
    """Run Telegram bot polling and APScheduler cron jobs together on one event loop."""
    from app.scheduler.jobs import maybe_run_startup_catch_up
    from app.scheduler.scheduler import build_scheduler
    from app.services.daily_pipeline import DailyPipelineService

    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    scheduler_holder: dict[str, object] = {}

    async def _post_init(app: Application) -> None:  # type: ignore[type-arg]
        if not settings.scheduler_enabled:
            logger.info("scheduler_disabled_by_config")
            return
        service = DailyPipelineService(
            settings=settings,
            session_factory=session_factory,
            bot=app.bot,
        )
        scheduler = build_scheduler(settings, service)
        scheduler.start()
        scheduler_holder["scheduler"] = scheduler
        for job in scheduler.get_jobs():
            logger.info(
                "scheduler_job_registered",
                job_id=job.id,
                next_run_time=str(job.next_run_time),
            )
        await maybe_run_startup_catch_up(
            settings=settings, service=service, session_factory=session_factory
        )

    async def _shutdown(_app: Application) -> None:  # type: ignore[type-arg]
        scheduler = scheduler_holder.get("scheduler")
        if scheduler is not None:
            scheduler.shutdown(wait=False)  # type: ignore[attr-defined]
        await engine.dispose()
        logger.info("bot_and_scheduler_stopped")

    app = build_telegram_application(
        settings,
        session_factory,
        extra_post_init=_post_init,
        post_shutdown=_shutdown,
    )
    logger.info("telegram_bot_and_scheduler_starting", timezone=settings.timezone)
    app.run_polling(allowed_updates=Update.ALL_TYPES)
