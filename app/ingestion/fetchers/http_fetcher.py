"""Async HTTP fetcher with SSRF protection, size limits, retries, and block detection."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import urljoin

import httpx

from app.ingestion.schemas import FetchedDocument
from app.ingestion.url_utils import validate_safe_url
from app.logging import get_logger

logger = get_logger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_CHALLENGE_MARKERS = (
    "cf-turnstile",
    "cf-chl-bypass",
    "g-recaptcha",
    "hcaptcha.com/1/api.js",
    "verify you are human",
    "attention required! | cloudflare",
)


class FetchError(RuntimeError):
    """Base error for HTTP fetching failures."""


class BlockedSourceError(FetchError):
    """Raised when a target returns 403 or an anti-bot/CAPTCHA challenge."""


class ResponseTooLargeError(FetchError):
    """Raised when an HTTP response exceeds the configured byte limit."""


class Fetcher(Protocol):
    """Protocol implemented by content fetchers."""

    async def fetch(self, url: str) -> FetchedDocument:
        """Fetch raw HTML from a URL."""
        ...


class HttpFetcher:
    """HTTPX-based async fetcher enforcing SSRF allow-lists and bounded responses."""

    def __init__(
        self,
        *,
        allowed_hosts: set[str] | frozenset[str],
        timeout_seconds: float = 20.0,
        max_response_bytes: int = 10_485_760,
        user_agent: str = "UPSCStudySystem/0.1 (+personal-study-pipeline)",
        request_delay_seconds: float = 1.5,
        max_retries: int = 3,
        max_redirects: int = 5,
        allow_http: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._allowed_hosts = frozenset(h.lower() for h in allowed_hosts)
        self._timeout = httpx.Timeout(timeout_seconds)
        self._max_response_bytes = max_response_bytes
        self._user_agent = user_agent
        self._request_delay_seconds = request_delay_seconds
        self._max_retries = max_retries
        self._max_redirects = max_redirects
        self._allow_http = allow_http
        self._transport = transport
        self._last_request_monotonic: float | None = None

    async def _respect_rate_limit(self) -> None:
        if self._request_delay_seconds <= 0:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self._last_request_monotonic is not None:
            elapsed = now - self._last_request_monotonic
            remaining = self._request_delay_seconds - elapsed
            if remaining > 0:
                await asyncio.sleep(remaining)
        self._last_request_monotonic = loop.time()

    @staticmethod
    def _looks_like_challenge(status_code: int, html: str) -> bool:
        if status_code == 403:
            return True
        sample = html[:12000].lower()
        return any(marker in sample for marker in _CHALLENGE_MARKERS)

    async def _read_bounded_response(self, response: httpx.Response) -> str:
        content_length = response.headers.get("content-length")
        if (
            content_length
            and content_length.isdigit()
            and int(content_length) > self._max_response_bytes
        ):
            raise ResponseTooLargeError(
                f"Response content-length {content_length} exceeds limit {self._max_response_bytes}"
            )

        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > self._max_response_bytes:
                raise ResponseTooLargeError(
                    f"Response body exceeded max_response_bytes={self._max_response_bytes}"
                )
            chunks.append(chunk)

        encoding = response.encoding or "utf-8"
        return b"".join(chunks).decode(encoding, errors="replace")

    async def _fetch_once(self, client: httpx.AsyncClient, url: str) -> FetchedDocument:
        current_url = validate_safe_url(
            url, allowed_hosts=self._allowed_hosts, allow_http=self._allow_http
        )

        for _ in range(self._max_redirects + 1):
            await self._respect_rate_limit()
            async with client.stream("GET", current_url) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise FetchError(f"Redirect without Location header from {current_url}")
                    next_url = urljoin(current_url, location)
                    current_url = validate_safe_url(
                        next_url,
                        allowed_hosts=self._allowed_hosts,
                        allow_http=self._allow_http,
                    )
                    continue

                if response.status_code in _RETRYABLE_STATUS_CODES:
                    raise httpx.HTTPStatusError(
                        f"Retryable status {response.status_code}",
                        request=response.request,
                        response=response,
                    )

                html = await self._read_bounded_response(response)
                if self._looks_like_challenge(response.status_code, html):
                    raise BlockedSourceError(
                        f"Access blocked or anti-bot challenge detected at {current_url} "
                        f"(status={response.status_code})"
                    )

                if response.status_code >= 400:
                    raise FetchError(f"HTTP {response.status_code} fetching {current_url}")

                return FetchedDocument(
                    url=url,
                    final_url=current_url,
                    status_code=response.status_code,
                    content_type=response.headers.get("content-type"),
                    html=html,
                    fetched_at=datetime.now(UTC),
                )

        raise FetchError(f"Exceeded max_redirects={self._max_redirects} for {url}")

    async def fetch(self, url: str) -> FetchedDocument:
        """Fetch raw HTML with retries on transient network or 5xx/429 errors."""
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        async with httpx.AsyncClient(
            timeout=self._timeout,
            headers=headers,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            last_exc: Exception | None = None
            for attempt in range(1, self._max_retries + 1):
                try:
                    return await self._fetch_once(client, url)
                except (BlockedSourceError, ResponseTooLargeError):
                    raise
                except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                    last_exc = exc
                    logger.warning(
                        "http_fetch_retry",
                        url=url,
                        attempt=attempt,
                        max_retries=self._max_retries,
                        error_type=type(exc).__name__,
                    )
                    if attempt < self._max_retries:
                        await asyncio.sleep(0.5 * (2 ** (attempt - 1)))
                except FetchError:
                    raise

            raise FetchError(
                f"Failed fetching {url} after {self._max_retries} attempts"
            ) from last_exc
