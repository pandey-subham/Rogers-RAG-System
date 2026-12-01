from __future__ import annotations

from pathlib import Path

import pytest

from rogers_rag.core.config import DEFAULT_SOURCES_FILE, load_settings
from rogers_rag.core.exceptions import ConfigError


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "sources.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_shipped_config_discovers_all_spaces_with_overrides(monkeypatch):
    monkeypatch.delenv("CONFLUENCE_SPACES", raising=False)
    cs = load_settings(DEFAULT_SOURCES_FILE).confluence
    assert cs.discover_spaces
    spaces = {s.key: s for s in cs.resolve_spaces(["POM", "ENG"])}
    assert spaces["POM"].rules.is_template("POM-0 Sample Epic")
    assert not spaces["ENG"].rules.is_template("POM-0 Sample Epic")  # rules are per space
    assert spaces["ENG"].rules.is_template("Anything", labels=("template",))


def test_space_list_overrides_and_deny_list(tmp_path, monkeypatch):
    monkeypatch.delenv("CONFLUENCE_SPACES", raising=False)
    path = _write(tmp_path, """
confluence:
  spaces: all
  exclude_spaces: [hr]
  space_defaults:
    acl_groups: [staff]
    page_rules: {exclude_labels: [obsolete]}
  space_overrides:
    - key: ARCH
      root_page_ids: [123]
      page_rules: {epic_title_pattern: null, exclude_title_patterns: ['(?i)^archive']}
""")
    cs = load_settings(path).confluence
    spaces = {s.key: s for s in cs.resolve_spaces(["ARCH", "HR", "ENG"])}
    assert set(spaces) == {"ARCH", "ENG"}
    arch = spaces["ARCH"]
    assert arch.root_page_ids == ("123",) and arch.acl_groups == ("staff",)
    assert arch.rules.epic_title_pattern is None
    assert arch.rules.exclude_labels == ("obsolete",)  # inherited from defaults
    assert arch.rules.exclusion_reason("Archive 2020") == "excluded by title rule"
    assert spaces["ENG"].rules.exclusion_reason("x", ("obsolete",)) is not None


def test_env_space_list_and_bad_regex(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFLUENCE_SPACES", "ABC, XYZ")
    cs = load_settings(_write(tmp_path, "confluence: {spaces: all}")).confluence
    assert not cs.discover_spaces and [s.key for s in cs.resolve_spaces()] == ["ABC", "XYZ"]
    monkeypatch.delenv("CONFLUENCE_SPACES")
    bad = _write(tmp_path, "confluence: {space_defaults: {page_rules: {exclude_title_patterns: ['(']}}}")
    with pytest.raises(ConfigError):
        load_settings(bad)
