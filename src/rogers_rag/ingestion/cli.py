"""Command line entry point: ``rogers-rag confluence <command>``.

Works for any Confluence space – which spaces / sub-trees and how pages are classified is
configured in ``configs/sources.yaml``.

Examples::

    rogers-rag confluence check-connection
    rogers-rag confluence sync --mode full                 # every configured / discovered space
    rogers-rag confluence sync --mode full --space ABC     # one space
    rogers-rag confluence sync --mode incremental
    rogers-rag confluence reparse
    rogers-rag confluence parse-file page.xml --title "My page" --out out/
    rogers-rag confluence export-chunks --out chunks.jsonl --pending-only
    rogers-rag confluence report
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from rogers_rag.core.config import Settings, SpaceSettings, load_settings
from rogers_rag.core.logging import configure_logging


def _spaces(pipeline: Any, key: str | None) -> list[SpaceSettings]:
    spaces = pipeline.resolve_spaces(key)
    if not spaces:
        raise SystemExit("No Confluence spaces to ingest: set confluence.spaces in "
                         "configs/sources.yaml (a list, or 'all') or CONFLUENCE_SPACES")
    return spaces


def _store(settings: Settings):
    from rogers_rag.storage.repositories.sqlite_store import SqliteStore

    return SqliteStore(settings.storage.resolved_path())


def _print(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def cmd_check_connection(settings: Settings, _: argparse.Namespace) -> int:
    from rogers_rag.connectors.confluence.client import ConfluenceClient
    from rogers_rag.ingestion.pipeline import ConfluenceIngestionPipeline

    store = _store(settings)
    with ConfluenceClient(settings.confluence) as client:
        pipeline = ConfluenceIngestionPipeline(settings, store, client)
        for space in _spaces(pipeline, None):
            scope = (f"sub-trees {list(space.root_page_ids)}" if space.root_page_ids
                     else "whole space")
            roots = [p.get("title") for p in client.iter_space_root_pages(space.key)]
            print(f"Space {space.key} ({scope}): {len(roots)} root page(s): {roots[:10]}")
    store.close()
    return 0


def cmd_sync(settings: Settings, args: argparse.Namespace) -> int:
    from rogers_rag.connectors.confluence.client import ConfluenceClient
    from rogers_rag.ingestion.pipeline import ConfluenceIngestionPipeline

    store = _store(settings)
    status = 0
    with ConfluenceClient(settings.confluence) as client:
        pipeline = ConfluenceIngestionPipeline(settings, store, client)
        for space in _spaces(pipeline, args.space):
            if args.mode == "full":
                report = pipeline.full_sync(space, force=args.force)
            else:
                report = pipeline.incremental_sync(space)
            _print(report.summary())
            status |= 0 if report.status == "OK" else 2
    store.close()
    return status


def cmd_reparse(settings: Settings, args: argparse.Namespace) -> int:
    from rogers_rag.ingestion.pipeline import ConfluenceIngestionPipeline

    store = _store(settings)
    pipeline = ConfluenceIngestionPipeline(settings, store, client=None)
    for space in _spaces(pipeline, args.space):
        _print(pipeline.reparse(space, args.page_id or None).summary())
    store.close()
    return 0


def cmd_parse_file(settings: Settings, args: argparse.Namespace) -> int:
    """Offline: storage XHTML file → canonical Markdown + chunks + loss checks (no API, no DB)."""
    from rogers_rag.connectors.confluence.parser import ConfluenceStorageParser, ParseContext
    from rogers_rag.domain.document import SourceDocument
    from rogers_rag.ingestion import checks
    from rogers_rag.ingestion.chunking import StructuredChunker

    xhtml = Path(args.file).read_text(encoding="utf-8")
    title = args.title or Path(args.file).stem
    doc = ConfluenceStorageParser().parse(xhtml, ParseContext(page_title=title, space_key=args.space))
    source = SourceDocument(
        source="confluence", source_id=args.page_id, title=title, url="", content=xhtml, version=1,
        space_key=args.space, ancestors=tuple(args.ancestor or ()),
    )
    chunks = StructuredChunker(settings.chunking).chunk(doc, source)
    words = checks.word_audit(xhtml, doc)
    coverage = checks.coverage_check(doc, chunks)
    max_tokens = max((c.token_count for c in chunks), default=0)
    audit = {
        "word_audit": {"ok": words.ok, **words.details},
        "coverage": {"ok": coverage.ok, **coverage.details},
        "max_chunk_tokens": max_tokens,
        "dropped": doc.stats.dropped,
        "unknown_macros": doc.stats.unknown_macros,
        "incomplete_sections": doc.stats.incomplete_sections,
        "used_fallback": doc.stats.used_fallback,
        "references": {
            "page_links": len(doc.references.page_links), "users": doc.references.users,
            "attachments": doc.references.attachments, "jira_keys": doc.references.jira_keys,
        },
    }
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "canonical.md").write_text(doc.markdown, encoding="utf-8")
        with (out / "chunks.jsonl").open("w", encoding="utf-8") as fh:
            for c in chunks:
                fh.write(json.dumps(c.to_dict(), ensure_ascii=False) + "\n")
        (out / "chunks_preview.txt").write_text(
            "\n\n".join(f"===== {c.chunk_id} ({c.token_count} tokens) =====\n{c.text}" for c in chunks),
            encoding="utf-8",
        )
        (out / "audit.json").write_text(json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Wrote canonical.md, chunks.jsonl, chunks_preview.txt, audit.json to {out}")
    _print({"chunks": len(chunks), **audit})
    return 0 if words.ok and coverage.ok and max_tokens <= settings.chunking.max_tokens else 2


def cmd_export_chunks(settings: Settings, args: argparse.Namespace) -> int:
    store = _store(settings)
    rows = store.iter_chunks(page_id=args.page_id, space_key=args.space,
                             embedding_status="PENDING" if args.pending_only else None)
    out = open(args.out, "w", encoding="utf-8") if args.out else sys.stdout  # noqa: SIM115
    n = 0
    try:
        for r in rows:
            out.write(json.dumps({
                "chunk_id": r["chunk_id"], "document_id": r["document_id"], "index": r["idx"],
                "text": r["text"], "body": r["body"], "start": r["start_offset"],
                "end": r["end_offset"], "token_count": r["token_count"],
                "content_hash": r["content_hash"], "metadata": r["metadata"],
                "embedding_status": r["embedding_status"],
            }, ensure_ascii=False) + "\n")
            n += 1
    finally:
        if args.out:
            out.close()
    if args.out:
        print(f"Exported {n} chunks to {args.out}")
    store.close()
    return 0


def cmd_report(settings: Settings, args: argparse.Namespace) -> int:
    store = _store(settings)
    run = store.get_run(args.run_id)
    if not run:
        print("No ingestion runs recorded yet.")
        return 1
    audit = store.list_audit(run["run_id"])
    problems = [a for a in audit if a["status"] not in ("INDEXED", "SKIPPED_UNCHANGED", "EXCLUDED")]
    _print({"run": run, "chunks_by_embedding_status": store.count_chunks(),
            "problem_pages": problems if args.verbose else [
                {k: a[k] for k in ("page_id", "title", "status", "error", "inventory_missing")}
                for a in problems]})
    store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rogers-rag")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--config", help="Path to sources.yaml")
    sources = parser.add_subparsers(dest="source", required=True)
    conf = sources.add_parser("confluence", help="Confluence ingestion")
    sub = conf.add_subparsers(dest="command", required=True)

    sub.add_parser("check-connection", help="Verify URL / PAT and list root pages")

    p = sub.add_parser("sync", help="Fetch, parse, check and chunk pages into the local DB")
    p.add_argument("--mode", choices=["full", "incremental"], default="full")
    p.add_argument("--space")
    p.add_argument("--force", action="store_true", help="Re-index even unchanged pages")

    p = sub.add_parser("reparse", help="Rebuild chunks from the stored raw layer (no API calls)")
    p.add_argument("--space")
    p.add_argument("--page-id", action="append")

    p = sub.add_parser("parse-file", help="Offline: parse + chunk one storage-format XHTML file")
    p.add_argument("file")
    p.add_argument("--title")
    p.add_argument("--space", default="")
    p.add_argument("--page-id", default="local")
    p.add_argument("--ancestor", action="append", help="Ancestor title (repeat, root first)")
    p.add_argument("--out")

    p = sub.add_parser("export-chunks", help="Write stored chunks as JSONL")
    p.add_argument("--out")
    p.add_argument("--space")
    p.add_argument("--page-id")
    p.add_argument("--pending-only", action="store_true", help="Only chunks not yet embedded")

    p = sub.add_parser("report", help="Show the latest (or given) run and problem pages")
    p.add_argument("--run-id")
    p.add_argument("--verbose", action="store_true")
    return parser


COMMANDS = {
    "check-connection": cmd_check_connection,
    "sync": cmd_sync,
    "reparse": cmd_reparse,
    "parse-file": cmd_parse_file,
    "export-chunks": cmd_export_chunks,
    "report": cmd_report,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(args.log_level)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    settings = load_settings(Path(args.config) if args.config else None)
    return COMMANDS[args.command](settings, args)


if __name__ == "__main__":
    raise SystemExit(main())
