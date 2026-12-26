"""Fail-closed single-user private-chat authorization for the Telegram bot."""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings
from app.database.models.operations import TelegramUser
from app.database.repositories.quiz_repo import TelegramUserRepository
from telegram import Update


@dataclass(frozen=True)
class AuthResult:
    """Authorization outcome for an incoming Telegram command or callback."""

    authorized: bool
    user: TelegramUser | None
    reason: str
    was_registered: bool = False


def check_chat_allowed(
    *,
    chat_id: int,
    chat_type: str | None,
    settings: Settings,
    existing_active: TelegramUser | None,
    allow_first_registration: bool,
) -> tuple[bool, str]:
    """Check whether `chat_id` is permitted to interact with this private bot."""
    if chat_type != "private":
        return False, "Only private chats are authorized."

    if settings.telegram_allowed_chat_id is not None:
        if chat_id != settings.telegram_allowed_chat_id:
            return False, "This bot is private and restricted to its owner."
        if existing_active is None and not allow_first_registration:
            return False, "Please send /start first to register."
        return True, "ok"

    # No explicit allowlist configured: bind strictly to the first registered active user
    if existing_active is None:
        if allow_first_registration:
            return True, "ok"
        return False, "Please send /start first to register."

    if existing_active.telegram_chat_id != chat_id:
        return False, "This bot is private and already bound to another chat."
    return True, "ok"


async def authorize_start(
    update: Update,
    *,
    settings: Settings,
    user_repo: TelegramUserRepository,
) -> AuthResult:
    """Authorize and register/update the single owner during `/start`."""
    chat = update.effective_chat
    tg_user = update.effective_user
    if chat is None or tg_user is None or tg_user.is_bot:
        return AuthResult(authorized=False, user=None, reason="Invalid user or chat.")

    existing_active = await user_repo.get_active_user()
    allowed, reason = check_chat_allowed(
        chat_id=chat.id,
        chat_type=chat.type,
        settings=settings,
        existing_active=existing_active,
        allow_first_registration=True,
    )
    if not allowed:
        return AuthResult(authorized=False, user=None, reason=reason)

    user, created = await user_repo.register_or_update_user(
        telegram_user_id=tg_user.id,
        telegram_chat_id=chat.id,
        username=tg_user.username,
        first_name=tg_user.first_name,
    )
    return AuthResult(authorized=True, user=user, reason="ok", was_registered=created)


async def authorize_request(
    update: Update,
    *,
    settings: Settings,
    user_repo: TelegramUserRepository,
) -> AuthResult:
    """Authorize a non-`/start` command or inline keyboard callback (never auto-registers)."""
    chat = update.effective_chat
    tg_user = update.effective_user
    if chat is None or tg_user is None or tg_user.is_bot:
        return AuthResult(authorized=False, user=None, reason="Invalid user or chat.")

    existing_active = await user_repo.get_active_user()
    allowed, reason = check_chat_allowed(
        chat_id=chat.id,
        chat_type=chat.type,
        settings=settings,
        existing_active=existing_active,
        allow_first_registration=False,
    )
    if not allowed:
        return AuthResult(authorized=False, user=None, reason=reason)

    matched = await user_repo.get_active_by_chat_id(chat.id)
    if matched is None:
        return AuthResult(
            authorized=False,
            user=None,
            reason="Please send /start first to register.",
        )
    if matched.telegram_user_id != tg_user.id:
        return AuthResult(
            authorized=False,
            user=None,
            reason="This bot is private and restricted to its owner.",
        )
    return AuthResult(authorized=True, user=matched, reason="ok")
