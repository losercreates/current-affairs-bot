"""Development CLI for local foundation checks."""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.config import get_settings
from app.database.session import create_engine_from_settings, verify_database_connection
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="UPSC Current Affairs foundation CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check-db", help="Verify PostgreSQL connectivity")
    subparsers.add_parser("init-storage", help="Create local storage subdirectories")

    args = parser.parse_args(argv)
    if args.command == "check-db":
        return asyncio.run(_check_db())
    if args.command == "init-storage":
        return _init_storage()
    return 1


if __name__ == "__main__":
    sys.exit(main())
