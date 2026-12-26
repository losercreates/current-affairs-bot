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
    post_shutdown: object | None = None,
) -> Application:  # type: ignore[type-arg]
    """Build a configured `python-telegram-bot` Application for polling."""
    token = _require_bot_token(settings)
    # Prevent HTTPX INFO logs from printing Telegram request URLs containing the bot token
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    builder = Application.builder().token(token).post_init(_register_commands)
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
