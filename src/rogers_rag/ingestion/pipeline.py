"""Confluence ingestion pipeline up to the "chunks ready for embedding" stage.

    walk tree → fetch page → raw layer → parse → check 1 → chunk → check 2 → inventory (check 3)
    → persist canonical doc, chunks (embedding_status=PENDING), links, attachments, comments
    → directory chunks → deletions → tree completeness (check 4) → audit + sync state

Embedding / vector-store upload is a separate later stage that consumes ``chunk`` rows with
``embedding_status='PENDING'``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Any

from rogers_rag.connectors.confluence.client import ConfluenceClient
from rogers_rag.connectors.confluence.loader import ConfluenceLoader, raw_page_row
from rogers_rag.connectors.confluence.markup import plain
from rogers_rag.connectors.confluence.parser import (
    PARSER_VERSION,
    ConfluenceStorageParser,
    ParseContext,
)
from rogers_rag.connectors.confluence.tree import (
    PageNode,
    classify,
    effective_acl,
    in_scope,
    read_restrictions,
    walk_space,
)
from rogers_rag.core.config import Settings, SpaceSettings
from rogers_rag.core.exceptions import NotFoundError
from rogers_rag.core.logging import get_logger
from rogers_rag.domain.document import (
    Block,
    Chunk,
    ParseStats,
    References,
    SourceDocument,
    StructuredDocument,
)
from rogers_rag.ingestion import checks
from rogers_rag.ingestion.chunking import StructuredChunker, build_directory_chunks
from rogers_rag.ingestion.deletion import delete_subtree, delete_unseen_pages
from rogers_rag.ingestion.sync_state import incremental_cursor, record_run, to_cql_date
from rogers_rag.storage.repositories.sqlite_store import SqliteStore, utcnow

log = get_logger(__name__)

INDEXED, PARTIAL, FAILED = "INDEXED", "PARTIAL", "FAILED"
EXCLUDED, SKIPPED = "EXCLUDED", "SKIPPED_UNCHANGED"
_OK_STATUSES = {INDEXED, PARTIAL, EXCLUDED}


@dataclass
class RunReport:
    run_id: str
    mode: str
    space_key: str
    status: str = "OK"
    statuses: dict[str, str] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    chunks_written: int = 0
    directory_chunks: int = 0
    tree_check: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for s in self.statuses.values():
            counts[s] = counts.get(s, 0) + 1
        return {
            "run_id": self.run_id, "mode": self.mode, "space_key": self.space_key,
            "status": self.status, "pages": len(self.statuses), "by_status": counts,
            "deleted": len(self.deleted), "chunks_written": self.chunks_written,
            "directory_chunks": self.directory_chunks, "tree_check": self.tree_check,
        }


def _hash(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _content_words(doc: StructuredDocument) -> int:
    return sum(len(plain(b.markdown).split()) for b in doc.blocks if b.kind != "heading")


class ConfluenceIngestionPipeline:
    def __init__(self, settings: Settings, store: SqliteStore, client: ConfluenceClient | None = None):
        self.settings = settings
        self.cs = settings.confluence
        self.store = store
        self.client = client
        self.loader = ConfluenceLoader(client, store, self.cs)
        self.parser = ConfluenceStorageParser()
        self.chunker = StructuredChunker(settings.chunking)

    # ================================================================== runs

    def resolve_spaces(self, only: str | None = None) -> list[SpaceSettings]:
        """Configured spaces, plus every visible global space when ``spaces: all``."""
        if only:
            return [self.cs.space(only)]
        discovered: list[str] = []
        if self.cs.discover_spaces:
            if self.client is not None:
                discovered = [s["key"] for s in self.client.iter_spaces()]
            else:  # offline (reparse): every space already in the local DB
                discovered = sorted({n["space_key"] for n in self.store.list_tree_nodes()
                                     if n.get("space_key")})
        return self.cs.resolve_spaces(discovered)

    def full_sync(self, space: SpaceSettings, force: bool = False) -> RunReport:
        """Walk the whole tree, (re)index changed pages, detect deletions."""
        if self.client is None:
            raise ValueError("full_sync needs a Confluence client")
        report, started = self._start("full", space.key)
        nodes = walk_space(self.client, space, self.cs)
        if space.include_blogposts:
            nodes += self._blog_nodes(space)
        for node in nodes:
            report.statuses[node.page_id] = self._safe_process(node, report, space, force)
        report.deleted = delete_unseen_pages(self.store, space.key, {n.page_id for n in nodes})
        return self._finish(report, space, started, {n.page_id for n in nodes}, full=True)

    def incremental_sync(self, space: SpaceSettings) -> RunReport:
        """Re-index pages modified since the last cursor (CQL ``lastmodified``)."""
        if self.client is None:
            raise ValueError("incremental_sync needs a Confluence client")
        cursor = incremental_cursor(self.store, space.key)
        if cursor is None:
            log.info("Space %s has no sync cursor yet – running a full sync", space.key)
            return self.full_sync(space)
        report, started = self._start("incremental", space.key)
        seen: set[str] = set()
        for item in self.client.search_changed(space.key, to_cql_date(cursor), space.include_blogposts):
            page_id = str(item["id"])
            if "ancestors" in item and not in_scope(
                space, page_id, (str(a["id"]) for a in item["ancestors"])
            ):
                report.deleted += self._drop_out_of_scope(page_id)
                continue
            seen.add(page_id)
            existing = self.store.get_tree_node(page_id)
            version = int((item.get("version") or {}).get("number") or 0)
            if (existing and existing.get("indexed_version") == version
                    and existing.get("indexed_parser_version") == PARSER_VERSION
                    and existing.get("index_status") in _OK_STATUSES):
                report.statuses[page_id] = SKIPPED
                self._audit(report.run_id, page_id, version, existing.get("title"), SKIPPED)
                continue
            try:
                payload = self.client.get_page(page_id)
            except NotFoundError:
                report.deleted += delete_subtree(self.store, page_id)
                report.statuses[page_id] = "DELETED"
                continue
            node = self._node_from_payload(payload, space)
            if not in_scope(space, page_id, node.ancestor_ids):
                seen.discard(page_id)
                report.deleted += self._drop_out_of_scope(page_id)
                continue
            moved = bool(existing) and (
                tuple(existing.get("ancestor_ids") or ()) != node.ancestor_ids
                or existing.get("title") != node.title
                or (existing.get("own_restrictions") or None) != node.own_restrictions
            )
            report.statuses[page_id] = self._safe_process(node, report, space, False, payload)
            if moved:
                for desc in self.store.descendants(page_id):
                    seen.add(desc["page_id"])
                    report.statuses[desc["page_id"]] = self._reindex_from_raw(desc, report, space, True)
        return self._finish(report, space, started, seen, full=False)

    def _drop_out_of_scope(self, page_id: str) -> list[str]:
        """A page moved out of the configured sub-trees: remove it (and its sub-tree) if indexed."""
        existing = self.store.get_tree_node(page_id)
        if existing and existing.get("index_status") != "DELETED":
            return delete_subtree(self.store, page_id)
        return []

    def reparse(self, space: SpaceSettings, page_ids: list[str] | None = None) -> RunReport:
        """Rebuild canonical docs + chunks from the raw layer only (no Confluence calls)."""
        report, started = self._start("reparse", space.key)
        rows = self.store.list_tree_nodes(space.key)
        if page_ids:
            rows = [r for r in rows if r["page_id"] in set(page_ids)]
        for row in rows:
            report.statuses[row["page_id"]] = self._reindex_from_raw(row, report, space, True)
        return self._finish(report, space, started, {r["page_id"] for r in rows}, full=False,
                            update_cursor=False)

    def _start(self, mode: str, space_key: str) -> tuple[RunReport, str]:
        run_id = f"{mode}-{space_key}-{uuid.uuid4().hex[:12]}"
        self.store.start_run(run_id, "confluence", mode, space_key)
        log.info("Run %s started", run_id)
        return RunReport(run_id, mode, space_key), utcnow()

    def _finish(self, report: RunReport, space: SpaceSettings, started: str, seen: set[str],
                full: bool, update_cursor: bool = True) -> RunReport:
        report.directory_chunks = self.rebuild_directories(space)
        tree = checks.tree_completeness(seen, report.statuses)
        report.tree_check = tree.details
        failed = any(s == FAILED for s in report.statuses.values())
        report.status = "OK" if tree.ok and not failed else "INCOMPLETE"
        self.store.finish_run(report.run_id, report.status, report.summary())
        if update_cursor:
            record_run(self.store, space.key, report.run_id, report.status, started, full)
        log.info("Run %s finished: %s", report.run_id, report.summary())
        return report

    def _safe_process(self, node: PageNode, report: RunReport, space: SpaceSettings,
                      force: bool, payload: dict[str, Any] | None = None) -> str:
        """One failing page never stops the run (design doc 10)."""
        try:
            return self._process_node(node, report, space, force, payload)
        except Exception as exc:
            log.exception("Page %s failed", node.page_id)
            self.store.conn.rollback()
            self.store.upsert_tree_node({"page_id": node.page_id, "index_status": FAILED})
            self._audit(report.run_id, node.page_id, node.version, node.title, FAILED,
                        error=f"{type(exc).__name__}: {exc}")
            self.store.conn.commit()
            return FAILED

    # ------------------------------------------------------------------ node construction

    def _blog_nodes(self, space: SpaceSettings) -> list[PageNode]:
        assert self.client is not None
        nodes = []
        for pos, item in enumerate(self.client.iter_blogposts(space.key)):
            node = PageNode(page_id=str(item["id"]), title=item.get("title", ""), space_key=space.key,
                            content_type="blogpost", status=item.get("status", "current"),
                            version=int((item.get("version") or {}).get("number") or 0), position=pos,
                            url=self.cs.base_url + (item.get("_links") or {}).get("webui", ""))
            node.own_restrictions = read_restrictions(item)
            node.restriction_levels = [node.own_restrictions] if node.own_restrictions else []
            nodes.append(node)
        return nodes

    def _node_from_payload(self, payload: dict[str, Any], space: SpaceSettings) -> PageNode:
        ancestors = payload.get("ancestors") or []
        page_id = str(payload["id"])
        parent_id = str(ancestors[-1]["id"]) if ancestors else None
        existing = self.store.get_tree_node(page_id) or {}
        position = existing.get("position") or 0
        if parent_id and existing.get("parent_id") != parent_id and self.client is not None:
            children = [str(c["id"]) for c in self.client.iter_child_pages(parent_id)]
            position = children.index(page_id) if page_id in children else len(children)
        levels: list[dict[str, list[str]]] = []
        for anc in ancestors:
            lvl = self.loader.own_restrictions(str(anc["id"]))
            if lvl:
                levels.append(lvl)
        own = read_restrictions(payload)
        node = PageNode(
            page_id=page_id,
            title=payload.get("title", ""),
            space_key=space.key,
            content_type=payload.get("type", "page"),
            status=payload.get("status", "current"),
            version=int((payload.get("version") or {}).get("number") or 0),
            parent_id=parent_id,
            ancestor_ids=tuple(str(a["id"]) for a in ancestors),
            ancestor_titles=tuple(a.get("title", "") for a in ancestors),
            depth=len(ancestors),
            position=position,
            child_ids=[c["page_id"] for c in self.store.list_tree_nodes(space.key)
                       if c.get("parent_id") == page_id],
            own_restrictions=own,
            restriction_levels=levels + ([own] if own else []),
            url=self.cs.base_url + ((payload.get("_links") or {}).get("webui") or ""),
        )
        node.page_kind, node.epic_key = classify(node.title, node.ancestor_titles, space.rules)
        return node

    def _node_from_row(self, row: dict[str, Any], space: SpaceSettings) -> PageNode:
        """Rebuild a node from the stored tree, re-deriving ancestors from the (updated) parent."""
        parent = self.store.get_tree_node(row["parent_id"]) if row.get("parent_id") else None
        own = row.get("own_restrictions")
        if parent:
            ancestor_ids = tuple(parent.get("ancestor_ids") or ()) + (parent["page_id"],)
            ancestor_titles = tuple(parent.get("ancestor_titles") or ()) + (parent.get("title") or "",)
            parent_levels = list((parent.get("effective_acl") or {}).get("levels") or [])
        else:
            # Root page, or root of a configured sub-tree whose parent is not ingested: keep the
            # inherited restriction levels recorded at the last walk.
            ancestor_ids = tuple(row.get("ancestor_ids") or ())
            ancestor_titles = tuple(row.get("ancestor_titles") or ())
            parent_levels = list((row.get("effective_acl") or {}).get("levels") or [])
            if own in parent_levels:
                parent_levels.pop(len(parent_levels) - 1 - parent_levels[::-1].index(own))
        node = PageNode(
            page_id=row["page_id"], title=row.get("title") or "", space_key=row.get("space_key") or "",
            content_type=row.get("content_type") or "page", status=row.get("status") or "current",
            version=int(row.get("version") or 0), parent_id=row.get("parent_id"),
            ancestor_ids=ancestor_ids, ancestor_titles=ancestor_titles, depth=len(ancestor_ids),
            position=int(row.get("position") or 0),
            child_ids=[c["page_id"] for c in self.store.list_tree_nodes(row.get("space_key"))
                       if c.get("parent_id") == row["page_id"]],
            own_restrictions=own, restriction_levels=parent_levels + ([own] if own else []),
            url=row.get("url") or "",
        )
        node.page_kind, node.epic_key = classify(node.title, node.ancestor_titles, space.rules)
        return node

    def _reindex_from_raw(self, row: dict[str, Any], report: RunReport, space: SpaceSettings,
                          force: bool) -> str:
        raw = self.store.get_raw_page(row["page_id"])
        node = self._node_from_row(row, space)
        if raw is None:
            self._audit(report.run_id, node.page_id, node.version, node.title, SKIPPED,
                        error="no raw page stored")
            return row.get("index_status") or SKIPPED
        try:
            self._register_node(node, space)
            if (status := self._exclusion(node, report, space)) is not None:
                return status
            return self._index(node, raw, report, space, fetch_extras=False)
        except Exception as exc:
            log.exception("Re-index of page %s failed", node.page_id)
            self.store.conn.rollback()
            self._audit(report.run_id, node.page_id, node.version, node.title, FAILED,
                        error=f"{type(exc).__name__}: {exc}")
            self.store.conn.commit()
            return FAILED

    # ================================================================== per page

    def _register_node(self, node: PageNode, space: SpaceSettings) -> None:
        base = effective_acl(node.restriction_levels, space.acl_groups)
        existing = self.store.get_tree_node(node.page_id) or {}
        acl = existing.get("effective_acl") or {}
        levels = acl.get("levels") or []
        # Keep stricter include-derived levels from the last indexing if the base is unchanged.
        if not (levels[: len(base["levels"])] == base["levels"] and acl.get("restricted") == bool(levels)):
            acl = base
        self.store.upsert_tree_node({
            "page_id": node.page_id, "space_key": node.space_key, "parent_id": node.parent_id,
            "ancestor_ids": list(node.ancestor_ids), "ancestor_titles": list(node.ancestor_titles),
            "depth": node.depth, "position": node.position, "children_count": len(node.child_ids),
            "title": node.title, "content_type": node.content_type, "status": node.status,
            "url": node.url, "version": node.version, "page_kind": node.page_kind,
            "epic_key": node.epic_key, "own_restrictions": node.own_restrictions,
            "effective_acl": acl, "last_seen_at": utcnow(),
        })
        self.store.replace_tree_links(node.page_id, node.parent_id, node.child_ids)
        self.store.conn.commit()

    def _context_hash(self, node: PageNode, space: SpaceSettings) -> str:
        """Everything outside the page body that ends up in chunk labels / metadata."""
        kind, epic = classify(node.title, node.ancestor_titles, space.rules)
        canon = self.store.get_canonical(f"confluence:{node.page_id}") or {}
        include_versions = []
        for inc in (canon.get("references") or {}).get("includes", []):
            target = self.store.get_tree_node(inc["page_id"]) if inc.get("page_id") else None
            include_versions.append([inc.get("page_id"), (target or {}).get("version")])
        return _hash([node.title, node.ancestor_ids, node.ancestor_titles, kind, epic, node.url,
                      effective_acl(node.restriction_levels, space.acl_groups), include_versions])

    def _process_node(self, node: PageNode, report: RunReport, space: SpaceSettings, force: bool,
                      payload: dict[str, Any] | None = None) -> str:
        self._register_node(node, space)
        if (status := self._exclusion(node, report, space)) is not None:
            return status
        existing = self.store.get_tree_node(node.page_id) or {}
        if (not force and existing.get("indexed_version") == node.version
                and existing.get("indexed_parser_version") == PARSER_VERSION
                and existing.get("indexed_context_hash") == self._context_hash(node, space)
                and existing.get("index_status") in _OK_STATUSES):
            self._audit(report.run_id, node.page_id, node.version, node.title, SKIPPED)
            self.store.conn.commit()
            return SKIPPED
        if payload is None:
            try:
                payload = self.loader.fetch_page(node.page_id)
            except NotFoundError:
                report.deleted += delete_subtree(self.store, node.page_id)
                return "DELETED"
        if payload.get("status") == "trashed":
            report.deleted += delete_subtree(self.store, node.page_id)
            return "DELETED"
        raw = raw_page_row(payload)
        self.store.save_raw_page(raw)
        self.store.conn.commit()
        node.version = raw["version"]
        return self._index(node, raw, report, space, fetch_extras=True)

    def _exclusion(self, node: PageNode, report: RunReport, space: SpaceSettings) -> str | None:
        if node.page_kind == "template":
            return self._exclude(node, report, space, "template page")
        if reason := space.rules.exclusion_reason(node.title):
            return self._exclude(node, report, space, reason)
        if node.status == "archived" and not self.cs.include_archived:
            return self._exclude(node, report, space, "archived page")
        if node.status == "draft":
            return self._exclude(node, report, space, "draft page")
        return None

    def _exclude(self, node: PageNode, report: RunReport, space: SpaceSettings, reason: str) -> str:
        doc_id = f"confluence:{node.page_id}"
        with self.store.transaction():
            self.store.delete_chunks(document_id=doc_id)
            self.store.delete_chunks(document_prefix=f"{doc_id}:comment:")
            self.store.upsert_tree_node({
                "page_id": node.page_id, "index_status": EXCLUDED, "indexed_version": node.version,
                "indexed_parser_version": PARSER_VERSION,
                "indexed_context_hash": self._context_hash(node, space),
            })
            self._audit(report.run_id, node.page_id, node.version, node.title, EXCLUDED, error=reason)
        return EXCLUDED

    def _fail(self, node: PageNode, report: RunReport, version: int, error: str, **audit: Any) -> str:
        """Keep the last good chunks in the index; record why this version failed."""
        with self.store.transaction():
            self.store.upsert_tree_node({"page_id": node.page_id, "index_status": FAILED})
            self._audit(report.run_id, node.page_id, version, node.title, FAILED, error=error, **audit)
        log.error("Page %s (%s) FAILED: %s", node.page_id, node.title, error)
        return FAILED

    def _index(self, node: PageNode, raw: dict[str, Any], report: RunReport, space: SpaceSettings,
               fetch_extras: bool) -> str:
        page_id, version = node.page_id, int(raw["version"])
        storage = raw.get("storage_xhtml") or ""
        include_levels: list[dict[str, list[str]]] = []
        ctx = ParseContext(
            page_title=node.title, space_key=node.space_key,
            user_resolver=self.loader.user_resolver(),
            include_resolver=self.loader.include_resolver(include_levels),
            include_max_depth=self.cs.include_max_depth,
            jira_project_keys=self.cs.jira_project_keys,
        )
        doc = self.parser.parse(storage, ctx)
        labels = tuple(raw.get("labels") or ())
        node.page_kind, node.epic_key = classify(
            node.title, node.ancestor_titles, space.rules, _content_words(doc),
            doc.stats.report_macros, labels,
        )
        acl = effective_acl(node.restriction_levels + include_levels, space.acl_groups)
        source = SourceDocument(
            source="confluence", source_id=page_id, title=node.title, url=node.url, content=storage,
            version=version, space_key=node.space_key,
            content_type=raw.get("content_type") or node.content_type,
            status=raw.get("status") or node.status, ancestors=node.ancestor_titles,
            ancestor_ids=node.ancestor_ids, epic_key=node.epic_key, page_kind=node.page_kind,
            labels=tuple(raw.get("labels") or ()), acl_groups=tuple(acl["groups"]),
            acl_users=tuple(acl["users"]), author=raw.get("created_by"),
            created_at=raw.get("created_at"), updated_at=raw.get("updated_at"),
        )
        self.store.upsert_tree_node({
            "page_id": page_id, "page_kind": node.page_kind, "epic_key": node.epic_key,
            "page_summary": doc.stats.page_summary, "page_properties": doc.stats.page_properties,
            "effective_acl": acl, "version": version,
        })
        exclude_reason = (
            "template page (label)" if node.page_kind == "template"
            else space.rules.exclusion_reason(node.title, labels)
            or ("dashboard page (index_dashboards=false)"
                if node.page_kind == "dashboard" and not space.rules.index_dashboards else None)
        )
        if exclude_reason:
            node.version = version
            return self._exclude(node, report, space, exclude_reason)

        words = checks.word_audit(storage, doc)
        if not words.ok:
            return self._fail(node, report, version, "word audit failed", doc=doc, words=words)
        chunks = self.chunker.chunk(doc, source, jira_project_keys=self.cs.jira_project_keys)
        coverage = checks.coverage_check(doc, chunks)
        too_big = [c.chunk_id for c in chunks if c.token_count > self.settings.chunking.max_tokens]
        if not coverage.ok or too_big:
            error = "coverage check failed" if not coverage.ok else f"chunks over max_tokens: {too_big}"
            return self._fail(node, report, version, error, doc=doc, words=words, coverage=coverage)

        attachments: list[dict[str, Any]] | None = None
        comments: list[dict[str, Any]] | None = None
        if fetch_extras and self.client is not None:
            if self.cs.fetch_attachments:
                attachments = self.loader.fetch_attachments(page_id, set(doc.references.attachments))
            if self.cs.fetch_comments:
                comments = self.loader.fetch_comments(page_id)
        stored_attachments = attachments if attachments is not None else (
            self.store.list_attachments(page_id) if self.cs.fetch_attachments else None)
        comment_rows = comments if comments is not None else self.store.list_comments(page_id)
        comment_chunks = self._comment_chunks(source, doc, comment_rows)
        links = self._links(doc, chunks)
        inventory = checks.inventory_check(
            doc,
            attachment_names=({a["filename"] for a in stored_attachments}
                              if stored_attachments is not None else None),
            recorded_users={k for k in doc.references.users if self.store.get_user(k)},
            recorded_link_targets={ln["target"] for ln in links if ln["link_type"] == "page_link"},
        )
        status = INDEXED if inventory.ok else PARTIAL

        with self.store.transaction():
            self.store.save_canonical({
                "document_id": source.document_id, "page_id": page_id, "version": version,
                "parser_version": PARSER_VERSION, "markdown": doc.markdown,
                "blocks": [_asdict(b) for b in doc.blocks],
                "references": _asdict(doc.references), "stats": _asdict(doc.stats),
                "created_at": utcnow(),
            })
            # Old chunks are replaced only now – after every check passed (no empty window).
            self.store.delete_chunks(document_id=source.document_id)
            self.store.delete_chunks(document_prefix=f"{source.document_id}:comment:")
            self.store.insert_chunks(chunks + comment_chunks)
            self.store.replace_links(page_id, links)
            if attachments is not None:
                self.store.replace_attachments(page_id, attachments)
            if comments is not None:
                self.store.replace_comments(page_id, comments)
            self.store.upsert_tree_node({
                "page_id": page_id, "index_status": status, "indexed_version": version,
                "indexed_parser_version": PARSER_VERSION,
                "indexed_context_hash": self._context_hash(node, space),
            })
            self._audit(report.run_id, page_id, version, node.title, status, doc=doc, words=words,
                        coverage=coverage, inventory=inventory, chunks=chunks + comment_chunks)
        report.chunks_written += len(chunks) + len(comment_chunks)
        log.info("Page %s (%s) %s: %d chunks, %d comment chunks", page_id, node.title, status,
                 len(chunks), len(comment_chunks))
        return status

    # ------------------------------------------------------------------ comments (6.15)

    @staticmethod
    def _section_of(doc: StructuredDocument, text: str) -> list[str]:
        needle = " ".join(text.split())[:80]
        if not needle:
            return []
        for b in doc.blocks:
            if needle in " ".join(plain(b.markdown).split()):
                return list(b.heading_path)
        return []

    def _comment_chunks(self, source: SourceDocument, doc: StructuredDocument,
                        rows: list[dict[str, Any]]) -> list[Chunk]:
        by_id = {r["comment_id"]: r for r in rows}
        replies: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            if r.get("parent_comment_id") in by_id:
                replies.setdefault(r["parent_comment_id"], []).append(r)
        roots = sorted((r for r in rows if r.get("parent_comment_id") not in by_id),
                       key=lambda r: r.get("created_at") or "")
        out: list[Chunk] = []
        for root in roots:
            thread: list[dict[str, Any]] = []
            stack = [root]
            while stack:
                cur = stack.pop(0)
                thread.append(cur)
                stack = sorted(replies.get(cur["comment_id"], []),
                               key=lambda r: r.get("created_at") or "") + stack
            section = (self._section_of(doc, root.get("highlighted_text") or "")
                       if root.get("location") == "inline" else [])
            for r in thread:
                r["section_path"] = section
            if root.get("resolution") == "resolved" and not self.cs.include_resolved_comments:
                continue
            cdoc = self._thread_doc(root, thread, tuple(section))
            if not cdoc.blocks:
                continue
            author = root.get("author") or root.get("author_key") or "unknown user"
            date = (root.get("created_at") or "")[:10]
            out.extend(self.chunker.chunk(
                cdoc, source,
                document_id=f"{source.document_id}:comment:{root['comment_id']}",
                label_title=f"Comment on {source.title} by @{author}" + (f" on {date}" if date else ""),
                extra_metadata={
                    "content_type": "comment", "comment_id": root["comment_id"],
                    "comment_location": root.get("location"), "resolution": root.get("resolution"),
                    "highlighted_text": root.get("highlighted_text"),
                },
            ))
        return out

    def _thread_doc(self, root: dict[str, Any], thread: list[dict[str, Any]],
                    section: tuple[str, ...]) -> StructuredDocument:
        blocks: list[Block] = []
        refs = References()
        if root.get("highlighted_text"):
            blocks.append(Block("paragraph", f'Highlighted text: "{root["highlighted_text"]}"',
                                heading_path=section, glue_next=True))
        for c in thread:
            parsed = self.parser.parse(
                c.get("storage_xhtml") or "",
                ParseContext(user_resolver=self.loader.user_resolver(),
                             jira_project_keys=self.cs.jira_project_keys),
            )
            if not parsed.blocks:
                continue
            who = c.get("author") or c.get("author_key") or "unknown user"
            when = (c.get("created_at") or "")[:10]
            reply = ", reply" if c is not root else ""
            blocks.append(Block("paragraph", f"**@{who}** ({when}{reply}):", heading_path=section,
                                glue_next=True))
            for b in parsed.blocks:
                b.heading_path = section + b.heading_path
                blocks.append(b)
            refs.users += [u for u in parsed.references.users if u not in refs.users]
            refs.user_names.update(parsed.references.user_names)
            refs.jira_keys += [k for k in parsed.references.jira_keys if k not in refs.jira_keys]
            refs.attachments += parsed.references.attachments
        if blocks and blocks[-1].glue_next:
            blocks[-1].glue_next = False
        offsets, pos = [], 0
        for b in blocks:
            offsets.append(pos)
            pos += len(b.markdown) + 2
        return StructuredDocument("\n\n".join(b.markdown for b in blocks), blocks, offsets, refs,
                                  ParseStats())

    # ------------------------------------------------------------------ page links (5.3.6)

    def _links(self, doc: StructuredDocument, chunks: list[Chunk]) -> list[dict[str, Any]]:
        refs = doc.references

        def chunk_for(needle: str) -> str | None:
            return next((c.chunk_id for c in chunks if needle and needle in c.body), None)

        links: list[dict[str, Any]] = []
        for pl in refs.page_links:
            if pl.get("type") != "page_link":
                continue
            target_id = self.store.find_page_id(pl["space"], pl["title"])
            links.append({
                "from_chunk_id": chunk_for(f"confluence:{pl['space']}/{pl['title']}"),
                "link_type": "page_link", "target": f"{pl['space']}:{pl['title']}",
                "target_page_id": target_id, "anchor": pl.get("anchor"),
                "link_text": pl.get("text"), "resolved": 1 if target_id else 0,
            })
        for inc in refs.includes:
            links.append({
                "from_chunk_id": None, "link_type": inc["type"],
                "target": f"{inc['space']}:{inc['title']}", "target_page_id": inc.get("page_id"),
                "anchor": None, "link_text": inc["title"], "resolved": 1 if inc.get("resolved") else 0,
            })
        for key in refs.jira_keys:
            links.append({"from_chunk_id": chunk_for(key), "link_type": "jira_issue", "target": key,
                          "target_page_id": None, "anchor": None, "link_text": key, "resolved": 0})
        for filename in refs.attachments:
            links.append({"from_chunk_id": chunk_for(f"attachment:{filename}"),
                          "link_type": "attachment", "target": filename, "target_page_id": None,
                          "anchor": None, "link_text": filename, "resolved": 1})
        for key in refs.users:
            name = refs.user_names.get(key)
            links.append({"from_chunk_id": chunk_for(f"@{name}" if name else f"@user:{key}"),
                          "link_type": "user_mention", "target": key, "target_page_id": None,
                          "anchor": None, "link_text": name, "resolved": 1 if name else 0})
        for url in refs.urls:
            links.append({"from_chunk_id": chunk_for(url["url"]), "link_type": "external_url",
                          "target": url["url"], "target_page_id": None, "anchor": None,
                          "link_text": url.get("text"), "resolved": 1})
        unique, seen = [], set()
        for ln in links:
            key = (ln["link_type"], ln["target"], ln["from_chunk_id"])
            if key not in seen:
                seen.add(key)
                unique.append(ln)
        return unique

    # ------------------------------------------------------------------ directory chunks (5.3.4)

    def _summary_of(self, node: dict[str, Any]) -> str | None:
        if node.get("page_summary"):
            return node["page_summary"]
        canon = self.store.get_canonical(f"confluence:{node['page_id']}")
        if not canon:
            return None
        lines = [ln.strip() for ln in (canon.get("markdown") or "").split("\n")
                 if ln.strip() and not ln.lstrip().startswith(("#", "|", "```", "-", "!["))]
        return " ".join(lines[:2])[:200] or None

    def rebuild_directories(self, space: SpaceSettings) -> int:
        nodes = self.store.list_tree_nodes(space.key)
        by_parent: dict[str | None, list[dict[str, Any]]] = {}
        for n in nodes:
            by_parent.setdefault(n.get("parent_id"), []).append(n)
        written = 0
        with self.store.transaction():
            for n in nodes:
                doc_id = f"confluence:{n['page_id']}:directory"
                self.store.delete_chunks(document_id=doc_id)
                if n.get("page_kind") == "template":
                    continue
                canon = self.store.get_canonical(f"confluence:{n['page_id']}") or {}
                has_children_macro = (canon.get("stats") or {}).get("has_children_macro", False)
                if n.get("page_kind") not in ("folder", "epic", "dashboard") and not has_children_macro:
                    continue
                acl = n.get("effective_acl") or {}
                # Never reveal titles of children that are more restricted than this page.
                kids = [
                    k for k in sorted(by_parent.get(n["page_id"], []), key=lambda k: k.get("position") or 0)
                    if k.get("page_kind") != "template"
                    and (k.get("index_status") != EXCLUDED or k.get("page_kind") == "dashboard")
                    and (k.get("effective_acl") or {}).get("levels") == acl.get("levels")
                ]
                if not kids:
                    continue
                source = SourceDocument(
                    source="confluence", source_id=n["page_id"], title=n.get("title") or "",
                    url=n.get("url") or "", content="", version=int(n.get("version") or 0),
                    space_key=n.get("space_key") or "", content_type=n.get("content_type") or "page",
                    ancestors=tuple(n.get("ancestor_titles") or ()),
                    ancestor_ids=tuple(n.get("ancestor_ids") or ()), epic_key=n.get("epic_key"),
                    page_kind=n.get("page_kind") or "page", acl_groups=tuple(acl.get("groups") or ()),
                    acl_users=tuple(acl.get("users") or ()),
                )
                children = [{"page_id": k["page_id"], "title": k.get("title") or "",
                             "summary": self._summary_of(k)} for k in kids]
                chunks = build_directory_chunks(source, children, self.settings.chunking)
                self.store.insert_chunks(chunks)
                written += len(chunks)
        return written

    # ------------------------------------------------------------------ audit (9.9)

    def _audit(self, run_id: str, page_id: str, version: int | None, title: str | None, status: str,
               *, doc: StructuredDocument | None = None, words: checks.CheckResult | None = None,
               coverage: checks.CheckResult | None = None,
               inventory: checks.CheckResult | None = None, chunks: list[Chunk] | None = None,
               error: str | None = None) -> None:
        stats = doc.stats if doc else None
        missing = (words.details.get("missing_words") or {}) if words else {}
        self.store.save_audit({
            "run_id": run_id, "page_id": page_id, "version": version, "title": title,
            "status": status,
            "missing_words": dict(list(missing.items())[:200]),
            "coverage_ok": (1 if coverage.ok else 0) if coverage else None,
            "inventory_missing": inventory.details.get("missing", []) if inventory else [],
            "dropped_macros": stats.dropped if stats else {},
            "unknown_macros": stats.unknown_macros if stats else {},
            "placeholders": stats.placeholders if stats else 0,
            "incomplete_sections": stats.incomplete_sections if stats else [],
            "used_fallback": 1 if stats and stats.used_fallback else 0,
            "chunk_count": len(chunks) if chunks is not None else 0,
            "token_total": sum(c.token_count for c in chunks) if chunks else 0,
            "error": error,
        })


def _asdict(obj: Any) -> Any:
    return asdict(obj) if is_dataclass(obj) else obj
