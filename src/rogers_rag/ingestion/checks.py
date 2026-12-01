"""Zero-data-loss checks (design doc section 8).

1. Word audit   – every source word of the raw storage XHTML is in the canonical Markdown.
2. Coverage     – chunk bodies join back into the exact canonical Markdown.
3. Inventory    – everything referenced in the body has a stored record.
4. Tree         – every page found by the tree walk got a status in this run.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from rogers_rag.connectors.confluence.markup import norm_for_audit
from rogers_rag.connectors.confluence.parser import extract_source_text
from rogers_rag.domain.document import Chunk, StructuredDocument

_WORD_RE = re.compile(r"\w+", re.UNICODE)


def _words(text: str) -> Counter[str]:
    return Counter(_WORD_RE.findall(norm_for_audit(text)))


@dataclass
class CheckResult:
    ok: bool
    details: dict[str, Any] = field(default_factory=dict)


def word_audit(storage_xhtml: str, doc: StructuredDocument) -> CheckResult:
    source_text, _ = extract_source_text(storage_xhtml)
    source, output = _words(source_text), _words(doc.audit_text)
    missing = dict(sorted((source - output).items()))
    return CheckResult(
        ok=not missing,
        details={
            "missing_words": missing,
            "source_words": sum(source.values()),
            "output_words": sum(output.values()),
        },
    )


def coverage_check(doc: StructuredDocument, chunks: list[Chunk]) -> CheckResult:
    md = doc.markdown
    body_chunks = [c for c in chunks if not c.metadata.get("generated")]
    if not md.strip():
        return CheckResult(ok=not body_chunks, details={"chunks": len(body_chunks)})
    expected = 0
    for c in body_chunks:
        if c.start != expected:
            kind = "gap" if c.start > expected else "overlap"
            return CheckResult(False, {"chunks": len(body_chunks), "error": f"{kind} at {expected}",
                                       "chunk_id": c.chunk_id})
        if md[c.start:c.end] != c.body:
            return CheckResult(False, {"chunks": len(body_chunks), "error": "body changed",
                                       "chunk_id": c.chunk_id})
        expected = c.end
    if expected != len(md) or "".join(c.body for c in body_chunks) != md:
        return CheckResult(False, {"chunks": len(body_chunks), "error": f"gap at end ({expected})"})
    return CheckResult(True, {"chunks": len(body_chunks)})


def inventory_check(
    doc: StructuredDocument,
    *,
    attachment_names: set[str] | None,
    recorded_users: set[str],
    recorded_link_targets: set[str],
) -> CheckResult:
    """``attachment_names=None`` means the attachment inventory was not fetched (skipped)."""
    refs = doc.references
    missing: list[str] = []
    if attachment_names is not None:
        for name in refs.attachments:
            if name not in attachment_names:
                missing.append(f"attachment:{name}")
        for diagram in refs.diagrams:
            if not any(a == diagram or a.startswith(diagram + ".") for a in attachment_names):
                missing.append(f"diagram:{diagram}")
    missing += [f"user:{k}" for k in refs.users if k not in recorded_users]
    for link in refs.page_links:
        if link.get("type") == "page_link" and f"{link['space']}:{link['title']}" not in recorded_link_targets:
            missing.append(f"page_link:{link['space']}:{link['title']}")
    missing += [f"include:{i['space']}/{i['title']}" for i in refs.includes if not i.get("resolved")]
    return CheckResult(
        ok=not missing,
        details={
            "attachments": len(refs.attachments),
            "images": len(refs.images),
            "page_links": len(refs.page_links),
            "mentions": len(refs.users),
            "jira_keys": len(refs.jira_keys),
            "includes": len(refs.includes),
            "missing": missing,
        },
    )


def tree_completeness(seen_page_ids: set[str], statuses: dict[str, str]) -> CheckResult:
    missing = sorted(seen_page_ids - set(statuses))
    return CheckResult(ok=not missing, details={"pages": len(seen_page_ids), "without_status": missing})
