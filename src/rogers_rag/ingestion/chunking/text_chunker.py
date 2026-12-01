"""Structure-aware chunker for canonical documents (design doc section 7).

Invariants (checked by :func:`rogers_rag.ingestion.checks.coverage_check`):

* chunk bodies are contiguous slices of the canonical Markdown and join back into it exactly;
* labels, repeated table headers / code fences and overlap live *outside* the body;
* ``label + body`` never exceeds ``max_tokens``.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from typing import Any

from rogers_rag.core.config import ChunkingSettings
from rogers_rag.domain.document import Block, Chunk, SourceDocument, SplitPoint, StructuredDocument

LABEL_LINE_LIMIT = 240
_ENDPOINT_RE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[^\s,;)\]`\"']+)")
_SENTENCE_END_RE = re.compile(r"[.!?;:](\s+)")
_KIND_WORD = {"code": "code", "table": "table", "image": "image", "list": "list"}


def estimate_tokens(text: str, chars_per_token: float) -> int:
    return math.ceil(len(text) / chars_per_token) if text else 0


def content_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _trunc(s: str, limit: int = LABEL_LINE_LIMIT) -> str:
    s = " ".join(s.split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _common_prefix(paths: list[tuple[str, ...]]) -> tuple[str, ...]:
    if not paths:
        return ()
    out: list[str] = []
    for parts in zip(*paths):
        if all(p == parts[0] for p in parts):
            out.append(parts[0])
        else:
            break
    return tuple(out)


@dataclass
class _Piece:
    block: int
    start: int
    end: int
    start_sp: SplitPoint | None = None
    end_sp: SplitPoint | None = None
    part: int = 1
    parts: int = 1


class StructuredChunker:
    def __init__(self, settings: ChunkingSettings | None = None) -> None:
        self.s = settings or ChunkingSettings()
        self.cpt = self.s.chars_per_token
        self.target_chars = int(self.s.target_tokens * self.cpt)
        self.max_chars = int(self.s.max_tokens * self.cpt)
        self.overlap_chars = int(self.s.overlap_tokens * self.cpt)

    # ------------------------------------------------------------------ public API

    def chunk(
        self,
        doc: StructuredDocument,
        source: SourceDocument,
        *,
        document_id: str | None = None,
        label_title: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
        jira_project_keys: tuple[str, ...] = (),
    ) -> list[Chunk]:
        if not doc.blocks:
            return []
        self._doc = doc
        self._blocks = doc.blocks
        self._seg = [
            (doc.offsets[i], doc.offsets[i + 1] if i + 1 < len(doc.blocks) else len(doc.markdown))
            for i in range(len(doc.blocks))
        ]
        base = self._base_label(source, label_title)
        groups = self._pack(len("\n".join(base)) + 2)
        doc_id = document_id or source.document_id
        chunks: list[Chunk] = []
        prev: list[_Piece] | None = None
        for index, pieces in enumerate(groups):
            chunks.append(self._build(doc_id, index, pieces, prev, base, source,
                                      extra_metadata or {}))
            prev = pieces
        return chunks

    # ------------------------------------------------------------------ packing

    def _units(self) -> list[list[int]]:
        units: list[list[int]] = []
        cur: list[int] = []
        for i, b in enumerate(self._blocks):
            cur.append(i)
            if not b.glue_next:
                units.append(cur)
                cur = []
        if cur:
            units.append(cur)
        return units

    def _seg_len(self, i: int) -> int:
        s, e = self._seg[i]
        return e - s

    def _reserve(self, b: Block) -> int:
        """Worst-case label characters this block can add on top of the base label."""
        n = len("Section: ") + min(LABEL_LINE_LIMIT, len(" > ".join(b.heading_path))) + 1
        points = [len(" > ".join(sp.point_path)) for sp in b.split_points if sp.point_path]
        if points or b.point_path:
            n += len("Point: ") + min(LABEL_LINE_LIMIT, max(points + [len(" > ".join(b.point_path))])) + 1
        if b.table:
            n += len("Table: ") + min(LABEL_LINE_LIMIT, len(b.table.name) + 30) + 1
        about = b.lead_in or b.code_title
        if about:
            n += len("About this table: ") + min(LABEL_LINE_LIMIT, len(about)) + 1
        if b.container:
            n += len("Within: ") + min(LABEL_LINE_LIMIT, len(" > ".join(b.container))) + 1
        if b.split_points:
            n += 40 + max(len(sp.prefix) + len(sp.suffix) for sp in b.split_points)
        if b.incomplete:
            n += LABEL_LINE_LIMIT + 22
        if b.kind in ("paragraph", "list"):
            n += self.overlap_chars + 8
        return n

    def _pack(self, base_len: int) -> list[list[_Piece]]:
        blocks = self._blocks
        target_body = max(200, self.target_chars - base_len - 120)
        groups: list[list[_Piece]] = []
        cur: list[_Piece] = []
        state = {"len": 0, "reserve": 0}

        def flush() -> None:
            if cur:
                groups.append(list(cur))
                cur.clear()
            state["len"] = 0
            state["reserve"] = 0

        prev_last: int | None = None
        units = self._units()
        breaks = []
        for k, unit in enumerate(units):
            first = blocks[unit[0]]
            prev = blocks[units[k - 1][-1]] if k else None
            breaks.append(prev is not None and (first.kind == "heading" or first.container != prev.container))
        # Size of the whole section that starts at each section-break unit (7.7 merge rule).
        section_len: dict[int, int] = {}
        start = 0
        for k in range(1, len(units) + 1):
            if k == len(units) or breaks[k]:
                section_len[start] = sum(self._seg_len(i) for u in units[start:k] for i in u)
                start = k
        for k, unit in enumerate(units):
            unit_len = sum(self._seg_len(i) for i in unit)
            first = blocks[unit[0]]
            container_change = prev_last is not None and first.container != blocks[prev_last].container
            section_break = breaks[k]
            if cur:
                # Only a genuinely small section may absorb the *whole* next one (7.7) – never the
                # tail of a split block, never across a panel/expand/include boundary, and only
                # a sibling or child section (a chunk must not jump to another chapter).
                cur_path = blocks[cur[-1].block].heading_path
                next_path = next((blocks[i].heading_path for i in unit if blocks[i].kind != "heading"),
                                 blocks[unit[-1]].heading_path)
                related = len(_common_prefix([cur_path, next_path])) >= len(cur_path) - 1
                small = (
                    math.ceil(state["len"] / self.cpt) < self.s.min_tokens
                    and cur[0].part == 1
                    and not container_change
                    and related
                )
                if section_break and not (
                    small and state["len"] + section_len.get(k, unit_len) <= target_body
                ) or state["len"] + unit_len > target_body:
                    flush()
            for i in unit:
                b = blocks[i]
                s, e = self._seg[i]
                reserve = max(state["reserve"], self._reserve(b))
                limit = self.max_chars - base_len - reserve
                if state["len"] + (e - s) <= limit:
                    cur.append(_Piece(i, s, e))
                    state["len"] += e - s
                    state["reserve"] = reserve
                    continue
                if cur and not all(blocks[p.block].glue_next for p in cur):
                    flush()
                    reserve = self._reserve(b)
                    limit = self.max_chars - base_len - reserve
                first_budget = limit - state["len"]
                if first_budget < max(100, limit // 4):
                    flush()
                    first_budget = limit
                parts = self._split(b, s, e, first_budget, limit)
                for k, (ps, pe, ssp, esp) in enumerate(parts):
                    if k:
                        flush()
                    cur.append(_Piece(i, ps, pe, ssp, esp, k + 1, len(parts)))
                    state["len"] += pe - ps
                    state["reserve"] = max(state["reserve"], reserve)
            prev_last = unit[-1]
        flush()
        return groups

    # ------------------------------------------------------------------ splitting one block

    def _split(
        self, b: Block, seg_start: int, seg_end: int, first_budget: int, budget: int
    ) -> list[tuple[int, int, SplitPoint | None, SplitPoint | None]]:
        length = len(b.markdown)
        max_prefix = max((len(sp.prefix) for sp in b.split_points), default=0)
        max_suffix = max((len(sp.suffix) for sp in b.split_points), default=0)
        cuts: list[SplitPoint] = []
        pos = 0
        allowed = max(50, first_budget - max_suffix)
        while length - pos > allowed:
            cut = self._choose_cut(b, pos, pos + allowed)
            if cut.offset <= pos or cut.offset >= length:
                break
            cuts.append(cut)
            pos = cut.offset
            allowed = max(50, budget - max_prefix - max_suffix)
        bounds = [0] + [c.offset for c in cuts]
        out = []
        for k, start in enumerate(bounds):
            end = bounds[k + 1] if k + 1 < len(bounds) else None
            out.append((
                seg_start + start,
                seg_start + end if end is not None else seg_end,
                cuts[k - 1] if k else None,
                cuts[k] if k < len(cuts) else None,
            ))
        return out

    def _choose_cut(self, b: Block, lo: int, hi: int) -> SplitPoint:
        candidates = [sp for sp in b.split_points if lo < sp.offset <= hi]
        if candidates:
            floor = lo + int((hi - lo) * 0.3)
            pool = [sp for sp in candidates if sp.offset >= floor] or candidates
            best = min(sp.level for sp in pool)
            return max((sp for sp in pool if sp.level == best), key=lambda sp: sp.offset)
        return self._hard_cut(b, lo, hi)

    def _hard_cut(self, b: Block, lo: int, hi: int) -> SplitPoint:
        """Last resort inside one line: sentence end → whitespace → fixed position."""
        text = b.markdown
        floor = lo + int((hi - lo) * 0.3)
        cut = None
        for m in _SENTENCE_END_RE.finditer(text, floor, hi):
            cut = m.end()
        if cut is None:
            ws = [m.end() for m in re.finditer(r"\s+", text[floor:hi])]
            cut = floor + ws[-1] if ws else hi
        gov = None
        for sp in b.split_points:
            if sp.offset <= cut:
                gov = sp
        if gov is None:
            return SplitPoint(cut, 99)
        return SplitPoint(cut, 99, gov.point_path, gov.prefix, gov.suffix, gov.row)

    # ------------------------------------------------------------------ labels and assembly

    def _base_label(self, source: SourceDocument, label_title: str | None) -> list[str]:
        lines = [f"Document: {_trunc(label_title or source.title)}"]
        location = [source.space_key, *source.ancestors] if source.space_key else list(source.ancestors)
        if location:
            lines.append(f"Location: {_trunc(' > '.join(location), 400)}")
        if source.epic_key:
            lines.append(f"Epic: {source.epic_key}")
        return lines

    def _table_line(self, pieces: list[_Piece]) -> str | None:
        table_pieces = [p for p in pieces if self._blocks[p.block].table is not None]
        if not table_pieces:
            return None
        size: dict[int, int] = {}
        for p in table_pieces:
            tid = self._blocks[p.block].table.table_id  # type: ignore[union-attr]
            size[tid] = size.get(tid, 0) + p.end - p.start
        main = max(size, key=lambda t: size[t])
        same = [p for p in table_pieces if self._blocks[p.block].table.table_id == main]  # type: ignore[union-attr]
        info = self._blocks[same[0].block].table
        assert info is not None
        if info.mode == "record":
            rows = sorted({r for p in same for r in self._blocks[p.block].table.rows})  # type: ignore[union-attr]
            span = f"row {rows[0]}" if len(rows) == 1 else f"rows {rows[0]}–{rows[-1]}"
            cont = " (continued)" if same[0].part > 1 else ""
            return f"Table: {_trunc(info.name)} — {span} of {info.total_rows}{cont}"
        first, last = same[0], same[-1]
        if first.parts == 1 or info.total_rows == 0:
            return f"Table: {_trunc(info.name)}"
        start_row = first.start_sp.row if first.start_sp and first.start_sp.row else 1
        end_row = (last.end_sp.row - 1) if last.end_sp and last.end_sp.row else info.total_rows
        end_row = max(start_row, end_row)
        span = f"row {start_row}" if start_row == end_row else f"rows {start_row}–{end_row}"
        return f"Table: {_trunc(info.name)} — {span} of {info.total_rows}"

    @staticmethod
    def _section_paths(blocks: list[Block]) -> tuple[tuple[str, ...], list[tuple[str, ...]]]:
        """(common section of the content, distinct section paths). Parent headings glued on top
        of a section don't shorten the path."""
        content = [b for b in blocks if b.kind != "heading"] or blocks
        distinct: list[tuple[str, ...]] = []
        for b in content:
            if b.heading_path and b.heading_path not in distinct:
                distinct.append(b.heading_path)
        return _common_prefix([b.heading_path for b in content]), distinct

    def _labels(self, pieces: list[_Piece], base: list[str]) -> list[str]:
        blocks = [self._blocks[p.block] for p in pieces]
        first = pieces[0]
        fb = blocks[0]
        lines = list(base)
        common, distinct = self._section_paths(blocks)
        if len(distinct) > 1 and len(common) < min(len(p) for p in distinct):
            section_text = " | ".join(" > ".join(p) for p in distinct[:4])
        else:
            section_text = " > ".join(common or fb.heading_path)
        if section_text:
            lines.append(f"Section: {_trunc(section_text)}")
        point = first.start_sp.point_path if first.start_sp else fb.point_path
        if point:
            lines.append(f"Point: {_trunc(' > '.join(point))}")
        table_line = self._table_line(pieces)
        if table_line:
            lines.append(table_line)
        about = next((b for kind in ("code", "table", "image", "list") for b in blocks
                      if b.kind == kind and (b.lead_in or b.code_title)), None)
        if about is not None:
            lines.append(f"About this {_KIND_WORD[about.kind]}: "
                         f"{_trunc(about.lead_in or about.code_title or '')}")
        if fb.container:
            lines.append(f"Within: {_trunc(' > '.join(fb.container))}")
        if first.part > 1:
            lines.append(f"(part {first.part} of {first.parts} – continued)")
        elif pieces[-1].parts > 1:
            lines.append(f"(part {pieces[-1].part} of {pieces[-1].parts})")
        incomplete = [b.heading_path[-1] for b in blocks
                      if b.incomplete and b.kind == "heading" and b.heading_path]
        if incomplete:
            lines.append(f"Not filled in yet: {_trunc('; '.join(incomplete))}")
        elif any(b.incomplete for b in blocks):
            lines.append("Not filled in yet: this section only holds template text")
        return lines

    def _overlap(self, pieces: list[_Piece], prev: list[_Piece] | None) -> str:
        if not prev or self.overlap_chars <= 0:
            return ""
        last_block = self._blocks[prev[-1].block]
        fb = self._blocks[pieces[0].block]
        if last_block.kind not in ("paragraph", "list") or fb.kind not in ("paragraph", "list"):
            return ""
        if last_block.heading_path != fb.heading_path or last_block.container != fb.container:
            return ""
        prev_body = self._doc.markdown[prev[0].start:prev[-1].end].strip()
        tail = prev_body[-self.overlap_chars:]
        if len(prev_body) > self.overlap_chars and " " in tail:
            tail = tail.split(" ", 1)[1]
        return " ".join(tail.split())

    def _fit(self, labels: list[str], overlap: str, core: str) -> str:
        def render(lbls: list[str], ov: str) -> str:
            head = "\n".join(lbls + ([f"[…] {ov}"] if ov else []))
            return f"{head}\n\n{core}"

        text = render(labels, overlap)
        if estimate_tokens(text, self.cpt) <= self.s.max_tokens:
            return text
        text = render(labels, "")
        for limit in (160, 100, 60):
            if estimate_tokens(text, self.cpt) <= self.s.max_tokens:
                break
            labels = [_trunc(ln, limit) for ln in labels]
            text = render(labels, "")
        return text

    def _build(
        self,
        doc_id: str,
        index: int,
        pieces: list[_Piece],
        prev: list[_Piece] | None,
        base: list[str],
        source: SourceDocument,
        extra: dict[str, Any],
    ) -> Chunk:
        md = self._doc.markdown
        start, end = pieces[0].start, pieces[-1].end
        body = md[start:end]
        first, last = pieces[0], pieces[-1]
        core = body.strip("\n")
        if first.start_sp and first.start_sp.prefix:
            core = first.start_sp.prefix + core
        if last.end_sp and last.end_sp.suffix:
            core = core + "\n" + last.end_sp.suffix
        labels = self._labels(pieces, base)
        text = self._fit(labels, self._overlap(pieces, prev), core)
        metadata = self._metadata(pieces, body, source)
        metadata.update(extra)
        return Chunk(
            chunk_id=f"{doc_id}:v{source.version}:{index}",
            document_id=doc_id,
            index=index,
            text=text,
            body=body,
            start=start,
            end=end,
            token_count=estimate_tokens(text, self.cpt),
            content_hash=content_hash(body.strip()),
            metadata=metadata,
        )

    def _metadata(self, pieces: list[_Piece], body: str, source: SourceDocument) -> dict[str, Any]:
        blocks = [self._blocks[p.block] for p in pieces]
        fb = blocks[0]
        refs = self._doc.references
        section, distinct = self._section_paths(blocks)
        point = pieces[0].start_sp.point_path if pieces[0].start_sp else fb.point_path
        kinds: list[str] = []
        for b in blocks:
            if b.kind not in kinds:
                kinds.append(b.kind)
        table_meta = None
        table_blocks = [b for b in blocks if b.table is not None]
        if table_blocks:
            t = table_blocks[0].table
            assert t is not None
            rows = sorted({r for b in table_blocks if b.table.table_id == t.table_id for r in b.table.rows})  # type: ignore[union-attr]
            table_meta = {"name": t.name, "mode": t.mode, "rows": rows, "total_rows": t.total_rows}
        code = next((b for b in blocks if b.kind == "code"), None)
        lead_in = next((b.lead_in for b in blocks if b.lead_in), None)
        endpoint_text = body + "\n" + (lead_in or "")
        endpoints = sorted({f"{m.group(1)} {m.group(2)}" for m in _ENDPOINT_RE.finditer(endpoint_text)})
        mentions = [
            key for key in refs.users
            if (refs.user_names.get(key) and f"@{refs.user_names[key]}" in body)
            or f"@user:{key}" in body
        ]
        return {
            "source": source.source,
            "page_id": source.source_id,
            "version": source.version,
            "space_key": source.space_key,
            "title": source.title,
            "url": source.url,
            "content_type": source.content_type,
            "page_kind": source.page_kind,
            "epic_key": source.epic_key,
            "ancestor_ids": list(source.ancestor_ids),
            "ancestor_titles": list(source.ancestors),
            "section_path": list(section),
            "section_paths": [list(p) for p in distinct],
            "point_path": list(point),
            "container": list(fb.container),
            "block_kinds": kinds,
            "table": table_meta,
            "code_language": code.code_language if code else None,
            "lead_in": lead_in,
            "is_continuation": pieces[0].part > 1,
            "continues": pieces[-1].part < pieces[-1].parts,
            "generated": False,
            "incomplete": any(b.incomplete for b in blocks),
            "included_from": next((b.included_from for b in blocks if b.included_from), None),
            "jira_keys": [k for k in refs.jira_keys if k in body],
            "mentions": mentions,
            "attachments": [f for f in refs.attachments if f"attachment:{f}" in body
                            or f"attachment:<{f}>" in body],
            "page_links": [f"{ln['space']}:{ln['title']}" for ln in refs.page_links
                           if ln.get("type") == "page_link"
                           and f"confluence:{ln['space']}/{ln['title']}" in body],
            "endpoints": endpoints,
            "labels": list(source.labels),
            "acl_groups": list(source.acl_groups),
            "acl_users": list(source.acl_users),
            "updated_at": source.updated_at,
        }


def build_directory_chunks(
    source: SourceDocument,
    children: list[dict[str, Any]],
    settings: ChunkingSettings | None = None,
) -> list[Chunk]:
    """Generated "page directory" chunks for folder/epic pages (design doc 5.3.4).

    ``children`` items: ``{"page_id", "title", "summary"}`` in sidebar order.
    """
    if not children:
        return []
    s = settings or ChunkingSettings()
    location = " > ".join([source.space_key, *source.ancestors, source.title] if source.space_key
                          else [*source.ancestors, source.title])
    head = [f"Document: {source.title}", f"Location: {location}"]
    if source.epic_key:
        head.append(f"Epic: {source.epic_key}")
    head.append("Type: Page directory (generated from the page tree)")
    entries = []
    for n, c in enumerate(children, 1):
        line = f"{n}. {c['title']}"
        if c.get("summary"):
            line += f" — {_trunc(c['summary'], 200)}"
        entries.append(line)

    budget = int(s.target_tokens * s.chars_per_token) - len("\n".join(head)) - 60
    groups: list[list[str]] = [[]]
    for e in entries:
        if groups[-1] and len("\n".join(groups[-1] + [e])) > budget:
            groups.append([])
        groups[-1].append(e)

    doc_id = f"{source.document_id}:directory"
    chunks = []
    for i, group in enumerate(groups):
        part = f"\n(part {i + 1} of {len(groups)})" if len(groups) > 1 else ""
        body = "Child pages (in sidebar order):\n" + "\n".join(group)
        text = "\n".join(head) + part + "\n\n" + body
        chunks.append(Chunk(
            chunk_id=f"{doc_id}:v{source.version}:{i}",
            document_id=doc_id,
            index=i,
            text=text,
            body=body,
            start=0,
            end=0,
            token_count=estimate_tokens(text, s.chars_per_token),
            content_hash=content_hash(body),
            metadata={
                "source": source.source,
                "page_id": source.source_id,
                "version": source.version,
                "space_key": source.space_key,
                "title": source.title,
                "url": source.url,
                "content_type": source.content_type,
                "page_kind": source.page_kind,
                "epic_key": source.epic_key,
                "ancestor_ids": list(source.ancestor_ids),
                "ancestor_titles": list(source.ancestors),
                "section_path": [],
                "block_kinds": ["directory"],
                "generated": True,
                "child_page_ids": [c["page_id"] for c in children],
                "labels": list(source.labels),
                "acl_groups": list(source.acl_groups),
                "acl_users": list(source.acl_users),
                "updated_at": source.updated_at,
            },
        ))
    return chunks
