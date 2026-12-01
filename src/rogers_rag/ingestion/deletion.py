"""Deletion of pages that disappeared from Confluence (design doc 5.3.7 / 10)."""

from __future__ import annotations

from rogers_rag.core.logging import get_logger
from rogers_rag.storage.repositories.sqlite_store import SqliteStore, utcnow

log = get_logger(__name__)


def delete_page(store: SqliteStore, page_id: str) -> None:
    """Remove all chunks, links, attachments and comments of a page; keep the raw layer."""
    store.delete_page_data(page_id)
    store.upsert_tree_node({"page_id": page_id, "index_status": "DELETED", "last_seen_at": utcnow()})


def delete_subtree(store: SqliteStore, page_id: str) -> list[str]:
    ids = [page_id] + [d["page_id"] for d in store.descendants(page_id)]
    with store.transaction():
        for pid in ids:
            delete_page(store, pid)
    return ids


def delete_unseen_pages(store: SqliteStore, space_key: str, seen_page_ids: set[str]) -> list[str]:
    """Full sync: every known page of the space not found by the tree walk is gone (trashed,
    deleted, or its parent was deleted) – its whole subtree is unreachable too."""
    gone = [n["page_id"] for n in store.list_tree_nodes(space_key) if n["page_id"] not in seen_page_ids]
    if gone:
        with store.transaction():
            for pid in gone:
                delete_page(store, pid)
        log.info("Space %s: removed %d deleted pages", space_key, len(gone))
    return gone
