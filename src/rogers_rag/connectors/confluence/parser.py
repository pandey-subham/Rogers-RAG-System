"""Confluence storage format (XHTML) → canonical Markdown + typed blocks (design doc section 6).

The parser is pure: it never calls Confluence. User names and included pages are obtained via
the optional ``user_resolver`` / ``include_resolver`` callbacks supplied by the loader.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from xml.etree.ElementTree import Element
from xml.etree.ElementTree import ParseError as XmlParseError

from defusedxml import DefusedXmlException

from rogers_rag.connectors.confluence.markup import (
    AUDIT_SEPARATOR_TAGS,
    AUDIT_SKIP_TAGS,
    CODE_MACROS,
    DIAGRAM_MACROS,
    EMOTICONS,
    FILE_MACROS,
    GENERIC_LEVEL,
    INLINE_MACROS,
    NAV_MACROS,
    PANEL_MACROS,
    REPORT_MACROS,
    SC,
    SKIPPED_SOURCE_MACROS,
    SO,
    TRANSPARENT_BLOCK_TAGS,
    TRANSPARENT_MACROS,
    Line,
    attr,
    audit_view,
    child,
    code_lines,
    escape_pipes,
    find_desc,
    h,
    hs,
    indent_lines,
    is_block,
    is_macro,
    list_marker,
    macro_name,
    norm_text,
    parse_storage_xml,
    plain,
    qname,
    truncate,
    visible,
)
from rogers_rag.domain.document import (
    Block,
    ParseStats,
    References,
    SplitPoint,
    StructuredDocument,
    TableInfo,
)

PARSER_VERSION = "1"

_JIRA_KEY_RE = re.compile(r"(?<![A-Za-z0-9_-])([A-Z][A-Z0-9]+-\d+)(?![A-Za-z0-9_])")
_TEMPLATE_TEXT_RE = re.compile(r"^\s*<[^<>]{2,}>\s*$")
_IMAGE_ONLY_RE = re.compile(r"^(\s*!\[[^\]]*\]\([^)]*\)\s*)+$")
_GLUE_BEFORE_RE = re.compile(f"(?<=\\w){SO}")
_GLUE_AFTER_RE = re.compile(f"{SC}(?=\\w)")
_POINT_LIMIT = 120
_LEAD_IN_LIMIT = 400


@dataclass(frozen=True)
class IncludedPage:
    page_id: str
    title: str
    space_key: str
    storage: str


UserResolver = Callable[[str], "str | None"]
IncludeResolver = Callable[[str, str], "IncludedPage | None"]


@dataclass
class ParseContext:
    page_title: str = ""
    space_key: str = ""
    user_resolver: UserResolver | None = None
    include_resolver: IncludeResolver | None = None
    include_max_depth: int = 3
    jira_project_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Ctx:
    container: tuple[str, ...] = ()
    in_panel: bool = False
    nested: bool = False
    list_depth: int = 0
    included_from: str | None = None


@dataclass
class _Item:
    kind: str
    lines: list[Line]
    container: tuple[str, ...] = ()
    heading_level: int | None = None
    heading_text: str | None = None
    table: TableInfo | None = None
    code_language: str | None = None
    code_title: str | None = None
    included_from: str | None = None


@dataclass
class _Cell:
    el: Element | None
    is_th: bool = False


class ConfluenceStorageParser:
    """Stateful per call of :meth:`parse`; create one per thread."""

    def __init__(self) -> None:
        self._reset(ParseContext())

    def _reset(self, ctx: ParseContext) -> None:
        self.ctx = ctx
        self.stats = ParseStats()
        self.refs = References()
        self.user_names: dict[str, str | None] = {}
        self._include_stack: list[str] = []
        self._current_heading: str | None = None
        self._table_counter = 0
        self._cell_cache: dict[int, object] = {}

    # ================================================================== inline rendering

    def _inline_children(self, el: Element) -> str:
        out = [norm_text(el.text)]
        for c in el:
            out.append(self._inline_el(c))
            out.append(norm_text(c.tail))
        # Keep generated values (e.g. "@Name") from gluing onto neighbouring source words.
        text = _GLUE_BEFORE_RE.sub(h(" ") + SO, "".join(out))
        return _GLUE_AFTER_RE.sub(SC + h(" "), text)

    def _wrap(self, marker: str, el: Element) -> str:
        inner = self._inline_children(el)
        core = inner.strip()
        if not visible(core).strip():
            return inner
        lead = inner[: len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()):]
        return f"{lead}{h(marker)}{core}{h(marker)}{trail}"

    def _inline_el(self, el: Element) -> str:
        name = qname(el)
        if name in ("strong", "b"):
            return self._wrap("**", el)
        if name in ("em", "i", "cite"):
            return self._wrap("*", el)
        if name in ("s", "del", "strike"):
            return self._wrap("~~", el)
        if name in ("code", "tt", "kbd", "samp"):
            inner = self._inline_children(el)
            if not inner.strip():
                return inner
            tick = "``" if "`" in inner else "`"
            return f"{h(tick)}{inner}{h(tick)}"
        if name == "br":
            return "\n"
        if name == "a":
            return self._anchor(el)
        if name == "ac:link":
            return self._ac_link(el)
        if name == "ac:image":
            return self._image(el)
        if name == "ac:emoticon":
            key = attr(el, "ac:name") or ""
            return hs(EMOTICONS.get(key) or attr(el, "ac:emoji-fallback") or f":{key}:")
        if name == "time":
            text = self._inline_children(el)
            return text if text.strip() else hs(el.get("datetime") or "")
        if name == "ac:placeholder":
            self.stats.placeholders += 1
            self.stats.drop("placeholder")
            return ""
        if name.startswith("at:"):
            self.stats.drop("template-variable")
            return ""
        if name in ("ac:parameter", "ac:task-id", "ac:task-uuid", "ac:adf-fallback"):
            return ""
        if is_macro(el):
            return self._macro_inline(el)
        if name.startswith("ri:"):
            return ""
        if is_block(el) or name in ("li", "table", "ac:task-list"):
            items = self._flow(el, _Ctx(nested=True))
            return "\n".join(ln.text for ln in self._items_to_lines(items))
        # span, u, sub, sup, font, ac:inline-comment-marker, p (inside cells) … are transparent.
        return self._inline_children(el)

    # ------------------------------------------------------------------ links & references

    @staticmethod
    def _target(url: str) -> str:
        return f"<{url}>" if (" " in url or "(" in url or ")" in url) else url

    def _link(self, text: str, url: str, fallback_text: str) -> str:
        if visible(text).strip():
            return f"{h('[')}{text.strip()}{h('](' + self._target(url) + ')')}"
        return hs(f"[{fallback_text}]({self._target(url)})")

    def _anchor(self, el: Element) -> str:
        href = (el.get("href") or "").strip()
        text = self._inline_children(el)
        if not href:
            return text
        self.refs.urls.append({"url": href, "text": plain(text).strip()})
        return self._link(text, href, href)

    def _link_body(self, el: Element) -> str:
        body = child(el, "ac:link-body")
        if body is not None:
            return self._inline_children(body)
        ptb = child(el, "ac:plain-text-link-body")
        if ptb is not None:
            return norm_text(ptb.text)
        return ""

    def resolve_user(self, key: str) -> str | None:
        if key not in self.user_names:
            resolver = self.ctx.user_resolver
            self.user_names[key] = resolver(key) if resolver else None
            self.refs.user_names[key] = self.user_names[key]
            if key not in self.refs.users:
                self.refs.users.append(key)
        return self.user_names[key]

    def _mention(self, key: str) -> str:
        name = self.resolve_user(key)
        return hs(f"@{name}") if name else hs(f"@user:{key} (unknown user)")

    def _ac_link(self, el: Element) -> str:
        anchor = attr(el, "ac:anchor")
        text = self._link_body(el)
        suffix = f"#{anchor}" if anchor else ""
        for c in el:
            n = qname(c)
            if n == "ri:user":
                key = attr(c, "ri:userkey") or attr(c, "ri:username") or attr(c, "ri:account-id") or ""
                mention = self._mention(key)
                return f"{text.strip()} {mention}" if visible(text).strip() else mention
            if n in ("ri:page", "ri:blog-post"):
                space = attr(c, "ri:space-key") or self.ctx.space_key
                title = attr(c, "ri:content-title") or ""
                self.refs.page_links.append({
                    "type": "page_link", "space": space, "title": title, "anchor": anchor,
                    "text": plain(text).strip(), "blog_post": n == "ri:blog-post",
                    "posting_day": attr(c, "ri:posting-day"),
                })
                return self._link(text, f"confluence:{space}/{title}{suffix}", title)
            if n == "ri:attachment":
                filename = attr(c, "ri:filename") or ""
                if child(c, "ri:page") is None and child(c, "ri:blog-post") is None:
                    self._add_attachment(filename)
                return self._link(text, f"attachment:{filename}", filename)
            if n == "ri:space":
                key = attr(c, "ri:space-key") or ""
                return self._link(text, f"confluence-space:{key}", key)
            if n == "ri:url":
                url = attr(c, "ri:value") or ""
                self.refs.urls.append({"url": url, "text": plain(text).strip()})
                return self._link(text, url, url)
        if anchor:
            self.refs.page_links.append({
                "type": "anchor", "space": self.ctx.space_key, "title": self.ctx.page_title,
                "anchor": anchor, "text": plain(text).strip(),
            })
            return self._link(text, f"#{anchor}", anchor)
        return text

    def _add_attachment(self, filename: str) -> None:
        if filename and filename not in self.refs.attachments:
            self.refs.attachments.append(filename)

    def _image(self, el: Element) -> str:
        alt = attr(el, "ac:alt") or attr(el, "ac:title") or ""
        target = ""
        for c in el:
            n = qname(c)
            if n == "ri:attachment":
                filename = attr(c, "ri:filename") or ""
                if child(c, "ri:page") is None:
                    self._add_attachment(filename)
                    if filename not in self.refs.images:
                        self.refs.images.append(filename)
                target = f"attachment:{filename}"
                alt = alt or filename
            elif n == "ri:url":
                target = attr(c, "ri:value") or ""
                alt = alt or target
        caption_el = child(el, "ac:caption")
        caption = self._inline_children(caption_el).strip() if caption_el is not None else ""
        if visible(caption).strip():
            return f"{h('![')}{caption}{h('](' + self._target(target) + ')')}"
        return hs(f"![{alt}]({self._target(target)})")

    # ------------------------------------------------------------------ macros (inline form)

    def _params(self, el: Element) -> dict[str, Element]:
        return {(attr(p, "ac:name") or ""): p for p in el if qname(p) == "ac:parameter"}

    @staticmethod
    def _param_text(params: dict[str, Element], *names: str) -> str:
        for n in names:
            p = params.get(n)
            if p is not None and (p.text or "").strip():
                return " ".join((p.text or "").split())
        return ""

    def _macro_inline(self, el: Element) -> str:
        name = macro_name(el)
        params = self._params(el)
        if name == "status":
            title = self._param_text(params, "title")
            return hs(f"[Status: {title}]" if title else "[Status]")
        if name == "jira":
            key = self._param_text(params, "key")
            jql = self._param_text(params, "jqlQuery", "jqlquery")
            if key:
                if key not in self.refs.jira_keys:
                    self.refs.jira_keys.append(key)
                return hs(f"[Jira: {key}]")
            if jql:
                self.stats.report_macros += 1
                self.refs.jira_queries.append(jql)
                return hs(f"[Jira query: {jql}]")
            return hs("[Jira]")
        if name == "anchor":
            anchor = self._param_text(params, "", "anchor")
            if anchor:
                self.refs.anchors.append(anchor)
            self.stats.drop("anchor")
            return ""
        if name == "mathinline":
            return hs(f"`{self._param_text(params, 'body')}`")
        if name in DIAGRAM_MACROS:
            diagram = self._param_text(params, "diagramName", "name", "diagramDisplayName")
            if diagram:
                self.refs.diagrams.append(diagram)
            return hs(f"[Diagram: {diagram or name}]")
        if name in FILE_MACROS:
            filename = ""
            p = params.get("name") or params.get("")
            if p is not None:
                att = find_desc(p, "ri:attachment")
                filename = attr(att, "ri:filename") if att is not None else (p.text or "").strip()
                filename = filename or ""
            self._add_attachment(filename)
            return hs(f"[File: {filename}](attachment:{self._target(filename)})")
        # A block macro used in inline position: render its content as joined lines.
        items = self._macro_block(el, _Ctx(nested=True))
        return "\n".join(ln.text for ln in self._items_to_lines(items))

    # ================================================================== block flow

    def _flow(self, parent: Element, ctx: _Ctx) -> list[_Item]:
        return self._flow_seq(parent.text, list(parent), ctx)

    def _flow_seq(self, lead_text: str | None, children: list[Element], ctx: _Ctx) -> list[_Item]:
        items: list[_Item] = []
        buf: list[str] = [norm_text(lead_text)]

        def flush() -> None:
            text = "".join(buf)
            buf.clear()
            items.extend(self._paragraph(text, ctx))

        for c in children:
            if is_block(c):
                flush()
                items.extend(self._block(c, ctx))
            else:
                buf.append(self._inline_el(c))
            buf.append(norm_text(c.tail))
        flush()
        return items

    def _items_to_lines(self, items: list[_Item]) -> list[Line]:
        out: list[Line] = []
        for i, it in enumerate(items):
            if i:
                out.append(Line("", splittable=False))
            out.extend(it.lines)
        return out

    def _paragraph(self, text: str, ctx: _Ctx) -> list[_Item]:
        text = _GLUE_AFTER_RE.sub(SC + h(" "), _GLUE_BEFORE_RE.sub(h(" ") + SO, text))
        rows = [ln.strip() for ln in text.split("\n")]
        rows = [ln for ln in rows if visible(ln).strip()]
        if not rows:
            return []
        lines = [Line(rows[0])] + [Line(r, level=3) for r in rows[1:]]
        kind = "image" if _IMAGE_ONLY_RE.match(visible("\n".join(rows))) else "paragraph"
        return [_Item(kind, lines, container=ctx.container, included_from=ctx.included_from)]

    def _block(self, el: Element, ctx: _Ctx) -> list[_Item]:
        name = qname(el)
        if name == "p":
            return self._flow(el, ctx)
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            return self._heading(el, int(name[1]), ctx)
        if name in ("ul", "ol"):
            lines = self._list(el, ctx.list_depth, (), ctx)
            return [_Item("list", lines, ctx.container, included_from=ctx.included_from)] if lines else []
        if name == "ac:task-list":
            lines = self._task_list(el, ctx.list_depth, (), ctx)
            return [_Item("list", lines, ctx.container, included_from=ctx.included_from)] if lines else []
        if name == "table":
            return self._table(el, ctx)
        if name == "pre":
            return [self._code_item("".join(el.itertext()), None, None, ctx)]
        if name == "blockquote":
            inner = self._items_to_lines(self._flow(el, replace(ctx, nested=True)))
            if not inner:
                return []
            return [_Item("quote", indent_lines(inner, "> "), ctx.container,
                          included_from=ctx.included_from)]
        if name == "hr":
            return []
        if name == "dt":
            text = self._inline_children(el).strip()
            return self._paragraph(f"{h('**')}{text}{h('**')}" if text else "", ctx)
        if name in TRANSPARENT_BLOCK_TAGS:
            return self._flow(el, ctx)
        if is_macro(el):
            return self._macro_block(el, ctx)
        if name == "ac:adf-extension":
            return self._adf_extension(el, ctx)
        if name == "ac:adf-node":
            return self._adf_node(el, ctx)
        return self._flow(el, ctx)

    def _heading(self, el: Element, level: int, ctx: _Ctx) -> list[_Item]:
        text = self._inline_children(el).replace("\n", " ").strip()
        if not plain(text).strip():
            return []
        if ctx.in_panel or ctx.nested:
            return self._paragraph(f"{h('**')}{text}{h('**')}", ctx)
        title = " ".join(plain(text).split())
        self._current_heading = title
        line = Line(h("#" * level + " ") + text)
        return [_Item("heading", [line], ctx.container, heading_level=level, heading_text=title,
                      included_from=ctx.included_from)]

    # ------------------------------------------------------------------ lists

    def _list(self, el: Element, depth: int, parent_path: tuple[str, ...], ctx: _Ctx) -> list[Line]:
        ordered = qname(el) == "ol"
        try:
            n = int(el.get("start") or 1)
        except ValueError:
            n = 1
        out: list[Line] = []
        last_pad = "  "
        last_path = parent_path
        stray = norm_text(el.text).strip()
        if stray:
            out.append(Line(stray))
        for c in el:
            cname = qname(c)
            if cname == "li":
                marker = list_marker(n, depth, ordered)
                n += 1
                item_lines, last_path = self._list_item(c, marker, depth, parent_path, ctx)
                last_pad = " " * (len(marker) + 1)
                out.extend(item_lines)
            elif cname in ("ul", "ol"):
                # Invalid but common: a sub-list placed directly in the parent list.
                sub = self._list(c, depth + 1, last_path, ctx)
                out.extend(indent_lines(sub, last_pad))
            elif cname == "ac:task-list":
                out.extend(indent_lines(self._task_list(c, depth + 1, last_path, ctx), last_pad))
            else:
                lines = self._items_to_lines(self._flow_seq(None, [c], replace(ctx, nested=True)))
                out.extend(indent_lines(lines, last_pad, add_level=10, default_level=15,
                                        point_path=last_path))
                continue
            tail = norm_text(c.tail).strip()
            if tail:
                out.append(Line(h(last_pad) + tail, level=15, point_path=last_path))
        return out

    def _list_item(
        self, li: Element, marker: str, depth: int, parent_path: tuple[str, ...], ctx: _Ctx
    ) -> tuple[list[Line], tuple[str, ...]]:
        children = list(li)
        buf = [norm_text(li.text)]
        idx = 0
        while idx < len(children) and not is_block(children[idx]):
            buf.append(self._inline_el(children[idx]))
            buf.append(norm_text(children[idx].tail))
            idx += 1
        first = "".join(buf)
        rest = children[idx:]
        lead_text: str | None = None
        if not visible(first).strip() and rest and qname(rest[0]) == "p" and not any(
            is_block(x) for x in rest[0]
        ):
            first = self._inline_children(rest[0])
            lead_text = rest[0].tail
            rest = rest[1:]

        first_rows = [r.strip() for r in first.split("\n") if visible(r).strip()] or [""]
        pad = " " * (len(marker) + 1)
        point = truncate(plain(f"{marker} {first_rows[0]}"), _POINT_LIMIT)
        my_path = parent_path + (point,)
        head = h(marker + " ") + first_rows[0] if first_rows[0] else h(marker)
        out = [Line(head, level=depth, point_path=parent_path)]
        out += [Line(h(pad) + r, level=10 + depth, point_path=my_path) for r in first_rows[1:]]

        nested_ctx = replace(ctx, nested=True, list_depth=depth + 1)
        segment: list[Element] = []

        def flush_segment(lead: str | None) -> None:
            if not segment and not norm_text(lead).strip():
                return
            lines = self._items_to_lines(self._flow_seq(lead, list(segment), nested_ctx))
            segment.clear()
            if lines:
                out.append(Line("", splittable=False))
                out.extend(indent_lines(lines, pad, add_level=10 + depth, default_level=15 + depth,
                                        point_path=my_path))

        for c in rest:
            cname = qname(c)
            if cname in ("ul", "ol", "ac:task-list"):
                flush_segment(lead_text)
                lead_text = None
                sub = (self._list(c, depth + 1, my_path, ctx) if cname != "ac:task-list"
                       else self._task_list(c, depth + 1, my_path, ctx))
                out.extend(indent_lines(sub, pad))
                tail = norm_text(c.tail).strip()
                if tail:
                    out.append(Line(h(pad) + tail, level=15 + depth, point_path=my_path))
            else:
                segment.append(c)
        flush_segment(lead_text)
        return out, my_path

    def _task_list(self, el: Element, depth: int, parent_path: tuple[str, ...], ctx: _Ctx) -> list[Line]:
        out: list[Line] = []
        for task in el:
            if qname(task) != "ac:task":
                continue
            status_el = child(task, "ac:task-status")
            done = status_el is not None and (status_el.text or "").strip() == "complete"
            body = child(task, "ac:task-body")
            marker = "- [x]" if done else "- [ ]"
            if body is None:
                out.append(Line(h(marker), level=depth, point_path=parent_path))
                continue
            lines, _ = self._list_item(body, marker, depth, parent_path, ctx)
            out.extend(lines)
        return out

    # ------------------------------------------------------------------ code

    def _code_item(self, code: str, language: str | None, title: str | None, ctx: _Ctx) -> _Item:
        return _Item("code", code_lines(code, language), ctx.container, code_language=language,
                     code_title=title or None, included_from=ctx.included_from)

    # ------------------------------------------------------------------ macros (block form)

    def _macro_block(self, el: Element, ctx: _Ctx) -> list[_Item]:
        name = macro_name(el)
        params = self._params(el)
        rich = child(el, "ac:rich-text-body")
        plain_body = child(el, "ac:plain-text-body")

        if name in CODE_MACROS:
            language = self._param_text(params, "language") if name == "code" else CODE_MACROS[name]
            code = plain_body.text if plain_body is not None and plain_body.text else ""
            if not code and rich is not None:
                code = "".join(rich.itertext())
            title = self._param_text(params, "title")
            return [self._code_item(code, language or None, title, ctx)]
        if name in NAV_MACROS:
            self.stats.drop(name)
            if name in ("children", "pagetree"):
                self.stats.has_children_macro = True
            if name in REPORT_MACROS or name in ("contentbylabel", "content-report-table"):
                self.stats.report_macros += 1
            return []
        if name in ("include", "excerpt-include"):
            return self._include(el, name, ctx)
        if name in REPORT_MACROS and name != "jira":
            self.stats.report_macros += 1
        if name == "excerpt":
            items = self._flow(rich, ctx) if rich is not None else []
            if not self._include_stack and self.stats.page_summary is None and items:
                text = " ".join(plain(ln.text) for it in items for ln in it.lines)
                self.stats.page_summary = truncate(text, 500)
            return items
        if name == "details":
            if rich is not None:
                self._page_properties(rich)
                return self._flow(rich, ctx)
            return []
        if name in PANEL_MACROS:
            if rich is None:
                return []
            title = self._param_text(params, "title", "name")
            label = PANEL_MACROS[name] + (f": {title}" if title else "")
            return self._flow(rich, replace(ctx, container=ctx.container + (label,), in_panel=True))
        if name in TRANSPARENT_MACROS:
            return self._flow(rich, ctx) if rich is not None else []
        if name in REPORT_MACROS or name in ("status", "anchor", "mathinline") or \
                name in DIAGRAM_MACROS or name in FILE_MACROS:
            return self._paragraph(self._macro_inline(el), ctx)

        # Unknown / 3rd-party macro: never silently dropped (6.19).
        self.stats.unknown(name or "unnamed")
        if rich is not None:
            label = f"{name} macro"
            return self._flow(rich, replace(ctx, container=ctx.container + (label,), in_panel=True))
        if plain_body is not None and (plain_body.text or "").strip():
            return [self._code_item(plain_body.text or "", name or None, None, ctx)]
        shown = {k: self._param_text(params, k) for k in params}
        shown = {k: v for k, v in shown.items() if v}
        if shown:
            desc = ", ".join(f"{k}={v}" if k else v for k, v in shown.items())
            return self._paragraph(hs(f"[{name} macro: {desc}]"), ctx)
        return self._paragraph(hs(f"[macro: {name}]"), ctx)

    def _page_properties(self, rich: Element) -> None:
        table = find_desc(rich, "table")
        if table is None:
            return
        for tr in table.iter():
            if qname(tr) != "tr":
                continue
            cells = [c for c in tr if qname(c) in ("td", "th")]
            if len(cells) >= 2:
                key = " ".join(plain(self._inline_children(cells[0])).split())
                value = " ".join(plain(self._inline_children(cells[1])).split())
                if key:
                    self.stats.page_properties[key] = value

    def _adf_extension(self, el: Element, ctx: _Ctx) -> list[_Item]:
        node = child(el, "ac:adf-node")
        fallback = child(el, "ac:adf-fallback")
        if node is not None:
            if fallback is not None:
                self.stats.drop("adf-fallback")
            return self._adf_node(node, ctx)
        return self._flow(fallback, ctx) if fallback is not None else []

    def _adf_node(self, node: Element, ctx: _Ctx) -> list[_Item]:
        kind = attr(node, "ac:type") or node.get("type") or ""
        attrs = {
            (attr(a, "ac:key") or a.get("key") or ""): " ".join((a.text or "").split())
            for a in node if qname(a) == "ac:adf-attribute"
        }
        content = child(node, "ac:adf-content")
        if kind == "decision-list":
            lines = []
            for item in node:
                if qname(item) != "ac:adf-node":
                    continue
                item_content = child(item, "ac:adf-content")
                text = self._inline_children(item_content).strip() if item_content is not None else ""
                state = next((" ".join((a.text or "").split()) for a in item
                              if qname(a) == "ac:adf-attribute" and attr(a, "ac:key") == "state"), "")
                line = hs("- Decision: ") + text + (hs(f" ({state})") if state else "")
                lines.append(Line(line, level=ctx.list_depth))
            return [_Item("list", lines, ctx.container, included_from=ctx.included_from)] if lines else []
        if content is None:
            return []
        if kind == "panel":
            label = "Panel" + (f": {attrs['panel-type']}" if attrs.get("panel-type") else "")
            return self._flow(content, replace(ctx, container=ctx.container + (label,), in_panel=True))
        return self._flow(content, ctx)

    def _include(self, el: Element, name: str, ctx: _Ctx) -> list[_Item]:
        page_el = find_desc(el, "ri:page")
        space = (attr(page_el, "ri:space-key") if page_el is not None else None) or self.ctx.space_key
        title = (attr(page_el, "ri:content-title") if page_el is not None else None) or ""
        ref = {"type": name.replace("-", "_"), "space": space, "title": title,
               "page_id": None, "resolved": False}
        self.refs.includes.append(ref)
        key = f"{space}/{title}"
        resolver = self.ctx.include_resolver
        if (not title or resolver is None or key in self._include_stack
                or len(self._include_stack) >= self.ctx.include_max_depth):
            return self._paragraph(hs(f"[Include not resolved: {key}]"), ctx)
        page = resolver(space, title)
        if page is None:
            return self._paragraph(hs(f"[Include not resolved: {key}]"), ctx)
        ref.update(page_id=page.page_id, resolved=True)
        try:
            root = parse_storage_xml(page.storage)
        except (XmlParseError, DefusedXmlException, ValueError):
            return self._paragraph(_fallback_text(page.storage), ctx)
        if name == "excerpt-include":
            excerpt = next((m for m in root.iter() if is_macro(m) and macro_name(m) == "excerpt"), None)
            body = child(excerpt, "ac:rich-text-body") if excerpt is not None else None
            if body is None:
                return self._paragraph(hs(f"[Excerpt not found: {key}]"), ctx)
            root = body
        sub_ctx = replace(ctx, container=ctx.container + (f"Included from: {page.title}",),
                          in_panel=True, included_from=page.title)
        self._include_stack.append(key)
        try:
            return self._flow(root, sub_ctx)
        finally:
            self._include_stack.pop()

    # ================================================================== tables

    @staticmethod
    def _table_rows(table: Element) -> list[list[Element]]:
        rows: list[Element] = []
        for c in table:
            n = qname(c)
            if n == "tr":
                rows.append(c)
            elif n in ("thead", "tbody", "tfoot"):
                rows.extend(r for r in c if qname(r) == "tr")
        return [[cell for cell in r if qname(cell) in ("td", "th")] for r in rows]

    @staticmethod
    def _span(el: Element, name: str) -> int:
        try:
            return max(1, int(el.get(name) or 1))
        except ValueError:
            return 1

    def _expand_grid(self, rows: list[list[Element]]) -> list[list[_Cell]]:
        """Copy rowspan/colspan values into every covered position (6.4, problem D)."""
        grid: list[list[_Cell]] = []
        pending: dict[tuple[int, int], _Cell] = {}
        for r, cells in enumerate(rows):
            out: list[_Cell] = []
            col = 0
            queue = list(cells)
            while queue or (r, col) in pending:
                if (r, col) in pending:
                    out.append(pending.pop((r, col)))
                    col += 1
                    continue
                el = queue.pop(0)
                cell = _Cell(el, qname(el) == "th")
                rowspan, colspan = self._span(el, "rowspan"), self._span(el, "colspan")
                for _ in range(colspan):
                    out.append(cell)
                    for dr in range(1, rowspan):
                        pending[(r + dr, col)] = cell
                    col += 1
            for key in sorted(k for k in pending if k[0] == r):
                while len(out) < key[1]:
                    out.append(_Cell(None))
                out.append(pending.pop(key))
            grid.append(out)
        width = max((len(r) for r in grid), default=0)
        for row in grid:
            row.extend(_Cell(None) for _ in range(width - len(row)))
        return grid

    def _cell_is_simple(self, cell: _Cell) -> bool:
        if cell.el is None:
            return True
        paragraphs = 0
        for d in cell.el.iter():
            if d is cell.el:
                continue
            n = qname(d)
            if n == "p":
                paragraphs += 1
            elif n in ("ul", "ol", "table", "pre", "blockquote", "ac:task-list", "br", "h1", "h2",
                       "h3", "h4", "h5", "h6", "ac:adf-extension") or is_macro(d) and macro_name(d) not in INLINE_MACROS:
                return False
        return paragraphs <= 1 and len(" ".join(cell.el.itertext())) <= 300

    def _cell_inline(self, cell: _Cell) -> str:
        if cell.el is None:
            return ""
        key = ("inline", id(cell.el))
        if key not in self._cell_cache:
            self._cell_cache[key] = self._inline_children(cell.el).replace("\n", " ").strip()
        return self._cell_cache[key]  # type: ignore[return-value]

    def _cell_lines(self, cell: _Cell) -> list[Line]:
        if cell.el is None:
            return []
        key = ("lines", id(cell.el))
        if key not in self._cell_cache:
            self._cell_cache[key] = self._items_to_lines(self._flow(cell.el, _Ctx(nested=True)))
        return self._cell_cache[key]  # type: ignore[return-value]

    def _table(self, el: Element, ctx: _Ctx) -> list[_Item]:
        self._table_counter += 1
        table_id = self._table_counter
        items: list[_Item] = []
        caption_el = child(el, "caption")
        caption = self._inline_children(caption_el).strip() if caption_el is not None else ""
        if visible(caption).strip():
            items.extend(self._paragraph(f"{h('**')}{caption}{h('**')}", ctx))
        grid = self._expand_grid(self._table_rows(el))
        if not grid or not grid[0]:
            return items
        name = truncate(plain(caption).strip() or self._current_heading or "Table", 120)

        header_count = 0
        for row in grid:
            real = [c for c in row if c.el is not None]
            if real and all(c.is_th for c in real):
                header_count += 1
            else:
                break
        key_value = False
        if header_count == 0:
            key_value = len(grid) > 1 and all(row[0].is_th for row in grid)
            header_count = 0 if key_value else 1
        elif header_count >= len(grid):
            header_count = 1
        header, data = grid[:header_count], grid[header_count:]

        simple = all(self._cell_is_simple(c) for row in grid for c in row)
        if simple or not data:
            items.append(self._grid_item(header, data, name, table_id, ctx))
        else:
            items.extend(self._record_items(header, data, name, table_id, ctx))
        return items

    def _grid_item(
        self, header: list[list[_Cell]], data: list[list[_Cell]], name: str, table_id: int, ctx: _Ctx
    ) -> _Item:
        ncols = len((header or data)[0])

        def row_line(row: list[_Cell]) -> str:
            cells = [escape_pipes(self._cell_inline(c)) for c in row]
            return hs("| ") + hs(" | ").join(cells) + hs(" |")

        head_rows = [row_line(r) for r in header] or [hs("|" + "   |" * ncols)]
        separator = hs("| " + " | ".join("---" for _ in range(ncols)) + " |")
        head_lines = [head_rows[0], separator, *head_rows[1:]]
        prefix = "\n".join(visible(x) for x in head_lines) + "\n"
        lines = [Line(x, splittable=False) for x in head_lines]
        for i, row in enumerate(data, 1):
            # Cutting before row 1 would leave a header-only part, so it is the worst cut.
            lines.append(Line(row_line(row), level=0 if i > 1 else 5, prefix=prefix, row=i))
        total = len(data)
        info = TableInfo(name, "grid", tuple(range(1, total + 1)), total, table_id)
        return _Item("table", lines, ctx.container, table=info, included_from=ctx.included_from)

    def _record_items(
        self, header: list[list[_Cell]], data: list[list[_Cell]], name: str, table_id: int, ctx: _Ctx
    ) -> list[_Item]:
        ncols = len(data[0])
        col_names: list[str] = []
        for j in range(ncols):
            seen: list[str] = []
            for row in header:
                text = self._cell_inline(row[j])
                if visible(text).strip() and plain(text) not in [plain(s) for s in seen]:
                    seen.append(text)
            col_names.append(hs(" / ").join(seen) if seen else hs(f"Column {j + 1}"))

        total = len(data)
        items: list[_Item] = []
        for r, row in enumerate(data, 1):
            lines: list[Line] = []
            if ctx.nested:
                lines.append(Line(hs(f"Row {r} of {total}:"), splittable=False))
            for j, cell in enumerate(row):
                entry = hs("- ") + col_names[j] + hs(":")
                empty = Line(entry + hs(" (empty)"), level=0, row=r)
                if cell.el is None:
                    lines.append(empty)
                elif self._cell_is_simple(cell):
                    value = self._cell_inline(cell)
                    lines.append(Line(entry + " " + value, level=0, row=r)
                                 if visible(value).strip() else empty)
                else:
                    sub = self._cell_lines(cell)
                    if not sub:
                        lines.append(empty)
                    else:
                        lines.append(Line(entry, level=0, row=r))
                        lines.extend(indent_lines(sub, "  ", add_level=10, default_level=15))
            lines[0] = replace(lines[0], splittable=False)
            info = TableInfo(name, "record", (r,), total, table_id)
            items.append(_Item("table", lines, ctx.container, table=info,
                               included_from=ctx.included_from))
        return items

    # ================================================================== assembly

    def parse(self, xhtml: str, ctx: ParseContext | None = None) -> StructuredDocument:
        self._reset(ctx or ParseContext())
        try:
            root = parse_storage_xml(xhtml or "")
        except (XmlParseError, DefusedXmlException, ValueError):
            return self._fallback(xhtml or "")
        items = self._flow(root, _Ctx())
        blocks, marked = self._to_blocks(items)
        self._mark_incomplete(blocks)
        return self._finish(blocks, marked)

    def _to_blocks(self, items: list[_Item]) -> tuple[list[Block], list[str]]:
        blocks: list[Block] = []
        marked: list[str] = []
        stack: list[tuple[int, str]] = []
        table_lead: dict[int, str | None] = {}
        for it in items:
            if it.kind == "heading" and it.heading_level is not None:
                while stack and stack[-1][0] >= it.heading_level:
                    stack.pop()
                stack.append((it.heading_level, it.heading_text or ""))
            path = tuple(t for _, t in stack)
            text = "\n".join(ln.text for ln in it.lines)
            markdown = visible(text)
            if not markdown.strip():
                continue
            split_points: list[SplitPoint] = []
            offset = 0
            for i, ln in enumerate(it.lines):
                if i and ln.splittable:
                    level = ln.level if ln.level is not None else GENERIC_LEVEL
                    split_points.append(
                        SplitPoint(offset, level, ln.point_path, ln.prefix, ln.suffix, ln.row)
                    )
                offset += len(visible(ln.text)) + 1
            block = Block(
                kind=it.kind, markdown=markdown, heading_path=path, container=it.container,
                table=it.table, code_language=it.code_language, code_title=it.code_title,
                split_points=split_points, glue_next=it.kind == "heading",
                included_from=it.included_from, heading_level=it.heading_level,
            )
            prev = blocks[-1] if blocks else None
            if it.table is not None and it.table.table_id in table_lead:
                block.lead_in = table_lead[it.table.table_id]
            elif (
                prev is not None and prev.kind == "paragraph" and prev.heading_path == path
                and prev.container == block.container and len(prev.markdown) <= _LEAD_IN_LIMIT
                and (block.kind in ("code", "table", "image")
                     or (block.kind == "list" and prev.markdown.rstrip().endswith(":")))
            ):
                prev.glue_next = True
                block.lead_in = truncate(plain(marked[-1]), 240)
            if it.table is not None:
                table_lead.setdefault(it.table.table_id, block.lead_in)
            blocks.append(block)
            marked.append(text)
        return blocks, marked

    def _mark_incomplete(self, blocks: list[Block]) -> None:
        """Flag sections that are empty or only hold typed template hints (6.16)."""
        for i, b in enumerate(blocks):
            if b.kind != "heading":
                continue
            j = i + 1
            content: list[Block] = []
            while j < len(blocks) and blocks[j].kind != "heading":
                content.append(blocks[j])
                j += 1
            deeper_next = (j < len(blocks) and (blocks[j].heading_level or 0) > (b.heading_level or 0))
            if not content and deeper_next:
                continue
            if all(c.kind == "paragraph" and _TEMPLATE_TEXT_RE.match(c.markdown) for c in content):
                b.incomplete = True
                for c in content:
                    c.incomplete = True
                self.stats.incomplete_sections.append(b.heading_path[-1] if b.heading_path else "")

    def _finish(self, blocks: list[Block], marked: list[str]) -> StructuredDocument:
        markdown = "\n\n".join(b.markdown for b in blocks)
        offsets: list[int] = []
        pos = 0
        for b in blocks:
            offsets.append(pos)
            pos += len(b.markdown) + 2
        allowed = set(self.ctx.jira_project_keys)
        for key in _JIRA_KEY_RE.findall(markdown):
            if (not allowed or key.split("-")[0] in allowed) and key not in self.refs.jira_keys:
                self.refs.jira_keys.append(key)
        audit = "\n\n".join(audit_view(t) for t in marked)
        return StructuredDocument(markdown, blocks, offsets, self.refs, self.stats, audit)

    def _fallback(self, xhtml: str) -> StructuredDocument:
        """Broken storage XML: keep all text, lose structure, flag the page (6.20)."""
        self.stats.used_fallback = True
        blocks: list[Block] = []
        marked: list[str] = []
        for para in re.split(r"\n\s*\n", _fallback_text(xhtml)):
            rows = [r.strip() for r in para.split("\n") if r.strip()]
            if not rows:
                continue
            split_points = []
            offset = len(rows[0]) + 1
            for r in rows[1:]:
                split_points.append(SplitPoint(offset, 3))
                offset += len(r) + 1
            md = "\n".join(rows)
            blocks.append(Block("paragraph", md, split_points=split_points))
            marked.append(md)
        return self._finish(blocks, marked)


# ====================================================================== module helpers


class _TextExtractor(HTMLParser):
    _BLOCK = frozenset({"p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5",
                        "h6", "table", "ul", "ol", "pre", "blockquote"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self._BLOCK or tag.startswith("ac:"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._BLOCK or tag.startswith("ac:"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def unknown_decl(self, data: str) -> None:
        if data.startswith("CDATA["):
            self.parts.append(data[6:])


def _fallback_text(xhtml: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(xhtml)
    extractor.close()
    lines = [norm_text(ln).strip() for ln in "".join(extractor.parts).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def extract_source_text(xhtml: str) -> tuple[str, bool]:
    """Text of the raw storage XHTML that must survive into the canonical Markdown (check 1).

    Ignores only what the design allows: placeholders, template variables, macro parameters,
    navigation/include macros and the ADF fallback copy. Returns ``(text, used_fallback)``.
    """
    try:
        root = parse_storage_xml(xhtml or "")
    except (XmlParseError, DefusedXmlException, ValueError):
        return _fallback_text(xhtml or ""), True
    out: list[str] = []

    def walk(el: Element) -> None:
        name = qname(el)
        if name in AUDIT_SKIP_TAGS or name.startswith(("at:", "ri:")):
            return
        if is_macro(el) and macro_name(el) in SKIPPED_SOURCE_MACROS:
            return
        if name == "ac:adf-extension" and child(el, "ac:adf-node") is None:
            fallback = child(el, "ac:adf-fallback")
            if fallback is not None:
                el = fallback
        separator = name in AUDIT_SEPARATOR_TAGS
        if separator:
            out.append(" ")
        out.append(norm_text(el.text))
        for c in el:
            walk(c)
            out.append(norm_text(c.tail))
        if separator:
            out.append(" ")

    walk(root)
    return "".join(out), False
