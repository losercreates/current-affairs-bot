"""Tests for URL canonicalization, SSRF validation, and safe storage slugs."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from app.ingestion.storage import IngestionStorage
from app.ingestion.url_utils import (
    UnsafeURLError,
    canonicalize_url,
    safe_storage_slug,
    validate_safe_url,
)


def test_canonicalize_url_strips_tracking_and_normalizes_host() -> None:
    raw = (
        "HTTPS://WWW.InsightsOnIndia.com:443/2026/12/18/post/?utm_source=x&fbclid=y&tab=ca#gs2-ca1"
    )
    assert (
        canonicalize_url(raw, keep_fragment=False)
        == "https://www.insightsonindia.com/2026/12/18/post/?tab=ca"
    )
    assert (
        canonicalize_url(raw, keep_fragment=True)
        == "https://www.insightsonindia.com/2026/12/18/post/?tab=ca#gs2-ca1"
    )


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "http://www.insightsonindia.com/current-affairs-upsc/",
        "https://user:pass@www.insightsonindia.com/",
        "https://127.0.0.1/admin",
        "https://169.254.169.254/latest/meta-data/",
        "https://localhost/test",
        "https://evil.example.com/current-affairs-upsc/",
    ],
)
def test_validate_safe_url_blocks_ssrf_and_disallowed_hosts(bad_url: str) -> None:
    with pytest.raises(UnsafeURLError):
        validate_safe_url(bad_url, allowed_hosts={"www.insightsonindia.com"})


def test_safe_storage_slug_prevents_traversal() -> None:
    assert safe_storage_slug("../../etc/passwd") == "etc-passwd"
    assert safe_storage_slug("2026-12-18:gs2-ca1") == "2026-12-18-gs2-ca1"


def test_storage_prevents_path_traversal_on_read(tmp_path: Path) -> None:
    storage = IngestionStorage(tmp_path)
    rel = storage.save_raw_html("insights_ias", date(2026, 12, 18), "daily-post", "<html>ok</html>")
    assert rel == "insights_ias/2026-12-18/daily-post.html"
    assert storage.read_raw_html(rel) == "<html>ok</html>"

    with pytest.raises(ValueError, match="escapes storage root"):
        storage.read_raw_html("../../pyproject.toml")
