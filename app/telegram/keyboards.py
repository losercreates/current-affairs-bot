"""Inline keyboard builders and compact callback-data parser (strictly <= 64 bytes)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

from app.quizzes.evaluator import OPTION_LABELS
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

CallbackAction = Literal["answer", "next", "review", "start_resume", "start_new"]

_MAX_CALLBACK_BYTES = 64
_QA_RE = re.compile(r"^qa:(\d+):(\d+):([0-3])$")
_QN_RE = re.compile(r"^qn:(\d+)$")
_QR_RE = re.compile(r"^qr:(\d+)$")
_QS_RE = re.compile(r"^qs:(\d{4}-\d{2}-\d{2})$")
_QNEW_RE = re.compile(r"^qnew:(\d{4}-\d{2}-\d{2})$")


@dataclass(frozen=True)
class ParsedCallback:
    """Validated callback payload extracted from an inline keyboard button press."""

    action: CallbackAction
    attempt_id: int | None = None
    question_id: int | None = None
    option_index: int | None = None
    target_date: date | None = None


def _ensure_size(data: str) -> str:
    if len(data.encode("utf-8")) > _MAX_CALLBACK_BYTES:
        raise ValueError(f"Telegram callback_data exceeds {_MAX_CALLBACK_BYTES} bytes: {data!r}")
    return data


def parse_callback(data: str | None) -> ParsedCallback | None:
    """Validate and parse inline keyboard callback data; returns None if malformed."""
    if not data or len(data.encode("utf-8")) > _MAX_CALLBACK_BYTES:
        return None

    if match := _QA_RE.fullmatch(data):
        return ParsedCallback(
            action="answer",
            attempt_id=int(match.group(1)),
            question_id=int(match.group(2)),
            option_index=int(match.group(3)),
        )
    if match := _QN_RE.fullmatch(data):
        return ParsedCallback(action="next", attempt_id=int(match.group(1)))
    if match := _QR_RE.fullmatch(data):
        return ParsedCallback(action="review", attempt_id=int(match.group(1)))
    if match := _QS_RE.fullmatch(data):
        try:
            return ParsedCallback(
                action="start_resume",
                target_date=date.fromisoformat(match.group(1)),
            )
        except ValueError:
            return None
    if match := _QNEW_RE.fullmatch(data):
        try:
            return ParsedCallback(
                action="start_new",
                target_date=date.fromisoformat(match.group(1)),
            )
        except ValueError:
            return None
    return None


def build_answer_keyboard(attempt_id: int, question_id: int) -> InlineKeyboardMarkup:
    """Return a single-row A/B/C/D inline keyboard for a quiz question."""
    buttons = [
        InlineKeyboardButton(
            text=label,
            callback_data=_ensure_size(f"qa:{attempt_id}:{question_id}:{idx}"),
        )
        for idx, label in enumerate(OPTION_LABELS)
    ]
    return InlineKeyboardMarkup([buttons])


def build_next_question_keyboard(attempt_id: int) -> InlineKeyboardMarkup:
    """Return a `Next Question` button advancing the persisted attempt."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="Next Question ➡️",
                    callback_data=_ensure_size(f"qn:{attempt_id}"),
                )
            ]
        ]
    )


def build_completed_quiz_keyboard(
    attempt_id: int,
    target_date: date,
    *,
    has_incorrect: bool,
) -> InlineKeyboardMarkup:
    """Return post-completion review and retake buttons."""
    row: list[InlineKeyboardButton] = []
    if has_incorrect:
        row.append(
            InlineKeyboardButton(
                text="Review Mistakes",
                callback_data=_ensure_size(f"qr:{attempt_id}"),
            )
        )
    row.append(
        InlineKeyboardButton(
            text="Retake Quiz",
            callback_data=_ensure_size(f"qnew:{target_date.isoformat()}"),
        )
    )
    return InlineKeyboardMarkup([row])


def build_resume_or_restart_keyboard(
    target_date: date,
    *,
    next_q: int,
    total_q: int,
) -> InlineKeyboardMarkup:
    """Offer resuming an unfinished attempt or starting a fresh one."""
    iso = target_date.isoformat()
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text=f"Resume Quiz (Q{next_q}/{total_q})",
                    callback_data=_ensure_size(f"qs:{iso}"),
                ),
                InlineKeyboardButton(
                    text="Start Fresh",
                    callback_data=_ensure_size(f"qnew:{iso}"),
                ),
            ]
        ]
    )


def build_retake_keyboard(target_date: date) -> InlineKeyboardMarkup:
    """Offer retaking a previously completed daily quiz without invoking LLMs."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="Retake Quiz",
                    callback_data=_ensure_size(f"qnew:{target_date.isoformat()}"),
                )
            ]
        ]
    )
