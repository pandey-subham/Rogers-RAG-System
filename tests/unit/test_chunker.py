from __future__ import annotations

import re

import pytest

from rogers_rag.connectors.confluence.parser import ConfluenceStorageParser, ParseContext
from rogers_rag.core.config import ChunkingSettings
from rogers_rag.domain.document import SourceDocument
from rogers_rag.ingestion import checks
from rogers_rag.ingestion.chunking import StructuredChunker
from tests.conftest import load_fixture

SIZES = [
    ChunkingSettings(),
    ChunkingSettings(target_tokens=200, max_tokens=320, min_tokens=60, overlap_tokens=20),
    ChunkingSettings(target_tokens=120, max_tokens=220, min_tokens=40, overlap_tokens=15),
]


@pytest.fixture(scope="module")
def xhtml() -> str:
    return load_fixture("pom_technical_requirements.xml")


@pytest.fixture(scope="module")
def doc(xhtml: str):
    return ConfluenceStorageParser().parse(
        xhtml, ParseContext(space_key="POM", user_resolver={"key-cheryl": "Cheryl Vardon"}.get))


@pytest.fixture(scope="module")
def source(xhtml: str) -> SourceDocument:
    return SourceDocument(
        source="confluence", source_id="275252964", title="POM-664: Technical Requirements",
        url="https://wiki.example.com/x", content=xhtml, version=42, space_key="POM",
        ancestors=("Promotion & Offer Manager (WLS)", "Initiative 1: Epics",
                   "POM-664 - Multiple Benefits Per Promotion"),
        epic_key="POM-664", page_kind="epic_subpage", acl_groups=("pom-team",),
    )


@pytest.mark.parametrize("size", SIZES, ids=lambda s: f"target{s.target_tokens}")
def test_coverage_and_max_tokens(doc, source, size):  # A2, A3
    chunks = StructuredChunker(size).chunk(doc, source)
    assert checks.coverage_check(doc, chunks).ok
    assert max(c.token_count for c in chunks) <= size.max_tokens


def test_coverage_detects_gap(doc, source):
    chunks = StructuredChunker().chunk(doc, source)
    assert not checks.coverage_check(doc, chunks[:1] + chunks[2:]).ok


@pytest.mark.parametrize("size", SIZES, ids=lambda s: f"target{s.target_tokens}")
def test_every_code_part_is_a_complete_fence(doc, source, size):  # A7, A8
    for c in StructuredChunker(size).chunk(doc, source):
        fences = re.findall(r"^\s*```", c.text, flags=re.MULTILINE)
        assert len(fences) % 2 == 0, c.text
        if "WL_HwCreditOverride" in c.text or "promotionDetails" in c.text:
            assert "```json" in c.text
            assert "About this code: Sample response of a Multi Hardware Promotion" in c.text


@pytest.mark.parametrize("size", SIZES, ids=lambda s: f"target{s.target_tokens}")
def test_table_parts_carry_header_or_row_label(doc, source, size):  # A5
    chunks = StructuredChunker(size).chunk(doc, source)
    for c in chunks:
        if "| Multiple Service |" in c.body or "| Single Service |" in c.body:
            assert "| ID | Benefit Type | Safety net check to allow stacking with |" in c.text
        if "Consuming Application:" in c.body:
            assert re.search(r"Table: New/Modified/Decommissioned Interfaces — rows? \d", c.text)
    joined = "".join(c.body for c in chunks)
    for row in ("| 1 | Multiple Hardware |", "| 2 | Multiple Service |", "| 3 | Single Hardware |"):
        assert joined.count(row) == 1


def test_labels_carry_location_epic_section_and_point(doc, source):
    chunks = StructuredChunker(SIZES[2]).chunk(doc, source)
    row2 = next(c for c in chunks if "Save&Return" in c.body)
    assert ("Location: POM > Promotion & Offer Manager (WLS) > Initiative 1: Epics > "
            "POM-664 - Multiple Benefits Per Promotion") in row2.text
    assert "Epic: POM-664" in row2.text
    assert "Section: Technical Solution Overview > New/Modified/Decommissioned Interfaces" in row2.text
    assert "Point: 1. POM UI change > b. To support multiple benefits" in row2.text
    assert row2.metadata["table"]["rows"] == [2]
    assert row2.metadata["acl_groups"] == ["pom-team"]


def test_metadata_sections_endpoints_and_references(doc, source):
    chunks = StructuredChunker().chunk(doc, source)
    code_chunks = [c for c in chunks if "code" in c.metadata["block_kinds"]]
    sections = {tuple(p) for c in code_chunks for p in c.metadata["section_paths"]}
    assert ("POM-664 HLD", "PQS HL Solution") in sections  # A9
    assert ("POM-664 HLD", "CITSEL HL Solution") in sections
    pqs = next(c for c in code_chunks if "PQS HL Solution" in c.metadata["section_path"])
    assert "Stacking Rules" not in pqs.body  # small-section merge never jumps chapters
    assert pqs.metadata["endpoints"] == [
        "POST /v1/promotion-management/benefit/multi-benefit/file-upload"]
    linked = next(c for c in chunks if c.metadata["page_links"])
    assert linked.metadata["page_links"] == ["POM:POM-680 Stacking Verify API"]
    assert "POM-21072" in linked.metadata["jira_keys"]
    mention = next(c for c in chunks if "SalesHub HLD (" in c.body)
    assert mention.metadata["mentions"] == ["key-cheryl", "key-ghost"]


def test_heading_is_never_last_in_a_chunk(doc, source):
    for size in SIZES:
        for c in StructuredChunker(size).chunk(doc, source)[:-1]:
            last = c.body.strip().split("\n")[-1]
            assert not last.startswith("#"), c.text


def test_same_input_same_ids_and_hashes(doc, source):  # A18
    first = StructuredChunker().chunk(doc, source)
    second = StructuredChunker().chunk(doc, source)
    assert [(c.chunk_id, c.content_hash, c.text) for c in first] == \
           [(c.chunk_id, c.content_hash, c.text) for c in second]
    assert first[0].chunk_id == "confluence:275252964:v42:0"
