"""Background-job entry points for Confluence ingestion (scheduler / queue wiring comes later)."""

from __future__ import annotations

from typing import Any

from rogers_rag.connectors.confluence.client import ConfluenceClient
from rogers_rag.core.config import load_settings
from rogers_rag.ingestion.pipeline import ConfluenceIngestionPipeline
from rogers_rag.storage.repositories.sqlite_store import SqliteStore


def _run(mode: str) -> list[dict[str, Any]]:
    settings = load_settings()
    store = SqliteStore(settings.storage.resolved_path())
    try:
        with ConfluenceClient(settings.confluence) as client:
            pipeline = ConfluenceIngestionPipeline(settings, store, client)
            reports = []
            for space in pipeline.resolve_spaces():
                report = (pipeline.full_sync(space) if mode == "full"
                          else pipeline.incremental_sync(space))
                reports.append(report.summary())
            return reports
    finally:
        store.close()


def confluence_full_sync() -> list[dict[str, Any]]:
    """Weekly: walk the whole tree, re-index changes, detect deletions."""
    return _run("full")


def confluence_incremental_sync() -> list[dict[str, Any]]:
    """Every N minutes: CQL ``lastmodified`` since the last cursor."""
    return _run("incremental")
