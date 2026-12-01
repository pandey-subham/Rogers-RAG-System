"""Fetches everything a page needs beyond its tree position (design doc 4.2 / 4.3)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from rogers_rag.connectors.confluence.client import ConfluenceClient
from rogers_rag.connectors.confluence.parser import IncludedPage
from rogers_rag.connectors.confluence.tree import read_restrictions
from rogers_rag.core.config import ConfluenceSettings
from rogers_rag.core.exceptions import ConnectorError
from rogers_rag.core.logging import get_logger
from rogers_rag.storage.repositories.sqlite_store import SqliteStore, utcnow

log = get_logger(__name__)

_EXTRACTABLE_PREFIXES = ("image/", "application/pdf", "text/csv", "application/vnd.openxmlformats",
                         "application/msword", "application/vnd.ms-", "application/vnd.jgraph")


def payload_hash(payload: dict[str, Any]) -> str:
    material = {
        "title": payload.get("title"),
        "body": ((payload.get("body") or {}).get("storage") or {}).get("value"),
        "labels": labels_of(payload),
        "ancestors": [a.get("id") for a in payload.get("ancestors") or []],
        "status": payload.get("status"),
    }
    raw = json.dumps(material, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def labels_of(payload: dict[str, Any]) -> list[str]:
    labels = ((payload.get("metadata") or {}).get("labels") or {}).get("results") or []
    return sorted(lbl.get("name", "") for lbl in labels if lbl.get("name"))


def raw_page_row(payload: dict[str, Any]) -> dict[str, Any]:
    """Row for ``confluence_raw_page`` – storage XHTML byte-for-byte + API payload without body."""
    history = payload.get("history") or {}
    version = payload.get("version") or {}
    meta = {k: v for k, v in payload.items() if k != "body"}
    return {
        "page_id": str(payload["id"]),
        "version": int(version.get("number") or 0),
        "space_key": (payload.get("space") or {}).get("key"),
        "content_type": payload.get("type", "page"),
        "status": payload.get("status", "current"),
        "title": payload.get("title", ""),
        "storage_xhtml": ((payload.get("body") or {}).get("storage") or {}).get("value", ""),
        "api_payload": meta,
        "labels": labels_of(payload),
        "created_by": _user_key(history.get("createdBy")),
        "updated_by": _user_key(version.get("by")),
        "created_at": history.get("createdDate"),
        "updated_at": version.get("when"),
        "fetched_at": utcnow(),
        "payload_hash": payload_hash(payload),
    }


def _user_key(user: dict[str, Any] | None) -> str | None:
    if not user:
        return None
    return user.get("userKey") or user.get("username") or user.get("accountId")


class ConfluenceLoader:
    def __init__(self, client: ConfluenceClient | None, store: SqliteStore, settings: ConfluenceSettings):
        self.client = client
        self.store = store
        self.settings = settings
        self._retried_users: set[str] = set()
        self._restriction_cache: dict[str, dict[str, list[str]] | None] = {}

    # ------------------------------------------------------------------ pages

    def fetch_page(self, page_id: str) -> dict[str, Any]:
        if self.client is None:
            raise ConnectorError("No Confluence client configured")
        return self.client.get_page(page_id)

    # ------------------------------------------------------------------ users (cached)

    def user_resolver(self) -> Callable[[str], str | None]:
        def resolve(key: str) -> str | None:
            row = self.store.get_user(key)
            if row and row.get("resolved"):
                return row.get("display_name")
            if self.client is None or key in self._retried_users:
                if row is None:
                    self.store.save_user(key, None, resolved=False)
                return None
            self._retried_users.add(key)
            try:
                data = self.client.get_user(key)
                name = data.get("displayName") or data.get("publicName") or data.get("username")
                self.store.save_user(key, name, resolved=bool(name))
                return name
            except ConnectorError:
                self.store.save_user(key, None, resolved=False)
                return None

        return resolve

    # ------------------------------------------------------------------ includes

    def own_restrictions(self, page_id: str) -> dict[str, list[str]] | None:
        if page_id in self._restriction_cache:
            return self._restriction_cache[page_id]
        node = self.store.get_tree_node(page_id)
        if node is not None and "own_restrictions" in node:
            result = node.get("own_restrictions")
        elif self.client is not None:
            result = read_restrictions(self.client.get_restrictions(page_id))
        else:
            result = None
        self._restriction_cache[page_id] = result
        return result

    def include_resolver(self, acl_levels: list[dict[str, list[str]]]) -> Callable[[str, str], IncludedPage | None]:
        """Resolver for include/excerpt-include. Restrictions of the included page and of its
        ancestors are appended to ``acl_levels`` so the including page gets the stricter ACL."""

        def resolve(space: str, title: str) -> IncludedPage | None:
            payload = None
            page_id = self.store.find_page_id(space, title)
            try:
                if self.client is not None:
                    payload = (self.client.get_page(page_id) if page_id
                               else self.client.find_page(space, title))
            except ConnectorError as exc:
                log.warning("Include %s/%s could not be fetched: %s", space, title, exc)
            if payload is None and page_id:
                raw = self.store.get_raw_page(page_id)
                if raw:
                    payload = {"id": page_id, "title": raw["title"],
                               "body": {"storage": {"value": raw["storage_xhtml"]}},
                               **(raw.get("api_payload") or {})}
            if payload is None:
                return None
            for anc in payload.get("ancestors") or []:
                lvl = self.own_restrictions(str(anc["id"]))
                if lvl:
                    acl_levels.append(lvl)
            own = read_restrictions(payload) if "restrictions" in payload else self.own_restrictions(str(payload["id"]))
            if own:
                acl_levels.append(own)
            return IncludedPage(
                page_id=str(payload["id"]),
                title=payload.get("title", title),
                space_key=space,
                storage=((payload.get("body") or {}).get("storage") or {}).get("value", ""),
            )

        return resolve

    # ------------------------------------------------------------------ attachments (inventory)

    def fetch_attachments(self, page_id: str, referenced: set[str]) -> list[dict[str, Any]]:
        if self.client is None:
            return []
        rows = []
        for a in self.client.iter_attachments(page_id):
            ext = a.get("extensions") or {}
            meta = a.get("metadata") or {}
            media_type = ext.get("mediaType") or meta.get("mediaType") or ""
            size = int(ext.get("fileSize") or 0)
            filename = a.get("title", "")
            if size > self.settings.attachment_max_bytes:
                status = "SKIPPED_SIZE"
            elif media_type.startswith(_EXTRACTABLE_PREFIXES) or filename.endswith(".drawio"):
                status = "PENDING"
            else:
                status = "UNSUPPORTED"
            rows.append({
                "attachment_id": str(a["id"]),
                "page_id": page_id,
                "filename": filename,
                "media_type": media_type,
                "size_bytes": size,
                "version": int((a.get("version") or {}).get("number") or 0),
                "download_url": (a.get("_links") or {}).get("download"),
                "referenced_in_body": 1 if filename in referenced else 0,
                "extraction_status": status,
                "extracted_text": None,
                "extraction_method": None,
                "content_hash": None,
            })
        return rows

    # ------------------------------------------------------------------ comments

    def fetch_comments(self, page_id: str) -> list[dict[str, Any]]:
        if self.client is None:
            return []
        rows = []
        for c in self.client.iter_comments(page_id):
            ext = c.get("extensions") or {}
            inline = ext.get("inlineProperties") or {}
            history = c.get("history") or {}
            author = history.get("createdBy") or (c.get("version") or {}).get("by") or {}
            parent = next(
                (str(a["id"]) for a in reversed(c.get("ancestors") or []) if a.get("type") == "comment"),
                None,
            )
            rows.append({
                "comment_id": str(c["id"]),
                "page_id": page_id,
                "parent_comment_id": parent,
                "location": ext.get("location") or "footer",
                "highlighted_text": inline.get("originalSelection"),
                "section_path": [],
                "author": author.get("displayName"),
                "author_key": _user_key(author),
                "storage_xhtml": ((c.get("body") or {}).get("storage") or {}).get("value", ""),
                "resolution": (ext.get("resolution") or {}).get("status") or "open",
                "version": int((c.get("version") or {}).get("number") or 0),
                "created_at": history.get("createdDate") or (c.get("version") or {}).get("when"),
            })
        return rows
