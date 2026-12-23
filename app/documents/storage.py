"""Path-traversal-safe storage for daily HTML and PDF briefing documents."""

from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path


def compute_file_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class DocumentStorage:
    """Manages generated HTML and PDF files under `storage/documents/`."""

    def __init__(self, storage_dir: Path) -> None:
        self._storage_dir = storage_dir.expanduser().resolve()
        self._documents_root = (self._storage_dir / "documents").resolve()

    def ensure_root(self) -> None:
        """Ensure `storage/documents/` exists."""
        self._documents_root.mkdir(parents=True, exist_ok=True)

    def resolve_relative(self, relative_path: str) -> Path:
        """Resolve a stored relative path strictly inside `storage/documents/`."""
        target = (self._documents_root / relative_path).resolve()
        if not target.is_relative_to(self._documents_root):
            raise ValueError(f"Path {target} escapes documents root {self._documents_root}")
        return target

    def _build_filename(self, target_date: date, version: int, ext: str) -> str:
        safe_ext = ext.lstrip(".").lower()
        if safe_ext not in {"html", "pdf"}:
            raise ValueError(f"Unsupported document extension: {ext!r}")
        if version < 1:
            raise ValueError(f"Version must be >= 1, got {version}")
        return f"current-affairs-brief-{target_date.isoformat()}-v{version}.{safe_ext}"

    def save_html(self, target_date: date, version: int, html: str) -> tuple[str, Path]:
        """Write rendered HTML and return `(relative_posix_path, absolute_path)`."""
        self.ensure_root()
        filename = self._build_filename(target_date, version, "html")
        rel = f"{target_date.isoformat()}/{filename}"
        target = self.resolve_relative(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html, encoding="utf-8")
        return target.relative_to(self._documents_root).as_posix(), target

    def pdf_target_path(self, target_date: date, version: int) -> tuple[str, Path]:
        """Return `(relative_posix_path, absolute_path)` for a PDF output."""
        self.ensure_root()
        filename = self._build_filename(target_date, version, "pdf")
        rel = f"{target_date.isoformat()}/{filename}"
        target = self.resolve_relative(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target.relative_to(self._documents_root).as_posix(), target

    def read_html(self, relative_path: str) -> str:
        """Read a stored HTML document safely."""
        return self.resolve_relative(relative_path).read_text(encoding="utf-8")
