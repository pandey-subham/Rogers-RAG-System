"""Typed application settings.

Non-secret settings come from ``configs/sources.yaml``; secrets (PAT / API token) come only from
environment variables (optionally loaded from a local ``.env`` file). ``${VAR}`` placeholders in the
YAML are expanded from the environment.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import yaml

from rogers_rag.core.exceptions import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SOURCES_FILE = PROJECT_ROOT / "configs" / "sources.yaml"

_ENV_REF = re.compile(r"\$\{([A-Z0-9_]+)\}")


def load_dotenv(path: Path | None = None) -> None:
    """Minimal ``.env`` loader. Existing environment variables always win."""
    path = path or PROJECT_ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _expand(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_REF.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


@dataclass(frozen=True)
class HttpSettings:
    timeout_seconds: float = 30.0
    max_retries: int = 5
    backoff_seconds: float = 1.0
    page_limit: int = 100


@dataclass(frozen=True)
class PageRules:
    """How pages are classified / excluded (design doc 5.3.2). Configurable per space because
    every space has its own conventions. Titles are exact matches; ``*_patterns`` are regexes."""

    # Pages whose title starts with a Jira-style key are epics; ``None`` disables epic detection.
    epic_title_pattern: str | None = r"^(?P<key>[A-Z][A-Z0-9]+-\d+)\b"
    template_titles: tuple[str, ...] = ()
    template_title_patterns: tuple[str, ...] = ()
    template_labels: tuple[str, ...] = ("template",)
    dashboard_titles: tuple[str, ...] = ()
    dashboard_title_patterns: tuple[str, ...] = ()
    index_dashboards: bool = False
    exclude_titles: tuple[str, ...] = ()
    exclude_title_patterns: tuple[str, ...] = ()
    exclude_labels: tuple[str, ...] = ()

    @staticmethod
    def _match(title: str, exact: tuple[str, ...], patterns: tuple[str, ...]) -> bool:
        return title in exact or any(re.search(p, title) for p in patterns)

    def is_template(self, title: str, labels: tuple[str, ...] = ()) -> bool:
        return self._match(title, self.template_titles, self.template_title_patterns) or bool(
            set(labels) & set(self.template_labels)
        )

    def is_dashboard(self, title: str) -> bool:
        return self._match(title, self.dashboard_titles, self.dashboard_title_patterns)

    def exclusion_reason(self, title: str, labels: tuple[str, ...] = ()) -> str | None:
        if self._match(title, self.exclude_titles, self.exclude_title_patterns):
            return "excluded by title rule"
        hit = set(labels) & set(self.exclude_labels)
        return f"excluded by label {sorted(hit)}" if hit else None


@dataclass(frozen=True)
class SpaceSettings:
    key: str
    include_blogposts: bool = False
    # Groups that can see an unrestricted page in this space (space permission).
    acl_groups: tuple[str, ...] = ("confluence-users",)
    # Ingest only these sub-trees (page ids); empty = the whole space.
    root_page_ids: tuple[str, ...] = ()
    # Skip these pages *and everything below them* (e.g. an HR section inside a space).
    exclude_page_ids: tuple[str, ...] = ()
    rules: PageRules = field(default_factory=PageRules)


@dataclass(frozen=True)
class ConfluenceSettings:
    base_url: str = ""
    pat: str = ""
    user_email: str = ""
    api_token: str = ""
    # Explicit spaces. With ``discover_spaces`` every global space visible to the service
    # account is ingested (minus ``exclude_spaces``); explicit entries then act as overrides.
    spaces: tuple[SpaceSettings, ...] = ()
    discover_spaces: bool = False
    exclude_spaces: tuple[str, ...] = ()
    space_defaults: SpaceSettings = field(default_factory=lambda: SpaceSettings(key="*"))
    include_archived: bool = False
    include_resolved_comments: bool = False
    fetch_comments: bool = True
    fetch_attachments: bool = True
    attachment_max_bytes: int = 20 * 1024 * 1024
    include_max_depth: int = 3
    jira_project_keys: tuple[str, ...] = ()
    http: HttpSettings = field(default_factory=HttpSettings)

    def require_connection(self) -> None:
        if not self.base_url:
            raise ConfigError("CONFLUENCE_BASE_URL is not set")
        if not self.pat and not (self.user_email and self.api_token):
            raise ConfigError(
                "Set CONFLUENCE_PAT (Data Center) or CONFLUENCE_USER_EMAIL + CONFLUENCE_API_TOKEN"
            )

    def space(self, key: str) -> SpaceSettings:
        """Settings for any space key: its explicit entry, or the defaults."""
        for s in self.spaces:
            if s.key == key:
                return s
        return replace(self.space_defaults, key=key)

    def resolve_spaces(self, discovered: list[str] | None = None) -> list[SpaceSettings]:
        keys = [s.key for s in self.spaces]
        if self.discover_spaces:
            keys += [k for k in discovered or [] if k not in keys]
        excluded = {k.upper() for k in self.exclude_spaces}
        return [self.space(k) for k in keys if k.upper() not in excluded]


@dataclass(frozen=True)
class ChunkingSettings:
    target_tokens: int = 500
    max_tokens: int = 800
    min_tokens: int = 120
    overlap_tokens: int = 60
    chars_per_token: float = 3.5


@dataclass(frozen=True)
class StorageSettings:
    database_path: str = "data/rogers_rag.db"

    def resolved_path(self) -> Path:
        path = Path(self.database_path)
        return path if path.is_absolute() else PROJECT_ROOT / path


@dataclass(frozen=True)
class Settings:
    confluence: ConfluenceSettings = field(default_factory=ConfluenceSettings)
    chunking: ChunkingSettings = field(default_factory=ChunkingSettings)
    storage: StorageSettings = field(default_factory=StorageSettings)


def _tuple(value: Any) -> tuple:
    return tuple(value or ())


_RULE_TUPLES = {f.name for f in fields(PageRules) if f.name not in ("epic_title_pattern", "index_dashboards")}


def _rules(raw: dict[str, Any] | None, base: PageRules) -> PageRules:
    raw = raw or {}
    unknown = set(raw) - {f.name for f in fields(PageRules)}
    if unknown:
        raise ConfigError(f"Unknown page_rules keys: {sorted(unknown)}")
    values = {k: (_tuple(v) if k in _RULE_TUPLES else v) for k, v in raw.items()}
    for pattern in [values.get("epic_title_pattern")] + [
        p for k in ("template_title_patterns", "dashboard_title_patterns", "exclude_title_patterns")
        for p in values.get(k, ())
    ]:
        if pattern:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ConfigError(f"Invalid regex {pattern!r} in page_rules: {exc}") from exc
    return replace(base, **values)


def _space(raw: dict[str, Any], base: SpaceSettings) -> SpaceSettings:
    return SpaceSettings(
        key=str(raw.get("key", base.key)),
        include_blogposts=bool(raw.get("include_blogposts", base.include_blogposts)),
        acl_groups=_tuple(raw["acl_groups"]) if "acl_groups" in raw else base.acl_groups,
        root_page_ids=tuple(str(p) for p in raw.get("root_page_ids") or base.root_page_ids),
        exclude_page_ids=tuple(str(p) for p in raw.get("exclude_page_ids") or base.exclude_page_ids),
        rules=_rules(raw.get("page_rules"), base.rules),
    )


def _parse_spaces(c: dict[str, Any]) -> tuple[bool, tuple[SpaceSettings, ...], SpaceSettings]:
    defaults = _space(c.get("space_defaults") or {}, SpaceSettings(key="*"))
    spec: Any = os.environ.get("CONFLUENCE_SPACES") or c.get("spaces") or []
    if isinstance(spec, str):
        spec = "all" if spec.strip().lower() in ("all", "*") else [k.strip() for k in spec.split(",")]
    discover = spec == "all"
    entries = [] if discover else [e if isinstance(e, dict) else {"key": e} for e in spec if e]
    entries += c.get("space_overrides") or []
    explicit: dict[str, SpaceSettings] = {}
    for e in entries:
        explicit[str(e["key"])] = _space(e, replace(explicit.get(str(e["key"]), defaults),
                                                    key=str(e["key"])))
    return discover, tuple(explicit.values()), defaults


def load_settings(sources_file: Path | None = None) -> Settings:
    load_dotenv()
    path = sources_file or DEFAULT_SOURCES_FILE
    raw: dict[str, Any] = {}
    if path.is_file():
        raw = _expand(yaml.safe_load(path.read_text(encoding="utf-8")) or {})

    c = raw.get("confluence", {}) or {}
    discover, spaces, defaults = _parse_spaces(c)

    confluence = ConfluenceSettings(
        base_url=(os.environ.get("CONFLUENCE_BASE_URL") or c.get("base_url") or "").rstrip("/"),
        pat=os.environ.get("CONFLUENCE_PAT", ""),
        user_email=os.environ.get("CONFLUENCE_USER_EMAIL", ""),
        api_token=os.environ.get("CONFLUENCE_API_TOKEN", ""),
        spaces=spaces,
        discover_spaces=discover,
        exclude_spaces=_tuple(c.get("exclude_spaces")),
        space_defaults=defaults,
        include_archived=bool(c.get("include_archived", False)),
        include_resolved_comments=bool(c.get("include_resolved_comments", False)),
        fetch_comments=bool(c.get("fetch_comments", True)),
        fetch_attachments=bool(c.get("fetch_attachments", True)),
        attachment_max_bytes=int(c.get("attachment_max_bytes", 20 * 1024 * 1024)),
        include_max_depth=int(c.get("include_max_depth", 3)),
        jira_project_keys=_tuple(c.get("jira_project_keys")),
        http=HttpSettings(**(c.get("http") or {})),
    )
    chunking = ChunkingSettings(**(raw.get("chunking") or {}))
    storage_raw = raw.get("storage") or {}
    storage = StorageSettings(
        database_path=os.environ.get("ROGERS_RAG_DB_PATH")
        or storage_raw.get("database_path", StorageSettings.database_path)
    )
    if chunking.max_tokens <= chunking.target_tokens:
        raise ConfigError("chunking.max_tokens must be greater than chunking.target_tokens")
    return Settings(confluence=confluence, chunking=chunking, storage=storage)
