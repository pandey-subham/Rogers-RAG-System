from __future__ import annotations

import pytest

from rogers_rag.connectors.confluence.parser import (
    ConfluenceStorageParser,
    IncludedPage,
    ParseContext,
)
from rogers_rag.ingestion import checks
from tests.conftest import load_fixture

USERS = {"key-cheryl": "Cheryl Vardon"}


@pytest.fixture(scope="module")
def xhtml() -> str:
    return load_fixture("pom_technical_requirements.xml")


@pytest.fixture(scope="module")
def doc(xhtml: str):
    ctx = ParseContext(page_title="POM-664: Technical Requirements", space_key="POM",
                       user_resolver=USERS.get)
    return ConfluenceStorageParser().parse(xhtml, ctx)


def test_word_audit_has_no_missing_words(xhtml, doc):  # A1
    result = checks.word_audit(xhtml, doc)
    assert result.ok, result.details["missing_words"]


def test_word_audit_detects_lost_text(xhtml, doc):
    doc_copy = type(doc)(**{**doc.__dict__, "audit_text": doc.audit_text.replace("Trade-In", "")})
    result = checks.word_audit(xhtml, doc_copy)
    assert not result.ok and "Trade" in result.details["missing_words"]


def test_five_level_list_keeps_nesting_and_numbering(doc):  # A4
    expected = (
        "  1. POM UI change\n"
        "     a. Longer description length\n"
        "     b. To support multiple benefits, with following details\n"
        "        i. Max 2, if benefit is of type HW\n"
        "           1. Hardware Financing credit override\n"
        "           2. One of:\n"
        "              a. Hardware Save&Return credit\n"
        "              b. Hardware Trade-In credit\n"
        "        ii. OR Max 8 non HW benefits\n"
    )
    assert expected in doc.markdown


def test_complex_table_uses_record_mode_and_copies_rowspan(doc):  # A6
    rows = [b for b in doc.blocks if b.table and b.table.mode == "record"]
    assert [b.table.rows for b in rows] == [(1,), (2,)]
    for b in rows:
        assert "- Change Type (new, modified, decommission): Modified" in b.markdown
    assert "[Link](https://swagger.example.com/ui)" in rows[1].markdown  # A10: real URL kept


def test_simple_table_uses_grid_mode_with_escaped_pipe(doc):
    grid = next(b for b in doc.blocks if b.table and b.table.name == "Stacking Rules")
    assert grid.table.mode == "grid"
    assert "| 4 | Single Service | 1,2,3,4 \\| all |" in grid.markdown


def test_code_is_byte_identical_with_language(xhtml, doc):  # A7
    start = xhtml.index("<![CDATA[{\n") + len("<![CDATA[")
    code = xhtml[start:xhtml.index("]]>", start)]
    assert f"```json\n{code}\n```" in doc.markdown
    block = next(b for b in doc.blocks if b.kind == "code")
    assert block.lead_in.startswith("Sample response of a Multi Hardware Promotion")


def test_mentions_resolved_unknown_users_kept(doc):  # A10
    assert "SalesHub HLD (@Cheryl Vardon to complete)" in doc.markdown
    assert "@user:key-ghost (unknown user)" in doc.markdown
    assert doc.references.users == ["key-cheryl", "key-ghost"]


def test_links_jira_and_attachments_recorded(doc):
    assert "[POM-680 Stacking Verify API](<confluence:POM/POM-680 Stacking Verify API>)" in doc.markdown
    assert "[Jira: POM-21072]" in doc.markdown
    assert {"POM-21072", "POM-680"} <= set(doc.references.jira_keys)
    assert doc.references.attachments == ["ssp-hardware-page.png"]
    assert "![Hardware page](attachment:ssp-hardware-page.png)" in doc.markdown


def test_placeholders_dropped_typed_template_text_kept(doc):  # A11
    assert "Events which trigger this epic" not in doc.markdown
    assert doc.stats.placeholders == 1
    assert "<List any assumptions made when designing this epic>" in doc.markdown
    assert doc.stats.incomplete_sections == [
        "Use Case Triggers", "Assumptions", "Security Impacts",
        "Data & AI (ED&A) Solution (Srinivasa Venkatesh - EXT to complete)",
    ]


def test_adf_content_appears_once(doc):  # A12
    assert doc.markdown.count("ADF panel body appears once.") == 1
    block = next(b for b in doc.blocks if "ADF panel" in b.markdown)
    assert block.container == ("Panel: note",)


def test_unknown_macros_never_silently_dropped(doc):  # A13
    assert "[roadmap-planner macro: timeline=Q3]" in doc.markdown
    assert "Content of an unknown container macro." in doc.markdown
    assert doc.stats.unknown_macros == {"roadmap-planner": 1, "scroll-ignore": 1}
    assert doc.stats.dropped["toc"] == 1


def test_formatting_panels_tasks_and_properties(doc):
    assert "Field `multiBenefit` is **new** and ~~legacy flag removed~~." in doc.markdown
    assert "TMF 671 Spec → promotion" in doc.markdown
    assert "- [x] Confirm CSV format\n- [ ] Update swagger by 2026-05-28" in doc.markdown
    panel = next(b for b in doc.blocks if "backward compatible" in b.markdown)
    assert panel.container == ("Info: Assumption",)
    assert "**Heading in panel**" in doc.markdown  # headings in panels don't change the path
    assert doc.stats.page_properties == {"Owner": "@Cheryl Vardon", "Status": "[Status: IN REVIEW]"}
    assert doc.stats.page_summary == "Technical requirements for multiple benefits per promotion."


def test_pqs_and_citsel_json_have_different_sections(doc):  # A9
    paths = [b.heading_path for b in doc.blocks if b.kind == "code"]
    assert paths == [("POM-664 HLD", "PQS HL Solution"), ("POM-664 HLD", "CITSEL HL Solution")]


def test_include_is_inlined_with_cycle_protection():
    pages = {
        "Shared NFR": IncludedPage("9", "Shared NFR", "POM", '<p>Latency under 200ms.</p>'
                                   '<ac:structured-macro ac:name="include"><ac:parameter ac:name="">'
                                   '<ac:link><ri:page ri:content-title="Shared NFR" /></ac:link>'
                                   '</ac:parameter></ac:structured-macro>'),
    }
    xhtml = ('<ac:structured-macro ac:name="include"><ac:parameter ac:name=""><ac:link>'
             '<ri:page ri:content-title="Shared NFR" /></ac:link></ac:parameter></ac:structured-macro>')
    doc = ConfluenceStorageParser().parse(
        xhtml, ParseContext(space_key="POM", include_resolver=lambda s, t: pages.get(t)))
    assert doc.markdown.count("Latency under 200ms.") == 1
    assert doc.blocks[0].container == ("Included from: Shared NFR",)
    assert "[Include not resolved: POM/Shared NFR]" in doc.markdown  # cycle stopped


def test_broken_xml_falls_back_to_plain_text():
    xhtml = "<p>First <b>bold</p><p>Second &nbsp; line"
    doc = ConfluenceStorageParser().parse(xhtml)
    assert doc.stats.used_fallback
    assert "First bold" in doc.markdown and "Second line" in doc.markdown
    assert checks.word_audit(xhtml, doc).ok


def test_html_macro_is_kept_as_text_never_rendered():
    xhtml = ('<ac:structured-macro ac:name="html"><ac:plain-text-body><![CDATA[<script>alert(1)</script>]]>'
             '</ac:plain-text-body></ac:structured-macro>')
    doc = ConfluenceStorageParser().parse(xhtml)
    assert doc.markdown == "```html\n<script>alert(1)</script>\n```"


def test_external_entities_are_rejected():
    xhtml = '<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><p>&e;</p>'
    doc = ConfluenceStorageParser().parse(xhtml)
    assert doc.stats.used_fallback
    assert "root:" not in doc.markdown
