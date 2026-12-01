"""Page tree: walk, classification, epic-key inheritance and effective ACL (design doc 5 and 11)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from rogers_rag.connectors.confluence.client import LISTING_EXPAND
from rogers_rag.core.config import ConfluenceSettings, PageRules, SpaceSettings
from rogers_rag.core.logging import get_logger

log = get_logger(__name__)


class TreeClient(Protocol):
    def iter_space_root_pages(self, space_key: str, content_type: str = "page") -> Iterable[dict[str, Any]]: ...
    def iter_child_pages(self, page_id: str) -> Iterable[dict[str, Any]]: ...
    def get_restrictions(self, page_id: str) -> dict[str, Any]: ...
    def get_page(self, page_id: str, expand: str = ...) -> dict[str, Any]: ...


@dataclass
class PageNode:
    page_id: str
    title: str
    space_key: str
    content_type: str = "page"
    status: str = "current"
    version: int = 0
    parent_id: str | None = None
    ancestor_ids: tuple[str, ...] = ()
    ancestor_titles: tuple[str, ...] = ()
    depth: int = 0
    position: int = 0
    child_ids: list[str] = field(default_factory=list)
    own_restrictions: dict[str, list[str]] | None = None
    restriction_levels: list[dict[str, list[str]]] = field(default_factory=list)
    url: str = ""
    page_kind: str = "page"
    epic_key: str | None = None
    excluded_reason: str | None = None


def read_restrictions(payload: dict[str, Any]) -> dict[str, list[str]] | None:
    """Own view restriction of a page, or ``None`` when the page has none."""
    read = (payload.get("restrictions") or {}).get("read") or {}
    restr = read.get("restrictions") or {}
    users = [
        u.get("userKey") or u.get("username") or u.get("accountId") or ""
        for u in (restr.get("user") or {}).get("results", [])
    ]
    groups = [g.get("name", "") for g in (restr.get("group") or {}).get("results", [])]
    users, groups = sorted(u for u in users if u), sorted(g for g in groups if g)
    return {"users": users, "groups": groups} if (users or groups) else None


def has_restriction_data(payload: dict[str, Any]) -> bool:
    return "read" in (payload.get("restrictions") or {})


def effective_acl(levels: list[dict[str, list[str]]], space_groups: Iterable[str]) -> dict[str, Any]:
    """Space permission ∩ every ancestor's view restriction ∩ the page's own restriction.

    A viewer must satisfy *every* restricted level. The flattened ``groups``/``users`` lists (used
    as vector-store filters) are therefore the intersection across levels – conservative by
    design: if levels cannot be expressed as one list, fewer people see the chunk, never more.
    """
    if not levels:
        return {"groups": sorted(set(space_groups)), "users": [], "levels": [], "restricted": False}
    groups = set(levels[0].get("groups", []))
    users = set(levels[0].get("users", []))
    for lvl in levels[1:]:
        groups &= set(lvl.get("groups", []))
        users &= set(lvl.get("users", []))
    return {"groups": sorted(groups), "users": sorted(users), "levels": levels, "restricted": True}


def _epic_key(pattern: re.Pattern[str] | None, title: str) -> str | None:
    m = pattern.search(title) if pattern else None
    if not m:
        return None
    return m.group("key") if "key" in pattern.groupindex else m.group(0)  # type: ignore[union-attr]


def classify(
    title: str,
    ancestor_titles: tuple[str, ...],
    rules: PageRules,
    content_words: int | None = None,
    report_macros: int = 0,
    labels: tuple[str, ...] = (),
) -> tuple[str, str | None]:
    """Return ``(page_kind, epic_key)`` (design doc 5.3.2 / 5.3.3) using the space's rules.

    ``content_words`` is only known after parsing; ``None`` means "not parsed yet".
    """
    pattern = re.compile(rules.epic_title_pattern) if rules.epic_title_pattern else None
    epic_key = _epic_key(pattern, title)
    ancestor_key = next(
        (k for k in (_epic_key(pattern, t) for t in reversed(ancestor_titles)) if k), None
    )

    if rules.is_template(title, labels):
        return "template", epic_key or ancestor_key
    if rules.is_dashboard(title):
        return "dashboard", epic_key or ancestor_key
    if content_words is not None and report_macros > 0 and content_words < 50:
        return "dashboard", epic_key or ancestor_key
    if ancestor_key:
        return "epic_subpage", epic_key or ancestor_key
    if epic_key:
        return "epic", epic_key
    if content_words == 0:
        return "folder", None
    return "page", None


def _node_from_listing(
    item: dict[str, Any], space_key: str, parent: PageNode | None, position: int, base_url: str
) -> PageNode:
    webui = (item.get("_links") or {}).get("webui", "")
    return PageNode(
        page_id=str(item["id"]),
        title=item.get("title", ""),
        space_key=space_key,
        content_type=item.get("type", "page"),
        status=item.get("status", "current"),
        version=int((item.get("version") or {}).get("number") or 0),
        parent_id=parent.page_id if parent else None,
        ancestor_ids=(parent.ancestor_ids + (parent.page_id,)) if parent else (),
        ancestor_titles=(parent.ancestor_titles + (parent.title,)) if parent else (),
        depth=(parent.depth + 1) if parent else 0,
        position=position,
        url=f"{base_url}{webui}" if webui else f"{base_url}/pages/viewpage.action?pageId={item['id']}",
    )


def walk_space(client: TreeClient, space: SpaceSettings, settings: ConfluenceSettings) -> list[PageNode]:
    """Depth-first walk; child order = sidebar order (``position``).

    Starts at the space root pages, or only at ``space.root_page_ids`` when configured (their
    real ancestors are still used for location labels, epic keys and inherited restrictions).
    """
    nodes: list[PageNode] = []
    seen: set[str] = set()

    def visit(item: dict[str, Any], parent: PageNode | None, position: int) -> None:
        node = _node_from_listing(item, space.key, parent, position, settings.base_url)
        if node.page_id in seen or node.page_id in space.exclude_page_ids:
            return
        seen.add(node.page_id)
        if not has_restriction_data(item):
            item = {**item, **client.get_restrictions(node.page_id)}
        node.own_restrictions = read_restrictions(item)
        parent_levels = parent.restriction_levels if parent else []
        node.restriction_levels = parent_levels + ([node.own_restrictions] if node.own_restrictions else [])
        node.page_kind, node.epic_key = classify(node.title, node.ancestor_titles, space.rules)
        nodes.append(node)
        for pos, child in enumerate(client.iter_child_pages(node.page_id)):
            node.child_ids.append(str(child["id"]))
            visit(child, node, pos)

    if space.root_page_ids:
        for pos, root_id in enumerate(space.root_page_ids):
            payload = client.get_page(root_id, expand=LISTING_EXPAND + ",ancestors")
            visit(payload, _context_parent(client, payload, space), pos)
    else:
        for pos, root in enumerate(client.iter_space_root_pages(space.key)):
            visit(root, None, pos)
    log.info("Space %s: tree walk found %d pages", space.key, len(nodes))
    return nodes


def _context_parent(client: TreeClient, payload: dict[str, Any], space: SpaceSettings) -> PageNode | None:
    """A not-ingested stand-in for the real parent of a configured sub-tree root."""
    ancestors = payload.get("ancestors") or []
    if not ancestors:
        return None
    levels = []
    for anc in ancestors:
        own = read_restrictions(client.get_restrictions(str(anc["id"])))
        if own:
            levels.append(own)
    return PageNode(
        page_id=str(ancestors[-1]["id"]),
        title=ancestors[-1].get("title", ""),
        space_key=space.key,
        ancestor_ids=tuple(str(a["id"]) for a in ancestors[:-1]),
        ancestor_titles=tuple(a.get("title", "") for a in ancestors[:-1]),
        depth=len(ancestors) - 1,
        restriction_levels=levels,
    )


def in_scope(space: SpaceSettings, page_id: str, ancestor_ids: Iterable[str]) -> bool:
    ancestors = {page_id, *ancestor_ids}
    if ancestors & set(space.exclude_page_ids):
        return False
    return not space.root_page_ids or bool(ancestors & set(space.root_page_ids))
