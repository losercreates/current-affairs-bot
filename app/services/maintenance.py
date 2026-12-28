"""Local storage statistics and retention-based housekeeping helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path


@dataclass(frozen=True)
class StorageBucketStats:
    """File count and total byte usage for one local directory."""

    name: str
    path: Path
    file_count: int
    total_bytes: int


@dataclass(frozen=True)
class CleanupResult:
    """Summary of a dry-run or applied raw-HTML cleanup pass."""

    dry_run: bool
    retention_days: int
    candidates: list[Path] = field(default_factory=list)
    deleted_count: int = 0
    reclaimed_bytes: int = 0


def format_bytes(num_bytes: int) -> str:
    """Format byte counts into a compact human-readable string."""
    size = float(max(num_bytes, 0))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} GB"


def _scan_dir(name: str, directory: Path) -> StorageBucketStats:
    resolved = directory.expanduser().resolve()
    if not resolved.is_dir():
        return StorageBucketStats(name=name, path=resolved, file_count=0, total_bytes=0)

    count = 0
    total = 0
    for entry in resolved.rglob("*"):
        if entry.is_file() and entry.name != ".gitkeep":
            count += 1
            total += entry.stat().st_size
    return StorageBucketStats(name=name, path=resolved, file_count=count, total_bytes=total)


def compute_storage_stats(
    storage_dir: Path,
    *,
    backups_dir: Path | None = None,
) -> list[StorageBucketStats]:
    """Return file counts and byte totals across storage buckets and optional backups dir."""
    root = storage_dir.expanduser().resolve()
    stats = [_scan_dir(name, root / name) for name in ("raw", "normalized", "documents", "logs")]
    if backups_dir is not None:
        stats.append(_scan_dir("backups", backups_dir))
    return stats


def cleanup_old_raw_html(
    storage_dir: Path,
    *,
    retention_days: int = 30,
    apply: bool = False,
    now: datetime | None = None,
) -> CleanupResult:
    """Prune files older than `retention_days` strictly inside `storage/raw/`.

    Never touches `storage/normalized/`, `storage/documents/`, `.gitkeep`, or paths outside `raw/`.
    Runs in dry-run mode unless `apply=True`.
    """
    if retention_days < 1:
        raise ValueError(f"retention_days must be >= 1, got {retention_days}")

    raw_root = (storage_dir.expanduser().resolve() / "raw").resolve()
    if not raw_root.is_dir():
        return CleanupResult(dry_run=not apply, retention_days=retention_days)

    ref_time = now or datetime.now(UTC)
    cutoff_ts = (ref_time - timedelta(days=retention_days)).timestamp()

    candidates: list[Path] = []
    reclaimed = 0
    deleted = 0

    for entry in sorted(raw_root.rglob("*")):
        resolved = entry.resolve()
        if not resolved.is_relative_to(raw_root):
            continue
        if not resolved.is_file() or resolved.name == ".gitkeep":
            continue
        st = resolved.stat()
        if st.st_mtime < cutoff_ts:
            candidates.append(resolved)
            reclaimed += st.st_size
            if apply:
                resolved.unlink()
                deleted += 1

    if apply:
        # Remove empty date/source subdirectories strictly inside raw_root (never raw_root itself)
        for sub in sorted(raw_root.rglob("*"), reverse=True):
            resolved_sub = sub.resolve()
            if (
                resolved_sub != raw_root
                and resolved_sub.is_relative_to(raw_root)
                and resolved_sub.is_dir()
                and not any(resolved_sub.iterdir())
            ):
                resolved_sub.rmdir()

    return CleanupResult(
        dry_run=not apply,
        retention_days=retention_days,
        candidates=candidates,
        deleted_count=deleted,
        reclaimed_bytes=reclaimed,
    )
