"""Development CLI for local foundation and ingestion operations."""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date

from app.config import get_settings
from app.database.repositories.ingestion_repo import ArticleRepository
from app.database.session import (
    create_engine_from_settings,
    create_session_factory,
    verify_database_connection,
)
from app.ingestion.adapters import get_adapter
from app.ingestion.fetchers.http_fetcher import HttpFetcher
from app.ingestion.pipeline import IngestionPipeline
from app.ingestion.schemas import load_sources_config
from app.ingestion.storage import IngestionStorage
from app.logging import configure_logging, get_logger


async def _check_db() -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    logger = get_logger(__name__)

    engine = create_engine_from_settings(settings)
    try:
        connected = await verify_database_connection(engine)
    finally:
        await engine.dispose()

    if connected:
        logger.info(
            "database_connection_ok",
            target=settings.redacted_database_target(),
        )
        return 0

    logger.error(
        "database_connection_failed",
        target=settings.redacted_database_target(),
    )
    return 1


def _init_storage() -> int:
    settings = get_settings()
    settings.ensure_storage_dirs()
    print(f"Storage directories ready under: {settings.storage_dir}")
    return 0


async def _run_ingest(
    *,
    source_slug: str,
    target_date: date | None,
    lookback_days: int | None,
    use_sitemap: bool,
    dry_run: bool,
    force: bool,
) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    sources = load_sources_config(settings.sources_config_path)
    source_cfg = sources.get(source_slug)
    if source_cfg is None:
        print(f"Unknown source slug: {source_slug!r}", file=sys.stderr)
        return 2

    fetcher = HttpFetcher(
        allowed_hosts=set(source_cfg.allowed_hosts),
        timeout_seconds=settings.http_timeout_seconds,
        max_response_bytes=settings.http_max_response_bytes,
        user_agent=settings.ingest_user_agent,
        request_delay_seconds=source_cfg.request_delay_seconds,
    )
    adapter = get_adapter(source_cfg.adapter_name, source_cfg, fetcher)
    storage = IngestionStorage(settings.storage_dir)

    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            pipeline = IngestionPipeline(
                session=session,
                settings=settings,
                source_config=source_cfg,
                adapter=adapter,
                storage=storage,
            )
            result = await pipeline.run(
                target_date=target_date,
                lookback_days=lookback_days,
                use_sitemap=use_sitemap,
                dry_run=dry_run,
                force=force,
            )
            print(result.model_dump_json(indent=2))
            return 0 if result.failed_pages == 0 else 1
    finally:
        await engine.dispose()


async def _list_articles(target_date: date) -> int:
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            repo = ArticleRepository(session)
            articles = await repo.list_by_date(target_date)
            print(f"Articles for {target_date.isoformat()}: {len(articles)}")
            for art in articles:
                print(f"  [{art.id}] ({art.extraction_status}) {art.title} -> {art.canonical_url}")
        return 0
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="UPSC Current Affairs foundation & ingestion CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check-db", help="Verify PostgreSQL connectivity")
    subparsers.add_parser("init-storage", help="Create local storage subdirectories")

    ingest_parser = subparsers.add_parser("ingest", help="Ingest daily current-affairs articles")
    ingest_parser.add_argument(
        "--source", default="insights_ias", help="Source slug from sources.yaml"
    )
    ingest_parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Target IST date (YYYY-MM-DD)"
    )
    ingest_parser.add_argument("--days", type=int, default=None, help="Lookback window in days")
    ingest_parser.add_argument("--sitemap", action="store_true", help="Discover via XML sitemap")
    ingest_parser.add_argument(
        "--dry-run", action="store_true", help="Run without writing DB or files"
    )
    ingest_parser.add_argument(
        "--force", action="store_true", help="Re-fetch and update existing pages"
    )

    list_parser = subparsers.add_parser(
        "list-articles", help="List stored articles for an IST date"
    )
    list_parser.add_argument(
        "--date", type=date.fromisoformat, required=True, help="Target IST date (YYYY-MM-DD)"
    )

    args = parser.parse_args(argv)
    if args.command == "check-db":
        return asyncio.run(_check_db())
    if args.command == "init-storage":
        return _init_storage()
    if args.command == "ingest":
        return asyncio.run(
            _run_ingest(
                source_slug=args.source,
                target_date=args.date,
                lookback_days=args.days,
                use_sitemap=args.sitemap,
                dry_run=args.dry_run,
                force=args.force,
            )
        )
    if args.command == "list-articles":
        return asyncio.run(_list_articles(args.date))
    return 1


if __name__ == "__main__":
    sys.exit(main())
