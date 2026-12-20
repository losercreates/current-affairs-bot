"""Discovery parsers for Insights IAS listing hub and XML sitemaps."""

from __future__ import annotations

import re
from datetime import date, datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import defusedxml.ElementTree as DefusedET
from bs4 import BeautifulSoup

from app.ingestion.schemas import DiscoveredArticle, SourceConfig
from app.ingestion.url_utils import UnsafeURLError, canonicalize_url, validate_safe_url

_URL_DATE_RE = re.compile(r"/(\d{4})/(\d{2})/(\d{2})/")
_IST = ZoneInfo("Asia/Kolkata")


def _parse_date_from_text(raw: str) -> date | None:
    cleaned = re.sub(r"\s+", " ", raw).strip()
    for fmt in ("%d %B %Y", "%B %d, %Y", "%d %b %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _parse_date_from_url(url: str) -> date | None:
    match = _URL_DATE_RE.search(url)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _matches_source_filters(url: str, title: str, source: SourceConfig) -> bool:
    lowered_url = url.lower()
    lowered_title = title.lower()

    if source.include_url_patterns and not any(
        pat.lower() in lowered_url for pat in source.include_url_patterns
    ):
        return False

    for pat in source.exclude_url_patterns:
        token = pat.lower()
        if token in lowered_url or token in lowered_title:
            return False

    return True


def parse_hub_listing(html: str, source: SourceConfig) -> list[DiscoveredArticle]:
    """Parse daily current-affairs links from the `#current-affairs` hub tab."""
    soup = BeautifulSoup(html, "lxml")
    container = soup.select_one("#current-affairs") or soup
    allowed_hosts = set(source.allowed_hosts)

    discovered: list[DiscoveredArticle] = []
    seen_canonical: set[str] = set()

    for anchor in container.select("a.article-card-link[href]"):
        raw_href = str(anchor.get("href", "")).strip()
        if not raw_href:
            continue
        abs_url = urljoin(source.listing_url, raw_href)
        try:
            validate_safe_url(abs_url, allowed_hosts=allowed_hosts)
            canonical = canonicalize_url(abs_url, keep_fragment=False)
        except UnsafeURLError:
            continue

        title_el = anchor.select_one("h4")
        title = title_el.get_text(" ", strip=True) if title_el else anchor.get_text(" ", strip=True)
        if not title or not _matches_source_filters(canonical, title, source):
            continue

        if canonical in seen_canonical:
            continue
        seen_canonical.add(canonical)

        date_el = anchor.select_one(".date")
        parsed_date = _parse_date_from_text(date_el.get_text(" ", strip=True)) if date_el else None
        if parsed_date is None:
            parsed_date = _parse_date_from_url(canonical)

        discovered.append(
            DiscoveredArticle(
                url=abs_url,
                canonical_url=canonical,
                title=title,
                published_date_ist=parsed_date,
                discovery_method="hub_listing",
            )
        )

    return discovered


def parse_sitemap_xml(xml_bytes: bytes, source: SourceConfig) -> list[DiscoveredArticle]:
    """Safely parse a Yoast XML sitemap using `defusedxml`."""
    root = DefusedET.fromstring(xml_bytes)
    allowed_hosts = set(source.allowed_hosts)

    discovered: list[DiscoveredArticle] = []
    seen_canonical: set[str] = set()

    for url_el in root.findall(".//{*}url"):
        loc_el = url_el.find("{*}loc")
        if loc_el is None or not loc_el.text:
            continue
        raw_url = loc_el.text.strip()
        try:
            validate_safe_url(raw_url, allowed_hosts=allowed_hosts)
            canonical = canonicalize_url(raw_url, keep_fragment=False)
        except UnsafeURLError:
            continue

        if not _matches_source_filters(canonical, "", source):
            continue
        if canonical in seen_canonical:
            continue
        seen_canonical.add(canonical)

        parsed_date = _parse_date_from_url(canonical)
        if parsed_date is None:
            lastmod_el = url_el.find("{*}lastmod")
            if lastmod_el is not None and lastmod_el.text:
                try:
                    dt = datetime.fromisoformat(lastmod_el.text.strip())
                    parsed_date = dt.astimezone(_IST).date() if dt.tzinfo else dt.date()
                except ValueError:
                    parsed_date = None

        slug_title = canonical.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title()
        discovered.append(
            DiscoveredArticle(
                url=raw_url,
                canonical_url=canonical,
                title=slug_title,
                published_date_ist=parsed_date,
                discovery_method="sitemap_xml",
            )
        )

    return discovered
