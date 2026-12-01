"""Sync cursors per source/space (design doc 9.10 / 10)."""

from __future__ import annotations

from datetime import datetime, timedelta

from rogers_rag.storage.repositories.sqlite_store import SqliteStore

SOURCE = "confluence"
# CQL ``lastmodified`` has minute precision and is evaluated in the *server's* time zone, while
# our cursor is UTC. Re-reading a 24 h window covers any time-zone offset; pages whose version is
# unchanged are skipped cheaply (no body fetch), so the overlap costs only search results.
SAFETY_MARGIN = timedelta(hours=24)


def to_cql_date(iso_timestamp: str) -> str:
    ts = datetime.fromisoformat(iso_timestamp) - SAFETY_MARGIN
    return ts.strftime("%Y/%m/%d %H:%M")


def incremental_cursor(store: SqliteStore, space_key: str) -> str | None:
    state = store.get_sync_state(SOURCE, space_key)
    return state.get("last_incremental_cursor") if state else None


def record_run(store: SqliteStore, space_key: str, run_id: str, status: str, started_at: str,
               full: bool) -> None:
    row = {
        "source": SOURCE,
        "space_key": space_key,
        "last_run_id": run_id,
        "last_run_status": status,
        "last_incremental_cursor": started_at,
    }
    if full:
        row["last_full_sync_at"] = started_at
    store.save_sync_state(row)
    store.conn.commit()
