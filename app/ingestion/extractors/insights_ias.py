"""Site-specific extractor for Insights IAS composite daily pages."""

from __future__ import annotations

import re
from datetime import date

from bs4 import BeautifulSoup, NavigableString, Tag

from app.ingestion.extractors.generic_extractor import (
    extract_generic_article,
    extract_page_metadata,
)
from app.ingestion.schemas import ExtractedArticle, ExtractedLink
from app.ingestion.url_utils import canonicalize_url, is_safe_http_hyperlink
from app.logging import get_logger

logger = get_logger(__name__)

_SECTION_PREFIX_MAP = {
    "gs1": "GS Paper 1",
    "gs2": "GS Paper 2",
    "gs3": "GS Paper 3",
    "gs4": "GS Paper 4",
    "cme": "Content for Mains Enrichment (CME)",
    "ffp": "Prelims in Focus",
    "map": "Mapping",
}


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _inline_to_markdown(node: Tag | NavigableString, links: list[ExtractedLink]) -> str:
    if isinstance(node, NavigableString):
        return str(node)

    name = node.name.lower()
    if name in {"script", "style", "noscript", "iframe", "figure"}:
        return ""
    if name == "br":
        return "\n"

    inner = "".join(_inline_to_markdown(child, links) for child in node.children)

    if name == "a":
        href = str(node.get("href", "")).strip()
        text = _clean_text(inner)
        if not text:
            return ""
        if is_safe_http_hyperlink(href):
            clean_url = canonicalize_url(href, keep_fragment=True)
            links.append(ExtractedLink(text=text, url=clean_url))
            return f"[{text}]({clean_url})"
        return text

    if name in {"strong", "b"}:
        cleaned = _clean_text(inner)
        return f"**{cleaned}**" if cleaned else ""

    if name in {"em", "i"}:
        cleaned = _clean_text(inner)
        return f"*{cleaned}*" if cleaned else ""

    return inner


def _list_to_markdown(list_tag: Tag, links: list[ExtractedLink], indent: int = 0) -> list[str]:
    lines: list[str] = []
    ordered = list_tag.name.lower() == "ol"
    idx = 1
    for li in list_tag.find_all("li", recursive=False):
        nested_lists = li.find_all(["ul", "ol"], recursive=False)
        text_parts: list[str] = []
        for child in li.children:
            if isinstance(child, Tag) and child.name.lower() in {"ul", "ol"}:
                continue
            text_parts.append(_inline_to_markdown(child, links))
        bullet_text = _clean_text("".join(text_parts))
        prefix = f"{idx}." if ordered else "-"
        if bullet_text:
            lines.append(f"{'  ' * indent}{prefix} {bullet_text}")
            idx += 1
        for nested in nested_lists:
            lines.extend(_list_to_markdown(nested, links, indent=indent + 1))
    return lines


def _table_to_markdown(table_tag: Tag, links: list[ExtractedLink]) -> list[str]:
    rows: list[list[str]] = []
    for tr in table_tag.select("tr"):
        cells = tr.find_all(["th", "td"], recursive=False)
        if not cells:
            continue
        row_values = [
            _clean_text("".join(_inline_to_markdown(c, links))).replace("|", "\\|") for c in cells
        ]
        if any(row_values):
            rows.append(row_values)

    if not rows:
        return []

    col_count = max(len(r) for r in rows)
    normalized_rows = [r + [""] * (col_count - len(r)) for r in rows]
    header = normalized_rows[0]
    separator = ["---"] * col_count
    md_lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(separator) + " |",
    ]
    for row in normalized_rows[1:]:
        md_lines.append("| " + " | ".join(row) + " |")
    return md_lines


def _body_to_markdown(body: Tag) -> tuple[str, list[str], list[ExtractedLink], int]:
    sections: list[str] = []
    headings: list[str] = []
    links: list[ExtractedLink] = []
    tables_count = 0

    for child in body.children:
        if not isinstance(child, Tag):
            continue
        name = child.name.lower()
        if name in {"script", "style", "noscript", "iframe", "figure"}:
            continue

        if name in {"h2", "h3", "h4", "h5"}:
            text = _clean_text("".join(_inline_to_markdown(c, links) for c in child.children))
            if text:
                level = min(int(name[1]) + 1, 6)
                headings.append(text)
                sections.append(f"{'#' * level} {text}")
            continue

        if name == "p":
            text = _clean_text("".join(_inline_to_markdown(c, links) for c in child.children))
            if text:
                sections.append(text)
            continue

        if name in {"ul", "ol"}:
            list_lines = _list_to_markdown(child, links)
            if list_lines:
                sections.append("\n".join(list_lines))
            continue

        if name == "table" or child.select_one("table") is not None:
            table_el = child if name == "table" else child.select_one("table")
            if table_el is not None:
                table_lines = _table_to_markdown(table_el, links)
                if table_lines:
                    tables_count += 1
                    sections.append("\n".join(table_lines))
            continue

        if name == "blockquote":
            text = _clean_text("".join(_inline_to_markdown(c, links) for c in child.children))
            if text:
                sections.append(f"> {text}")
            continue

        fallback_text = _clean_text("".join(_inline_to_markdown(c, links) for c in child.children))
        if fallback_text:
            sections.append(fallback_text)

    deduped_links: list[ExtractedLink] = []
    seen_urls: set[str] = set()
    for link in links:
        if link.url not in seen_urls:
            seen_urls.add(link.url)
            deduped_links.append(link)

    return "\n\n".join(sections).strip(), headings, deduped_links, tables_count


def _infer_section_group(block_id: str) -> str | None:
    prefix = block_id.split("-", 1)[0].lower()
    return _SECTION_PREFIX_MAP.get(prefix)


def extract_insights_ias_articles(
    html: str,
    page_url: str,
    *,
    fallback_date_ist: date | None = None,
) -> list[ExtractedArticle]:
    """Extract topic blocks from an Insights IAS daily page, falling back if needed."""
    meta = extract_page_metadata(html, page_url)
    page_canonical = str(meta["canonical_url"])
    published_date_ist = meta["published_date_ist"] or fallback_date_ist

    soup = BeautifulSoup(html, "lxml")
    blocks = soup.select("article.ca-topic-block")

    if not blocks:
        if "/upsc-current-affairs-" in page_canonical.lower():
            logger.warning(
                "insights_ias_expected_topic_blocks_missing",
                page_url=page_canonical,
            )
        fallback = extract_generic_article(html, page_url)
        if fallback is None:
            return []
        if fallback.published_date_ist is None and fallback_date_ist is not None:
            fallback.published_date_ist = fallback_date_ist
        return [fallback]

    extracted: list[ExtractedArticle] = []
    date_prefix = (
        published_date_ist.isoformat() if isinstance(published_date_ist, date) else "undated"
    )

    for idx, block in enumerate(blocks, start=1):
        block_id = str(block.get("id", f"block-{idx}")).strip() or f"block-{idx}"
        title_el = block.select_one("h2.topic-title") or block.select_one("h2")
        title = _clean_text(title_el.get_text(" ", strip=True)) if title_el else f"Topic {idx}"

        badge_el = block.select_one(".ca-topic-badge")
        gs_badge = _clean_text(badge_el.get_text(" ", strip=True)) if badge_el else None

        source_links: list[ExtractedLink] = []
        subject_hint: str | None = None
        for row in block.select(".ca-meta .ca-meta-row"):
            row_text = _clean_text(row.get_text(" ", strip=True))
            if row_text.lower().startswith("subject:"):
                subject_hint = row_text.split(":", 1)[1].strip()
            for anchor in row.select("a[href]"):
                href = str(anchor.get("href", "")).strip()
                if is_safe_http_hyperlink(href):
                    source_links.append(
                        ExtractedLink(
                            text=_clean_text(anchor.get_text(" ", strip=True)) or href,
                            url=canonicalize_url(href, keep_fragment=False),
                        )
                    )

        body_el = block.select_one(".article-body-column") or block
        content_md, headings, body_links, tables_count = _body_to_markdown(body_el)
        if not content_md:
            continue

        all_links = source_links + [
            lnk for lnk in body_links if lnk.url not in {s.url for s in source_links}
        ]
        block_canonical = canonicalize_url(f"{page_canonical}#{block_id}", keep_fragment=True)

        extracted.append(
            ExtractedArticle(
                external_id=f"{date_prefix}:{block_id}",
                title=title,
                url=block_canonical,
                canonical_url=block_canonical,
                author=meta["author"],  # type: ignore[arg-type]
                published_at=meta["published_at"],  # type: ignore[arg-type]
                published_date_ist=published_date_ist,  # type: ignore[arg-type]
                content_markdown=content_md,
                headings=headings,
                links=all_links,
                tables_count=tables_count,
                metadata={
                    "extractor": "insights_ias_v2",
                    "parent_url": page_canonical,
                    "block_id": block_id,
                    "section_group": _infer_section_group(block_id),
                    "gs_badge": gs_badge,
                    "subject_hint": subject_hint,
                    "external_source_links": [s.model_dump() for s in source_links],
                },
            )
        )

    return extracted
