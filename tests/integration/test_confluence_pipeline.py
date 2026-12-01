from __future__ import annotations

from dataclasses import replace

import pytest

from rogers_rag.core.config import PageRules
from rogers_rag.ingestion.pipeline import ConfluenceIngestionPipeline
from rogers_rag.storage.repositories.sqlite_store import SqliteStore


@pytest.fixture
def store(settings):
    s = SqliteStore(settings.storage.resolved_path())
    yield s
    s.close()


def _sync(settings, store, client):
    pipeline = ConfluenceIngestionPipeline(settings, store, client)
    return pipeline, pipeline.full_sync(settings.confluence.spaces[0])


def _chunks(store, page_id=None):
    return list(store.iter_chunks(page_id=page_id))


def test_full_sync_end_to_end(settings, store, pom_tree):
    _, report = _sync(settings, store, pom_tree)
    s = report.statuses
    assert report.status == "OK" and report.tree_check["without_status"] == []  # check 4
    assert s["10"] == "EXCLUDED"  # template
    assert s["1"] == "EXCLUDED"   # dashboard
    assert s["20"] == "INDEXED"
    assert store.get_tree_node("2")["page_kind"] == "folder"
    assert store.get_tree_node("14")["page_kind"] == "epic"

    tech = store.get_tree_node("20")
    assert tech["page_kind"] == "epic_subpage" and tech["epic_key"] == "POM-664"
    assert store.get_tree_node("21")["epic_key"] == "POM-380"  # A15: inherited

    chunks = _chunks(store, "20")
    page_chunks = [c for c in chunks if c["document_id"] == "confluence:20"]
    assert page_chunks and all(c["embedding_status"] == "PENDING" for c in chunks)
    assert "".join(c["body"] for c in page_chunks) == store.get_canonical("confluence:20")["markdown"]
    assert all(c["metadata"]["epic_key"] == "POM-664" for c in page_chunks)
    assert page_chunks[0]["metadata"]["ancestor_titles"] == [
        "Promotion & Offer Manager (WLS)", "Initiative 1: Epics", "POM-664 - Multiple Benefits Per Promotion"]
    assert any("@Cheryl Vardon" in c["body"] for c in page_chunks)

    audit = {a["page_id"]: a for a in store.list_audit(report.run_id)}
    assert audit["20"]["missing_words"] == {} and audit["20"]["coverage_ok"] == 1
    assert audit["20"]["inventory_missing"] == []
    assert audit["20"]["dropped_macros"]["toc"] == 1


def test_comments_threads_and_resolution(settings, store, pom_tree):
    _sync(settings, store, pom_tree)
    comment_chunks = [c for c in _chunks(store, "20") if ":comment:" in c["document_id"]]
    assert {c["document_id"] for c in comment_chunks} == {"confluence:20:comment:c1"}  # c3 resolved
    text = comment_chunks[0]["text"]
    assert "Comment on POM-664: Technical Requirements by @Cheryl Vardon on 2026-08-12" in text
    assert "Decision: keep max 2 HW benefits." in text and "Agreed." in text
    assert comment_chunks[0]["metadata"]["section_path"] == [
        "Technical Solution Overview", "New/Modified/Decommissioned Interfaces"]


def test_directory_chunks_follow_sidebar_and_hide_restricted(settings, store, pom_tree):  # A14
    _sync(settings, store, pom_tree)
    directory = [c for c in _chunks(store, "3") if c["metadata"].get("generated")]
    assert len(directory) == 1
    body = directory[0]["body"]
    assert body.splitlines()[1:] == [
        "1. POM-94 - Promotion Distribution - MVP — Distribute promotions to channels.",
        "2. POM-380 - POM Benefits - Hardware Financing — Hardware financing benefits.",
        "3. POM-664 - Multiple Benefits Per Promotion — Multiple benefits per promotion epic.",
    ]
    assert "POM-0 Sample Epic" not in body and "Confidential" not in body


def test_parent_restriction_applies_to_children(settings, store, pom_tree):  # A17
    _sync(settings, store, pom_tree)
    for page_id in ("13", "22"):
        for c in _chunks(store, page_id):
            assert c["metadata"]["acl_groups"] == ["exec-team"]
    assert _chunks(store, "20")[0]["metadata"]["acl_groups"] == ["confluence-users"]


def test_second_run_skips_unchanged_and_ids_are_stable(settings, store, pom_tree):  # A18
    _sync(settings, store, pom_tree)
    before = [(c["chunk_id"], c["content_hash"]) for c in _chunks(store)]
    pom_tree.calls.clear()
    _, report = _sync(settings, store, pom_tree)
    assert set(report.statuses.values()) <= {"SKIPPED_UNCHANGED", "EXCLUDED"}
    assert not [c for c in pom_tree.calls if c.startswith("get_page")]  # no body fetches
    assert [(c["chunk_id"], c["content_hash"]) for c in _chunks(store)] == before


def test_move_relabels_page_and_subtree(settings, store, pom_tree):  # A16
    _sync(settings, store, pom_tree)
    pom_tree.move("14", "4")  # POM-664 epic → Initiative 2
    _, report = _sync(settings, store, pom_tree)
    assert report.statuses["20"] == "INDEXED"
    meta = _chunks(store, "20")[0]["metadata"]
    assert meta["ancestor_titles"] == [
        "Promotion & Offer Manager (WLS)", "Initiative 2: Epics", "POM-664 - Multiple Benefits Per Promotion"]
    assert "Initiative 2: Epics" in _chunks(store, "20")[0]["text"]


def test_deleted_page_removes_subtree(settings, store, pom_tree):
    _sync(settings, store, pom_tree)
    pom_tree.remove("14")  # epic deleted → its child 20 is unreachable too
    _, report = _sync(settings, store, pom_tree)
    assert set(report.deleted) == {"14", "20"}
    assert _chunks(store, "20") == [] and store.get_tree_node("20")["index_status"] == "DELETED"


def test_failed_word_audit_keeps_last_good_chunks(settings, store, pom_tree, monkeypatch):
    pipeline, _ = _sync(settings, store, pom_tree)
    before = _chunks(store, "20")
    pom_tree.pages["20"]["version"] += 1
    monkeypatch.setattr(pipeline.parser, "_finish", _lossy(pipeline.parser._finish))
    report = pipeline.full_sync(settings.confluence.spaces[0])
    assert report.statuses["20"] == "FAILED" and report.status == "INCOMPLETE"
    assert _chunks(store, "20") == before
    audit = {a["page_id"]: a for a in store.list_audit(report.run_id)}
    assert audit["20"]["missing_words"]


def _lossy(finish):
    def wrapper(blocks, marked):
        doc = finish(blocks, marked)
        doc.audit_text = doc.audit_text.replace("Trade-In", "")
        return doc
    return wrapper


def test_reparse_and_incremental(settings, store, pom_tree):
    pipeline, _ = _sync(settings, store, pom_tree)
    offline = ConfluenceIngestionPipeline(settings, store, client=None)
    report = offline.reparse(settings.confluence.spaces[0], ["20"])
    assert report.statuses["20"] == "INDEXED"

    pom_tree.pages["21"]["body"] = "<p>Max 3 HW benefits now.</p>"
    pom_tree.pages["21"]["version"] += 1
    report = pipeline.incremental_sync(settings.confluence.spaces[0])
    assert report.statuses["21"] == "INDEXED" and report.statuses["20"] == "SKIPPED_UNCHANGED"
    assert "Max 3 HW benefits now." in _chunks(store, "21")[0]["body"]


def _with_space(settings, **space_fields):
    space = replace(settings.confluence.spaces[0], **space_fields)
    return replace(settings, confluence=replace(settings.confluence, spaces=(space,))), space


def test_any_space_with_its_own_conventions(settings, store, pom_tree):
    """No epics, label-based exclusion, a skipped sub-tree – nothing POM-specific is assumed."""
    pom_tree.pages["11"]["labels"] = ["obsolete"]
    rules = PageRules(epic_title_pattern=None, exclude_labels=("obsolete",))
    settings, space = _with_space(settings, rules=rules, exclude_page_ids=("13",))
    report = ConfluenceIngestionPipeline(settings, store, pom_tree).full_sync(space)
    assert report.status == "OK"
    assert "13" not in report.statuses and "22" not in report.statuses  # skipped sub-tree
    assert report.statuses["11"] == "EXCLUDED"
    tech = store.get_tree_node("20")
    assert tech["page_kind"] == "page" and tech["epic_key"] is None
    assert report.statuses["20"] == "INDEXED"
    directory = next(c for c in _chunks(store, "3") if c["metadata"].get("generated"))
    assert "POM-94" not in directory["body"]  # excluded pages are not listed


def test_root_page_ids_limit_ingestion_to_subtrees(settings, store, pom_tree):
    settings, space = _with_space(settings, root_page_ids=("14",))
    pipeline = ConfluenceIngestionPipeline(settings, store, pom_tree)
    report = pipeline.full_sync(space)
    assert set(report.statuses) == {"14", "20"}
    meta = _chunks(store, "20")[0]["metadata"]
    assert meta["ancestor_titles"] == [  # real location even though ancestors aren't ingested
        "Promotion & Offer Manager (WLS)", "Initiative 1: Epics", "POM-664 - Multiple Benefits Per Promotion"]
    pom_tree.pages["21"]["version"] += 1  # outside the sub-tree → ignored by incremental
    report = pipeline.incremental_sync(space)
    assert "21" not in report.statuses and store.get_tree_node("21") is None


def test_resolve_spaces_discovers_and_applies_deny_list(settings, store, pom_tree):
    pom_tree.space_keys = ["POM", "HR", "ENG"]
    cs = replace(settings.confluence, discover_spaces=True, exclude_spaces=("HR",))
    pipeline = ConfluenceIngestionPipeline(replace(settings, confluence=cs), store, pom_tree)
    spaces = pipeline.resolve_spaces()
    assert [s.key for s in spaces] == ["POM", "ENG"]
    assert spaces[0].rules.template_titles == ("POM-0 Sample Epic",)
    assert spaces[1].rules == PageRules()
