"""Source adapters for current-affairs websites."""

from app.ingestion.adapters.base import SourceAdapter, get_adapter
from app.ingestion.adapters.insights_ias import InsightsIASAdapter

__all__ = ["InsightsIASAdapter", "SourceAdapter", "get_adapter"]
