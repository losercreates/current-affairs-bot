"""Unit tests for fail-closed Telegram authorization and inline keyboard callbacks."""

from __future__ import annotations

from datetime import date

from app.config import Settings
from app.database.models.operations import TelegramUser
from app.telegram.auth import check_chat_allowed
from app.telegram.keyboards import (
    build_answer_keyboard,
    build_completed_quiz_keyboard,
    build_next_question_keyboard,
    build_resume_or_restart_keyboard,
    parse_callback,
)


def _user(chat_id: int = 123456) -> TelegramUser:
    return TelegramUser(
        id=1,
        telegram_user_id=chat_id,
        telegram_chat_id=chat_id,
        username="owner",
        first_name="Owner",
        is_active=True,
    )


def test_check_chat_allowed_rejects_groups_and_unauthorized_chats() -> None:
    settings = Settings(_env_file=None, telegram_allowed_chat_id=123456)

    ok, _ = check_chat_allowed(
        chat_id=123456,
        chat_type="group",
        settings=settings,
        existing_active=_user(123456),
        allow_first_registration=True,
    )
    assert ok is False

    ok, _ = check_chat_allowed(
        chat_id=999999,
        chat_type="private",
        settings=settings,
        existing_active=_user(123456),
        allow_first_registration=True,
    )
    assert ok is False

    ok, _ = check_chat_allowed(
        chat_id=123456,
        chat_type="private",
        settings=settings,
        existing_active=None,
        allow_first_registration=True,
    )
    assert ok is True


def test_check_chat_allowed_binds_first_user_when_allowlist_unset() -> None:
    settings = Settings(_env_file=None, telegram_allowed_chat_id=None)

    # First /start allowed when no active user exists yet
    ok, _ = check_chat_allowed(
        chat_id=111,
        chat_type="private",
        settings=settings,
        existing_active=None,
        allow_first_registration=True,
    )
    assert ok is True

    # Non-/start command rejected before registration
    ok, _ = check_chat_allowed(
        chat_id=111,
        chat_type="private",
        settings=settings,
        existing_active=None,
        allow_first_registration=False,
    )
    assert ok is False

    # Stranger rejected once owner is registered
    ok, _ = check_chat_allowed(
        chat_id=222,
        chat_type="private",
        settings=settings,
        existing_active=_user(111),
        allow_first_registration=True,
    )
    assert ok is False


def test_callback_keyboards_and_parser_validate_strictly() -> None:
    ans_kb = build_answer_keyboard(attempt_id=12, question_id=345)
    assert len(ans_kb.inline_keyboard[0]) == 4
    data_0 = ans_kb.inline_keyboard[0][0].callback_data
    assert data_0 == "qa:12:345:0"
    parsed = parse_callback(data_0)
    assert parsed is not None
    assert (parsed.action, parsed.attempt_id, parsed.question_id, parsed.option_index) == (
        "answer",
        12,
        345,
        0,
    )

    nxt = parse_callback(build_next_question_keyboard(12).inline_keyboard[0][0].callback_data)
    assert nxt is not None and nxt.action == "next" and nxt.attempt_id == 12

    comp = build_completed_quiz_keyboard(12, date(2026, 12, 21), has_incorrect=True)
    assert parse_callback(comp.inline_keyboard[0][0].callback_data).action == "review"  # type: ignore[union-attr]
    assert (
        parse_callback(comp.inline_keyboard[0][1].callback_data).target_date  # type: ignore[union-attr]
        == date(2026, 12, 21)
    )

    res_kb = build_resume_or_restart_keyboard(date(2026, 12, 21), next_q=3, total_q=15)
    assert parse_callback(res_kb.inline_keyboard[0][0].callback_data).action == "start_resume"  # type: ignore[union-attr]

    # Reject malformed, out-of-range, invalid date, and oversized payloads
    assert parse_callback(None) is None
    assert parse_callback("qa:1:2:4") is None
    assert parse_callback("qs:2026-99-99") is None
    assert parse_callback("x" * 65) is None
