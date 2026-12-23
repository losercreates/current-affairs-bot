"""Hardened HTML-to-PDF conversion powered by WeasyPrint."""

from __future__ import annotations

from pathlib import Path
from typing import Any


class PDFGenerationError(RuntimeError):
    """Raised when WeasyPrint fails to render a PDF document."""


def blocked_url_fetcher(url: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
    """Deny all external network and local file fetches during PDF rendering (SSRF guard)."""
    raise ValueError(f"External or local resource fetch blocked during PDF rendering: {url!r}")


def render_html_to_pdf(html: str, output_path: Path) -> Path:
    """Compile self-contained HTML into a PDF file using WeasyPrint."""
    try:
        from weasyprint import HTML

        output_path.parent.mkdir(parents=True, exist_ok=True)
        HTML(string=html, url_fetcher=blocked_url_fetcher).write_pdf(str(output_path))
        return output_path
    except Exception as exc:
        raise PDFGenerationError(f"Failed to render PDF to {output_path.name}: {exc}") from exc
