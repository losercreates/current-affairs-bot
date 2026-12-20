"""Generic main-content extractor powered by Trafilatura + BeautifulSoup."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import trafilatura
from bs4 import BeautifulSoup

from app.ingestion.schemas import ExtractedArticle, ExtractedLink
from app.ingestion.url_utils import canonicalize_url, is_safe_http_hyperlink

_IST = ZoneInfo("Asia/Kolkata")


def extract_page_metadata(html: str, page_url: str) -> dict[str, object]:
    """Extract canonical URL, title, author, and published timestamp from HTML head."""
    soup = BeautifulSoup(html, "lxml")

    canonical_tag = soup.select_one('link[rel="canonical"][href]')
    raw_canonical = str(canonical_tag["href"]).strip() if canonical_tag else page_url
    try:
        canonical_url = canonicalize_url(raw_canonical, keep_fragment=False)
    except ValueError:
        canonical_url = page_url

    h1 = soup.select_one("h1")
    title_tag = soup.select_one("title")
    title = (
        h1.get_text(" ", strip=True)
        if h1
        else (title_tag.get_text(" ", strip=True) if title_tag else canonical_url)
    )

    author: str | None = None
    for meta in soup.select('meta[name="author"][content]'):
        candidate = str(meta["content"]).strip()
        if candidate and candidate.lower() != "undefined":
            author = candidate
            break

    published_at: datetime | None = None
    pub_meta = soup.select_one('meta[property="article:published_time"][content]')
    if pub_meta:
        try:
            published_at = datetime.fromisoformat(str(pub_meta["content"]).strip())
        except ValueError:
            published_at = None

    published_date_ist = published_at.astimezone(_IST).date() if published_at else None
    return {
        "canonical_url": canonical_url,
        "title": title,
        "author": author,
        "published_at": published_at,
        "published_date_ist": published_date_ist,
    }


def extract_generic_article(html: str, page_url: str) -> ExtractedArticle | None:
    """Extract main content as Markdown using Trafilatura."""
    meta = extract_page_metadata(html, page_url)
    markdown = trafilatura.extract(
        html,
        url=page_url,
        output_format="markdown",
        include_tables=True,
        include_links=True,
        include_comments=False,
        favor_recall=True,
    )
    if not markdown or not markdown.strip():
        return None

    soup = BeautifulSoup(html, "lxml")
    links: list[ExtractedLink] = []
    seen_urls: set[str] = set()
    for anchor in soup.select("article a[href], .entry-content a[href]"):
        href = str(anchor.get("href", "")).strip()
        if not is_safe_http_hyperlink(href):
            continue
        clean_href = canonicalize_url(href, keep_fragment=True)
        if clean_href in seen_urls:
            continue
        seen_urls.add(clean_href)
        links.append(
            ExtractedLink(text=anchor.get_text(" ", strip=True) or clean_href, url=clean_href)
        )

    return ExtractedArticle(
        title=str(meta["title"]),
        url=page_url,
        canonical_url=str(meta["canonical_url"]),
        author=meta["author"],  # type: ignore[arg-type]
        published_at=meta["published_at"],  # type: ignore[arg-type]
        published_date_ist=meta["published_date_ist"],  # type: ignore[arg-type]
        content_markdown=markdown.strip(),
        links=links,
        metadata={"extractor": "generic_trafilatura"},
    )
