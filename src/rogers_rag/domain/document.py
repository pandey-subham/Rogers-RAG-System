"""Source-agnostic domain objects shared by connectors, chunkers and storage (design doc 9.6/9.7)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SplitPoint:
    """A safe place to cut inside a block.

    ``offset`` is relative to the start of the block's markdown. Lower ``level`` = better cut.
    ``prefix`` is re-added at the top of the part that starts here (e.g. table header, code fence),
    ``suffix`` is re-added at the end of the part that ends here (e.g. closing code fence).
    """

    offset: int
    level: int
    point_path: tuple[str, ...] = ()
    prefix: str = ""
    suffix: str = ""
    row: int | None = None


@dataclass(frozen=True)
class TableInfo:
    name: str
    mode: str  # "grid" | "record"
    rows: tuple[int, ...]
    total_rows: int
    table_id: int = 0


@dataclass
class Block:
    kind: str  # heading | paragraph | list | table | code | image | quote
    markdown: str
    heading_path: tuple[str, ...] = ()
    point_path: tuple[str, ...] = ()
    container: tuple[str, ...] = ()
    lead_in: str | None = None
    table: TableInfo | None = None
    code_language: str | None = None
    code_title: str | None = None
    split_points: list[SplitPoint] = field(default_factory=list)
    glue_next: bool = False
    incomplete: bool = False
    included_from: str | None = None
    heading_level: int | None = None

    @property
    def table_mode(self) -> str | None:
        return self.table.mode if self.table else None


@dataclass
class References:
    page_links: list[dict[str, Any]] = field(default_factory=list)
    users: list[str] = field(default_factory=list)
    user_names: dict[str, str | None] = field(default_factory=dict)
    attachments: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    urls: list[dict[str, str]] = field(default_factory=list)
    jira_keys: list[str] = field(default_factory=list)
    jira_queries: list[str] = field(default_factory=list)
    includes: list[dict[str, Any]] = field(default_factory=list)
    anchors: list[str] = field(default_factory=list)
    diagrams: list[str] = field(default_factory=list)


@dataclass
class ParseStats:
    dropped: dict[str, int] = field(default_factory=dict)
    unknown_macros: dict[str, int] = field(default_factory=dict)
    placeholders: int = 0
    incomplete_sections: list[str] = field(default_factory=list)
    used_fallback: bool = False
    has_children_macro: bool = False
    report_macros: int = 0
    page_summary: str | None = None
    page_properties: dict[str, str] = field(default_factory=dict)

    def drop(self, name: str) -> None:
        self.dropped[name] = self.dropped.get(name, 0) + 1

    def unknown(self, name: str) -> None:
        self.unknown_macros[name] = self.unknown_macros.get(name, 0) + 1


@dataclass
class StructuredDocument:
    """Canonical layer: clean Markdown + typed blocks + references."""

    markdown: str
    blocks: list[Block]
    offsets: list[int]
    references: References
    stats: ParseStats
    # Markdown with all generated syntax removed – used by the word audit (check 1).
    audit_text: str = ""


@dataclass
class SourceDocument:
    source: str
    source_id: str
    title: str
    url: str
    content: str
    version: int
    space_key: str = ""
    content_type: str = "page"
    status: str = "current"
    ancestors: tuple[str, ...] = ()
    ancestor_ids: tuple[str, ...] = ()
    epic_key: str | None = None
    page_kind: str = "page"
    labels: tuple[str, ...] = ()
    acl_groups: tuple[str, ...] = ()
    acl_users: tuple[str, ...] = ()
    author: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def document_id(self) -> str:
        return f"{self.source}:{self.source_id}"


@dataclass
class Chunk:
    chunk_id: str
    document_id: str
    index: int
    text: str
    body: str
    start: int
    end: int
    token_count: int
    content_hash: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "index": self.index,
            "text": self.text,
            "body": self.body,
            "start": self.start,
            "end": self.end,
            "token_count": self.token_count,
            "content_hash": self.content_hash,
            "metadata": self.metadata,
        }
