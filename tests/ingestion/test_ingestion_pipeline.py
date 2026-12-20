"""End-to-end mocked pipeline tests for IngestionPipeline."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from app.config import Settings
from app.database.models.ingestion import Article
from app.ingestion.adapters.insights_ias import InsightsIASAdapter
from app.ingestion.fetchers.http_fetcher import HttpFetcher
from app.ingestion.pipeline import IngestionPipeline
from app.ingestion.schemas import SourceConfig
from app.ingestion.storage import IngestionStorage

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "insights_ias"


class _InMemorySession:
    """Minimal async session stub supporting IngestionPipeline tests without PostgreSQL."""

    def __init__(self) -> None:
        self.added: list[object] = []
        self.committed = False

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for idx, obj in enumerate(self.added, start=1):
            if getattr(obj, "id", None) is None:
                obj.id = idx

    async def commit(self) -> None:
        self.committed = True

    async def execute(self, _stmt: object) -> object:  # pragma: no cover
        raise NotImplementedError


async def test_ingestion_pipeline_stores_raw_normalized_and_is_idempotent(
    tmp_path: Path, monkeypatch: object
) -> None:
    listing_html = (FIXTURES_DIR / "listing_hub.html").read_text(encoding="utf-8")
    daily_html = (FIXTURES_DIR / "daily_2026_12_18.html").read_text(encoding="utf-8")

    fetch_calls = {"daily": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/current-affairs-upsc/":
            return httpx.Response(200, text=listing_html)
        if "18-december-2026" in request.url.path:
            fetch_calls["daily"] += 1
            return httpx.Response(200, text=daily_html)
        return httpx.Response(404, text="not found")

    cfg = SourceConfig(
        slug="insights_ias",
        name="Insights IAS",
        adapter_name="insights_ias",
        base_url="https://www.insightsonindia.com",
        listing_url="https://www.insightsonindia.com/current-affairs-upsc/",
        allowed_hosts=["www.insightsonindia.com"],
        include_url_patterns=["/upsc-current-affairs-"],
        exclude_url_patterns=["magazine", "quiz", "editorial"],
        request_delay_seconds=0.0,
    )
    settings = Settings(_env_file=None, storage_dir=tmp_path / "storage")
    storage = IngestionStorage(settings.storage_dir)
    fetcher = HttpFetcher(
        allowed_hosts={"www.insightsonindia.com"},
        request_delay_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    adapter = InsightsIASAdapter(cfg, fetcher)

    session = _InMemorySession()
    pipeline = IngestionPipeline(
        session=session,  # type: ignore[arg-type]
        settings=settings,
        source_config=cfg,
        adapter=adapter,
        storage=storage,
    )

    stored_articles: list[Article] = []

    pipeline._source_repo.upsert_from_config = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(id=1)
    )
    pipeline._job_repo.get_or_create_stage = AsyncMock(  # type: ignore[method-assign]
        return_value=(SimpleNamespace(status="pending", retry_count=0, started_at=None), True)
    )
    pipeline._job_repo.mark_status = AsyncMock()  # type: ignore[method-assign]

    async def fake_has_parent(_source_id: int, parent_url: str) -> bool:
        return any(a.canonical_url.startswith(f"{parent_url}#") for a in stored_articles)

    async def fake_get_canonical(url: str) -> Article | None:
        return next((a for a in stored_articles if a.canonical_url == url), None)

    async def fake_find_content(
        ch: str, *, exclude_article_id: int | None = None
    ) -> Article | None:
        return next((a for a in stored_articles if a.content_hash == ch), None)

    async def fake_find_norm(nh: str, *, exclude_article_id: int | None = None) -> Article | None:
        return next((a for a in stored_articles if a.normalized_hash == nh), None)

    def fake_add(article: Article) -> Article:
        article.id = len(stored_articles) + 1
        stored_articles.append(article)
        return article

    pipeline._article_repo.has_articles_for_parent_url = fake_has_parent  # type: ignore[method-assign]
    pipeline._article_repo.get_by_canonical_url = fake_get_canonical  # type: ignore[method-assign]
    pipeline._article_repo.find_by_content_hash = fake_find_content  # type: ignore[method-assign]
    pipeline._article_repo.find_by_normalized_hash = fake_find_norm  # type: ignore[method-assign]
    pipeline._article_repo.add = fake_add  # type: ignore[method-assign]
    pipeline._article_repo.flush = AsyncMock()  # type: ignore[method-assign]

    # Run 1: target 2026-12-18
    result1 = await pipeline.run(target_date=date(2026, 12, 18))
    assert result1.discovered_pages == 1
    assert result1.fetched_pages == 1
    assert result1.extracted_articles == 2
    assert result1.stored_articles == 2
    assert result1.duplicate_articles == 0
    assert fetch_calls["daily"] == 1
    assert session.committed is True

    # Verify raw HTML & normalized JSON files exist
    raw_file = settings.storage_dir / "raw" / stored_articles[0].raw_html_path  # type: ignore[operator]
    norm_file = settings.storage_dir / "normalized" / stored_articles[0].normalized_json_path  # type: ignore[operator]
    assert raw_file.is_file()
    assert norm_file.is_file()

    # Run 2: idempotent skip (no second HTTP fetch!)
    result2 = await pipeline.run(target_date=date(2026, 12, 18))
    assert result2.discovered_pages == 1
    assert result2.skipped_existing_pages == 1
    assert result2.fetched_pages == 0
    assert fetch_calls["daily"] == 1
