"""HTML-safe Telegram message formatters and length-aware chunking."""

from __future__ import annotations

import html
from datetime import date

from app.database.models.content import DailyDigest, Topic
from app.database.models.quiz import Question, QuizAttempt
from app.documents.generator import CATEGORY_LABELS
from app.ingestion.url_utils import is_safe_http_hyperlink
from app.quizzes.evaluator import OPTION_LABELS, SubmitAnswerResult
from app.quizzes.revision import AttemptSummary, IncorrectReviewItem

TELEGRAM_CAPTION_LIMIT = 950
TELEGRAM_TEXT_LIMIT = 3800


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _format_link(title: str, url: str | None) -> str:
    safe_title = _esc(title)
    if url and is_safe_http_hyperlink(url):
        return f'<a href="{html.escape(url, quote=True)}">{safe_title}</a>'
    return safe_title


def chunk_html_messages(text: str, *, max_len: int = TELEGRAM_TEXT_LIMIT) -> list[str]:
    """Split formatted HTML text into chunks within Telegram's message size limit."""
    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= max_len:
        return [stripped]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    for line in stripped.splitlines():
        line_len = len(line) + 1
        if current_lines and current_len + line_len > max_len:
            chunks.append("\n".join(current_lines).strip())
            current_lines = []
            current_len = 0
        if len(line) > max_len:
            # Hard-split extraordinarily long single lines as a last resort
            for start in range(0, len(line), max_len):
                chunks.append(line[start : start + max_len])
            continue
        current_lines.append(line)
        current_len += line_len

    if current_lines:
        chunks.append("\n".join(current_lines).strip())
    return chunks


def format_help_message() -> str:
    """Return the `/help` command reference in Telegram HTML."""
    return (
        "<b>Current Affairs Brief — Commands</b>\n\n"
        "/start — Register your private chat\n"
        "/today [YYYY-MM-DD] — Get today's briefing PDF & topic index\n"
        "/quiz [YYYY-MM-DD] — Start or resume the daily interactive quiz\n"
        "/score [YYYY-MM-DD] — View your latest quiz score & breakdown\n"
        "/review [YYYY-MM-DD] — Review incorrect answers with explanations\n"
        "/history [N] — View previous quiz attempts (default 10)\n"
        "/help — Show this command list"
    )


def format_morning_caption(digest: DailyDigest) -> str:
    """Format a concise PDF caption guaranteed within Telegram's 1024-char limit."""
    date_label = digest.target_date.strftime("%d %B %Y")
    caption = (
        f"<b>Current Affairs Brief — {_esc(date_label)}</b>\n"
        f"Edition v{digest.version} · {digest.article_count} articles · "
        f"{digest.topic_count} consolidated topics"
    )
    if digest.status == "html_ready":
        caption += "\n<i>(PDF unavailable; HTML briefing is saved locally.)</i>"
    return caption[:TELEGRAM_CAPTION_LIMIT]


def format_topic_index_and_sources(
    digest: DailyDigest,
    topics: list[Topic],
) -> list[str]:
    """Build category-grouped topic index and deduplicated clickable source references."""
    lines: list[str] = ["<b>Topics Today</b>"]
    index_items = list(digest.topic_index_json or [])
    if index_items:
        current_cat: str | None = None
        for idx, item in enumerate(index_items, start=1):
            cat_key = str(item.get("category") or "GENERAL")
            if cat_key != current_cat:
                current_cat = cat_key
                label = CATEGORY_LABELS.get(cat_key, cat_key.replace("_", " ").title())
                lines.append(f"\n<b>{_esc(label)}</b>")
            lines.append(f"{idx}. {_esc(item.get('title') or 'Untitled Topic')}")
    elif topics:
        for idx, topic in enumerate(topics, start=1):
            lines.append(f"{idx}. {_esc(topic.title)}")

    # Deduplicated clickable source references sourced strictly from DB Article rows
    seen_urls: set[str] = set()
    source_lines: list[str] = []
    for topic in topics:
        for link in topic.article_links:
            art = link.article
            key = art.canonical_url or art.title
            if key in seen_urls:
                continue
            seen_urls.add(key)
            source_lines.append(f"• {_format_link(art.title, art.canonical_url)}")

    if source_lines:
        lines.append("\n<b>Sources</b>")
        lines.extend(source_lines)

    return chunk_html_messages("\n".join(lines))


def format_evening_quiz_intro(
    target_date: date,
    total_questions: int,
    *,
    resumed: bool = False,
    next_q: int = 1,
) -> str:
    """Format the evening quiz introduction message."""
    date_label = target_date.strftime("%d %B %Y")
    if resumed:
        return (
            f"<b>Daily Quiz — {_esc(date_label)}</b>\n"
            f"You have an unfinished quiz at question {next_q}/{total_questions}. "
            "Resume where you left off or start a fresh attempt."
        )
    return (
        f"<b>Daily Quiz — {_esc(date_label)}</b>\n"
        f"{total_questions} verified questions ready. Tap A–D below each question to answer."
    )


def format_question_html(question: Question, *, number: int, total: int) -> str:
    """Render a quiz question in Telegram HTML without revealing the answer key."""
    lines: list[str] = [
        f"<b>Q{number}/{total}</b> · <i>{_esc(question.question_type)} | "
        f"{_esc(question.difficulty)}</i>",
        "",
        _esc(question.question_text),
    ]
    stmts = question.statements_json
    if isinstance(stmts, list) and stmts:
        lines.append("")
        lines.extend(_esc(item) for item in stmts)
    elif isinstance(stmts, dict):
        left = stmts.get("left") or []
        right = stmts.get("right") or []
        if left or right:
            lines.append("")
            lines.append("<b>List I</b>")
            lines.extend(_esc(item) for item in left)
            lines.append("<b>List II</b>")
            lines.extend(_esc(item) for item in right)

    lines.append("")
    for idx, opt in enumerate(question.options_json):
        label = OPTION_LABELS[idx] if idx < len(OPTION_LABELS) else str(idx + 1)
        lines.append(f"<b>{label})</b> {_esc(opt)}")
    return "\n".join(lines)


def _format_evidence_lines(evidence: list[dict[str, object]]) -> list[str]:
    out: list[str] = []
    for ev in evidence[:3]:
        title = str(ev.get("title") or f"Article #{ev.get('article_id')}")
        url = ev.get("url")
        safe_url = url if isinstance(url, str) else None
        out.append(f"• {_format_link(title, safe_url)}")
    return out


def format_answer_feedback_html(
    result: SubmitAnswerResult,
    question: Question,
) -> str:
    """Format post-submission feedback, explanation, and clickable sources."""
    chosen_label = OPTION_LABELS[result.response.selected_option_index]
    correct_label = OPTION_LABELS[result.correct_option_index]
    if result.is_correct:
        header = f"✅ <b>Correct!</b> ({correct_label}) {_esc(result.correct_option_text)}"
    else:
        header = (
            f"❌ <b>Incorrect</b> (you chose {chosen_label})\n"
            f"<b>Correct:</b> {correct_label}) {_esc(result.correct_option_text)}"
        )

    lines: list[str] = [header]
    if result.distractor_explanation:
        lines.append(f"\n<b>Why {chosen_label} is wrong:</b> {_esc(result.distractor_explanation)}")
    lines.append(f"\n<b>Explanation:</b> {_esc(result.explanation)}")

    ev_lines = _format_evidence_lines(list(question.source_evidence_json or []))
    if ev_lines:
        lines.append("\n<b>Source</b>")
        lines.extend(ev_lines)

    if result.attempt_completed:
        lines.append(
            f"\n<b>Quiz Complete!</b> Final score: "
            f"<b>{result.correct_count}/{result.total_questions} ({result.percentage:.1f}%)</b>"
        )
    return "\n".join(lines)


def format_score_summary_html(summary: AttemptSummary) -> str:
    """Format a `/score` summary message."""
    lines: list[str] = [
        f"<b>Quiz Score — {_esc(summary.target_date.strftime('%d %B %Y'))}</b> "
        f"(Attempt #{summary.attempt_number}, <i>{_esc(summary.status)}</i>)",
        f"Score: <b>{summary.correct_count}/{summary.total_questions} "
        f"({summary.percentage:.1f}%)</b> · Answered: {summary.answered_count}",
    ]
    if summary.accuracy_by_type:
        lines.append("\n<b>By Question Type</b>")
        for qtype, val in summary.accuracy_by_type.items():
            lines.append(f"• {_esc(qtype)}: {_esc(val)}")
    if summary.accuracy_by_difficulty:
        lines.append("\n<b>By Difficulty</b>")
        for diff, val in summary.accuracy_by_difficulty.items():
            lines.append(f"• {_esc(diff)}: {_esc(val)}")
    return "\n".join(lines)


def format_review_messages_html(items: list[IncorrectReviewItem]) -> list[str]:
    """Format `/review` incorrect answers chunked safely for Telegram."""
    if not items:
        return ["No incorrect answers found to review."]

    blocks: list[str] = [f"<b>Incorrect Answers Review ({len(items)})</b>"]
    for item in items:
        parts: list[str] = [
            f"\n<b>[{_esc(item.target_date.isoformat())} #{item.attempt_number} · "
            f"Q{item.question_order}]</b> {_esc(item.question_text)}",
            f"Your choice: {item.selected_option_label}) "
            f"{_esc(item.options_json[item.selected_option_index])}",
            f"Correct: <b>{item.correct_option_label}) "
            f"{_esc(item.options_json[item.correct_option_index])}</b>",
        ]
        if item.distractor_explanation:
            parts.append(f"Note: {_esc(item.distractor_explanation)}")
        parts.append(f"Explanation: {_esc(item.explanation)}")
        parts.extend(_format_evidence_lines(item.source_evidence))
        blocks.append("\n".join(parts))

    return chunk_html_messages("\n".join(blocks))


def format_history_html(attempts: list[QuizAttempt]) -> str:
    """Format `/history` past quiz attempts list."""
    if not attempts:
        return "No quiz attempts recorded yet."
    lines: list[str] = [f"<b>Quiz History ({len(attempts)})</b>\n"]
    for att in attempts:
        pct = (att.correct_count / att.total_questions * 100.0) if att.total_questions else 0.0
        lines.append(
            f"• <b>{_esc(att.quiz.target_date.isoformat())}</b> #{att.attempt_number} "
            f"— {att.correct_count}/{att.total_questions} ({pct:.1f}%) · <i>{_esc(att.status)}</i>"
        )
    return "\n".join(lines)
