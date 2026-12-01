"""SQLite repository for the raw / canonical / chunk layers and ingestion bookkeeping."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rogers_rag.domain.document import Chunk
from rogers_rag.storage.models import DDL

_JSON_COLUMNS = {
    "api_payload", "labels", "ancestor_ids", "ancestor_titles", "page_properties",
    "own_restrictions", "effective_acl", "blocks", "references", "stats", "metadata",
    "section_path", "missing_words", "inventory_missing", "dropped_macros", "unknown_macros",
    "incomplete_sections",
}


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for k, v in out.items():
        if k in _JSON_COLUMNS and isinstance(v, str):
            out[k] = json.loads(v)
    return out


class SqliteStore:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(DDL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def _upsert(self, table: str, row: dict[str, Any], replace: bool = True) -> None:
        cols = list(row)
        values = [_dump(row[c]) if c in _JSON_COLUMNS and row[c] is not None else row[c] for c in cols]
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        quoted = ", ".join(f'"{c}"' for c in cols)
        self.conn.execute(
            f"{verb} INTO {table} ({quoted}) VALUES ({', '.join('?' for _ in cols)})", values
        )

    # ------------------------------------------------------------------ raw layer

    def save_raw_page(self, row: dict[str, Any]) -> None:
        self._upsert("confluence_raw_page", row, replace=True)

    def get_raw_page(self, page_id: str, version: int | None = None) -> dict[str, Any] | None:
        if version is None:
            cur = self.conn.execute(
                "SELECT * FROM confluence_raw_page WHERE page_id=? ORDER BY version DESC LIMIT 1",
                (page_id,),
            )
        else:
            cur = self.conn.execute(
                "SELECT * FROM confluence_raw_page WHERE page_id=? AND version=?", (page_id, version)
            )
        return _row(cur.fetchone())

    # ------------------------------------------------------------------ page tree

    def upsert_tree_node(self, row: dict[str, Any]) -> None:
        existing = self.get_tree_node(row["page_id"]) or {}
        merged = {**existing, **row}
        self._upsert("confluence_page_tree", merged)

    def get_tree_node(self, page_id: str) -> dict[str, Any] | None:
        cur = self.conn.execute("SELECT * FROM confluence_page_tree WHERE page_id=?", (page_id,))
        return _row(cur.fetchone())

    def list_tree_nodes(self, space_key: str | None = None, include_deleted: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM confluence_page_tree WHERE 1=1"
        args: list[Any] = []
        if space_key:
            sql += " AND space_key=?"
            args.append(space_key)
        if not include_deleted:
            sql += " AND COALESCE(index_status,'') != 'DELETED'"
        sql += " ORDER BY depth, parent_id, position"
        return [_row(r) for r in self.conn.execute(sql, args)]  # type: ignore[misc]

    def find_page_id(self, space_key: str, title: str) -> str | None:
        cur = self.conn.execute(
            "SELECT page_id FROM confluence_page_tree WHERE space_key=? AND title=? "
            "AND COALESCE(index_status,'') != 'DELETED'", (space_key, title)
        )
        r = cur.fetchone()
        return r["page_id"] if r else None

    def descendants(self, page_id: str) -> list[dict[str, Any]]:
        like = f'%"{page_id}"%'
        cur = self.conn.execute(
            "SELECT * FROM confluence_page_tree WHERE ancestor_ids LIKE ? "
            "AND COALESCE(index_status,'') != 'DELETED' ORDER BY depth, position", (like,)
        )
        return [_row(r) for r in cur]  # type: ignore[misc]

    # ------------------------------------------------------------------ canonical + chunks

    def save_canonical(self, row: dict[str, Any]) -> None:
        self._upsert("canonical_document", row)

    def get_canonical(self, document_id: str) -> dict[str, Any] | None:
        cur = self.conn.execute("SELECT * FROM canonical_document WHERE document_id=?", (document_id,))
        return _row(cur.fetchone())

    def delete_chunks(self, *, document_id: str | None = None, document_prefix: str | None = None,
                      page_id: str | None = None) -> None:
        if document_id:
            self.conn.execute("DELETE FROM chunk WHERE document_id=?", (document_id,))
        if document_prefix:
            self.conn.execute("DELETE FROM chunk WHERE document_id LIKE ?", (document_prefix + "%",))
        if page_id:
            self.conn.execute("DELETE FROM chunk WHERE page_id=?", (page_id,))

    def insert_chunks(self, chunks: list[Chunk]) -> None:
        now = utcnow()
        for c in chunks:
            self._upsert("chunk", {
                "chunk_id": c.chunk_id,
                "document_id": c.document_id,
                "source": c.metadata.get("source"),
                "page_id": c.metadata.get("page_id"),
                "version": c.metadata.get("version"),
                "idx": c.index,
                "text": c.text,
                "body": c.body,
                "start_offset": c.start,
                "end_offset": c.end,
                "token_count": c.token_count,
                "content_hash": c.content_hash,
                "metadata": c.metadata,
                "generated": 1 if c.metadata.get("generated") else 0,
                "embedding_status": "PENDING",
                "created_at": now,
            })

    def iter_chunks(self, *, page_id: str | None = None, space_key: str | None = None,
                    embedding_status: str | None = None) -> Iterator[dict[str, Any]]:
        sql = "SELECT * FROM chunk WHERE 1=1"
        args: list[Any] = []
        if page_id:
            sql += " AND page_id=?"
            args.append(page_id)
        if space_key:
            sql += " AND json_extract(metadata, '$.space_key')=?"
            args.append(space_key)
        if embedding_status:
            sql += " AND embedding_status=?"
            args.append(embedding_status)
        sql += " ORDER BY page_id, document_id, idx"
        for r in self.conn.execute(sql, args):
            yield _row(r)  # type: ignore[misc]

    def count_chunks(self) -> dict[str, int]:
        cur = self.conn.execute("SELECT embedding_status, COUNT(*) n FROM chunk GROUP BY embedding_status")
        return {r["embedding_status"]: r["n"] for r in cur}

    # ------------------------------------------------------------------ links / attachments / comments

    def replace_links(self, page_id: str, links: list[dict[str, Any]]) -> None:
        self.conn.execute(
            "DELETE FROM confluence_page_link WHERE from_page_id=? AND link_type NOT IN ('parent','child')",
            (page_id,),
        )
        for link in links:
            self._upsert("confluence_page_link", {"from_page_id": page_id, **link}, replace=False)

    def replace_tree_links(self, page_id: str, parent_id: str | None, child_ids: list[str]) -> None:
        self.conn.execute(
            "DELETE FROM confluence_page_link WHERE from_page_id=? AND link_type IN ('parent','child')",
            (page_id,),
        )
        rows = ([{"link_type": "parent", "target": parent_id, "target_page_id": parent_id}]
                if parent_id else [])
        rows += [{"link_type": "child", "target": c, "target_page_id": c} for c in child_ids]
        for r in rows:
            self._upsert("confluence_page_link", {"from_page_id": page_id, "resolved": 1, **r}, replace=False)

    def replace_attachments(self, page_id: str, rows: list[dict[str, Any]]) -> None:
        self.conn.execute("DELETE FROM confluence_attachment WHERE page_id=?", (page_id,))
        for r in rows:
            self._upsert("confluence_attachment", r)

    def list_attachments(self, page_id: str) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM confluence_attachment WHERE page_id=?", (page_id,))
        return [_row(r) for r in cur]  # type: ignore[misc]

    def replace_comments(self, page_id: str, rows: list[dict[str, Any]]) -> None:
        self.conn.execute("DELETE FROM confluence_comment WHERE page_id=?", (page_id,))
        for r in rows:
            self._upsert("confluence_comment", r)

    def list_comments(self, page_id: str) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM confluence_comment WHERE page_id=? ORDER BY created_at", (page_id,)
        )
        return [_row(r) for r in cur]  # type: ignore[misc]

    # ------------------------------------------------------------------ users

    def get_user(self, key: str) -> dict[str, Any] | None:
        cur = self.conn.execute("SELECT * FROM confluence_user WHERE user_key=?", (key,))
        return _row(cur.fetchone())

    def save_user(self, key: str, display_name: str | None, resolved: bool) -> None:
        self._upsert("confluence_user", {"user_key": key, "display_name": display_name,
                                         "resolved": 1 if resolved else 0, "fetched_at": utcnow()})

    # ------------------------------------------------------------------ deletion

    def delete_page_data(self, page_id: str) -> None:
        """Remove every derived record of a page (chunks, links, attachments, comments)."""
        self.conn.execute("DELETE FROM chunk WHERE page_id=?", (page_id,))
        self.conn.execute("DELETE FROM canonical_document WHERE page_id=?", (page_id,))
        self.conn.execute("DELETE FROM confluence_page_link WHERE from_page_id=?", (page_id,))
        self.conn.execute("DELETE FROM confluence_attachment WHERE page_id=?", (page_id,))
        self.conn.execute("DELETE FROM confluence_comment WHERE page_id=?", (page_id,))

    # ------------------------------------------------------------------ runs, audit, sync state

    def start_run(self, run_id: str, source: str, mode: str, space_key: str) -> None:
        self._upsert("ingestion_run", {"run_id": run_id, "source": source, "mode": mode,
                                       "space_key": space_key, "started_at": utcnow(),
                                       "status": "RUNNING", "stats": {}})
        self.conn.commit()

    def finish_run(self, run_id: str, status: str, stats: dict[str, Any]) -> None:
        self.conn.execute(
            "UPDATE ingestion_run SET finished_at=?, status=?, stats=? WHERE run_id=?",
            (utcnow(), status, _dump(stats), run_id),
        )
        self.conn.commit()

    def get_run(self, run_id: str | None = None) -> dict[str, Any] | None:
        if run_id:
            cur = self.conn.execute("SELECT * FROM ingestion_run WHERE run_id=?", (run_id,))
        else:
            cur = self.conn.execute("SELECT * FROM ingestion_run ORDER BY started_at DESC LIMIT 1")
        return _row(cur.fetchone())

    def save_audit(self, row: dict[str, Any]) -> None:
        self._upsert("ingestion_audit", {**row, "created_at": utcnow()})

    def list_audit(self, run_id: str) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM ingestion_audit WHERE run_id=? ORDER BY page_id", (run_id,))
        return [_row(r) for r in cur]  # type: ignore[misc]

    def get_sync_state(self, source: str, space_key: str) -> dict[str, Any] | None:
        cur = self.conn.execute("SELECT * FROM sync_state WHERE source=? AND space_key=?", (source, space_key))
        return _row(cur.fetchone())

    def save_sync_state(self, row: dict[str, Any]) -> None:
        existing = self.get_sync_state(row["source"], row["space_key"]) or {}
        self._upsert("sync_state", {**existing, **row})
