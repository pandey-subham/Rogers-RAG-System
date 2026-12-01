"""Low-level helpers for the Confluence storage-format parser.

Generated-syntax markers
------------------------
While rendering, every piece of Markdown syntax that we *add* (``**``, ``#``, list markers,
table pipes, link targets, mention names, …) is wrapped in private-use marker characters:

* ``h(s)``  – hidden, no word boundary (``**``, ``[`` …)
* ``hs(s)`` – hidden, acts as a word boundary (``| ``, ``@Name``, ``[Jira: X]`` …)

``visible()`` removes the markers → canonical Markdown.
``audit_view()`` removes the marked regions → only text that came from the source.
The word audit (check 1) compares ``audit_view()`` with the words of the raw storage XHTML.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from html.entities import name2codepoint
from xml.etree.ElementTree import Element

import defusedxml.ElementTree as SafeET

HO, HC, SO, SC = "\ue000", "\ue001", "\ue002", "\ue003"
_MARKERS_RE = re.compile("[\ue000-\ue003]")
_HIDDEN_RE = re.compile("\ue000[^\ue001]*\ue001")
_SEP_RE = re.compile("\ue002[^\ue003]*\ue003")
_ANY_HIDDEN_RE = re.compile("(\ue000[^\ue001]*\ue001|\ue002[^\ue003]*\ue003)")


def h(s: str) -> str:
    return f"{HO}{s}{HC}" if s else ""


def hs(s: str) -> str:
    return f"{SO}{s}{SC}" if s else ""


def visible(s: str) -> str:
    return _MARKERS_RE.sub("", s)


def audit_view(s: str) -> str:
    return _SEP_RE.sub(" ", _HIDDEN_RE.sub("", s))


def plain(s: str) -> str:
    """Human-readable text for labels: drops syntax but keeps generated values (names, statuses)."""
    return _MARKERS_RE.sub("", _HIDDEN_RE.sub("", s))


def escape_pipes(s: str) -> str:
    """Escape ``|`` only in source text (never inside generated regions)."""
    parts = _ANY_HIDDEN_RE.split(s)
    return "".join(
        p if _ANY_HIDDEN_RE.fullmatch(p) else p.replace("|", h("\\") + "|") for p in parts
    )


# --------------------------------------------------------------------------- text normalisation

_INVISIBLE = {ord(c): None for c in "\u200b\u200c\u200d\u2060\ufeff\u00ad\ue000\ue001\ue002\ue003"}
_WS_RE = re.compile(r"[ \t\r\n\f\v]+")


def norm_text(s: str | None) -> str:
    """Normalise an XHTML text node: drop invisible chars, nbsp → space, collapse whitespace."""
    if not s:
        return ""
    return _WS_RE.sub(" ", s.translate(_INVISIBLE).replace("\xa0", " "))


def norm_for_audit(s: str) -> str:
    return s.translate(_INVISIBLE).replace("\xa0", " ")


def truncate(s: str, limit: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------- XML

NS = {
    "ac": "http://atlassian.com/content",
    "ri": "http://atlassian.com/resource/identifier",
    "at": "http://atlassian.com/template",
}
_NS_PREFIX = {v: k for k, v in NS.items()}
_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")
_CDATA_RE = re.compile(r"(<!\[CDATA\[.*?\]\]>)", re.DOTALL)
_PREFIX_RE = re.compile(r"</?([A-Za-z][\w.-]*):[A-Za-z]|\s([A-Za-z][\w.-]*):[A-Za-z][\w.-]*\s*=")
_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}


def _fix_entities(fragment: str) -> str:
    def repl(m: re.Match[str]) -> str:
        name = m.group(1)
        if name in _XML_ENTITIES:
            return m.group(0)
        cp = name2codepoint.get(name)
        return f"&#{cp};" if cp else f"&amp;{name};"

    parts = _CDATA_RE.split(fragment)
    return "".join(p if p.startswith("<![CDATA[") else _ENTITY_RE.sub(repl, p) for p in parts)


def parse_storage_xml(xhtml: str) -> Element:
    """Parse a storage-format fragment safely (defusedxml blocks XXE / entity expansion)."""
    fixed = _fix_entities(xhtml)
    outside_cdata = "".join(p for p in _CDATA_RE.split(fixed) if not p.startswith("<![CDATA["))
    prefixes = {a or b for a, b in _PREFIX_RE.findall(outside_cdata)} - {"xml", "xmlns"}
    decls = " ".join(f'xmlns:{p}="{NS.get(p, "urn:confluence:" + p)}"' for p in sorted(prefixes | set(NS)))
    return SafeET.fromstring(f"<root {decls}>{fixed}</root>")


def qname(el: Element) -> str:
    tag = el.tag
    if not isinstance(tag, str):
        return ""
    if tag.startswith("{"):
        uri, local = tag[1:].split("}", 1)
        prefix = _NS_PREFIX.get(uri) or uri.removeprefix("urn:confluence:")
        return f"{prefix}:{local}"
    return tag.lower()


def attr(el: Element, name: str) -> str | None:
    if ":" in name:
        prefix, local = name.split(":", 1)
        return el.get(f"{{{NS[prefix]}}}{local}")
    return el.get(name)


def child(el: Element, name: str) -> Element | None:
    for c in el:
        if qname(c) == name:
            return c
    return None


def find_desc(el: Element, name: str) -> Element | None:
    for d in el.iter():
        if d is not el and qname(d) == name:
            return d
    return None


def macro_name(el: Element) -> str:
    return (attr(el, "ac:name") or "").strip().lower()


def is_macro(el: Element) -> bool:
    return qname(el) in ("ac:structured-macro", "ac:macro")


# --------------------------------------------------------------------------- macro catalogue

NAV_MACROS = frozenset({
    "toc", "toc-zone", "children", "pagetree", "pagetreesearch", "recently-updated",
    "contentbylabel", "content-report-table", "livesearch", "blog-posts", "page-index",
    "space-details", "attachments", "tasks-report", "popular-labels", "listlabels",
    "detailssummary", "recently-updated-dashboard", "related-labels", "search",
})
CODE_MACROS = {
    "code": None, "noformat": None, "html": "html", "latex": "latex", "mathblock": "latex",
    "plantuml": "plantuml", "mermaid": "mermaid", "mermaid-cloud": "mermaid",
    "mermaid-macro": "mermaid", "sequence": "sequence", "sequence-diagram": "sequence",
    "sequencediagram": "sequence",
}
PANEL_MACROS = {
    "info": "Info", "note": "Note", "warning": "Warning", "tip": "Tip", "panel": "Panel",
    "expand": "Expand", "ui-expand": "Expand", "localtab": "Tab", "ui-tab": "Tab",
    "aura-tab": "Tab", "horizontal-tab": "Tab", "tab": "Tab", "deck-card": "Tab", "card": "Tab",
}
TRANSPARENT_MACROS = frozenset({
    "section", "column", "ui-tabs", "localtabgroup", "aura-tab-collection", "horizontal-tabs",
    "deck", "table-filter", "table-chart", "table-excerpt", "table-transformer", "pivot-table",
    "div", "span", "center", "align", "layout", "multiexcerpt", "auitabs",
})
DIAGRAM_MACROS = frozenset({"drawio", "drawio-sketch", "inc-drawio", "gliffy"})
FILE_MACROS = frozenset({
    "view-file", "viewpdf", "viewdoc", "viewppt", "viewxls", "multimedia", "view-file-macro",
})
INLINE_MACROS = frozenset({"status", "jira", "anchor", "mathinline"}) | DIAGRAM_MACROS | FILE_MACROS
REPORT_MACROS = frozenset({"jira", "jirachart", "jira-chart", "chart"})
SKIPPED_SOURCE_MACROS = NAV_MACROS | {"anchor", "include", "excerpt-include"}

EMOTICONS = {
    "smile": "🙂", "sad": "🙁", "cheeky": "😛", "laugh": "😀", "wink": "😉",
    "thumbs-up": "👍", "thumbs-down": "👎", "information": "ℹ️", "tick": "✅", "cross": "❌",
    "warning": "⚠️", "plus": "➕", "minus": "➖", "question": "❓", "light-on": "💡",
    "light-off": "💡", "yellow-star": "⭐", "red-star": "⭐", "green-star": "⭐",
    "blue-star": "⭐", "heart": "❤️", "broken-heart": "💔",
}

BLOCK_TAGS = frozenset({
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table", "pre", "blockquote", "hr",
    "div", "section", "article", "header", "footer", "nav", "main", "aside", "dl", "dt", "dd",
    "ac:layout", "ac:layout-section", "ac:layout-cell", "ac:task-list", "ac:adf-extension",
    "ac:adf-node", "ac:adf-content", "ac:rich-text-body",
})
TRANSPARENT_BLOCK_TAGS = frozenset({
    "div", "section", "article", "header", "footer", "nav", "main", "aside", "dl", "dd",
    "ac:layout", "ac:layout-section", "ac:layout-cell", "ac:rich-text-body", "ac:adf-content",
})
AUDIT_SEPARATOR_TAGS = BLOCK_TAGS | {
    "li", "tr", "td", "th", "thead", "tbody", "tfoot", "caption", "br", "ac:task",
    "ac:task-body", "ac:image", "ac:caption", "ac:plain-text-body", "ac:structured-macro",
    "ac:macro", "time", "ac:emoticon",
}
AUDIT_SKIP_TAGS = frozenset({
    "ac:placeholder", "ac:parameter", "ac:adf-fallback", "ac:adf-attribute", "ac:task-id",
    "ac:task-uuid", "ac:task-status", "ac:default-parameter",
})


def is_block(el: Element) -> bool:
    name = qname(el)
    if is_macro(el):
        return macro_name(el) not in INLINE_MACROS
    return name in BLOCK_TAGS


# --------------------------------------------------------------------------- rendered lines

GENERIC_LEVEL = 20


@dataclass(frozen=True)
class Line:
    """One rendered line (with markers). Split metadata describes a cut *before* this line."""

    text: str
    level: int | None = None
    point_path: tuple[str, ...] = ()
    prefix: str = ""
    suffix: str = ""
    row: int | None = None
    splittable: bool = True


def _indent_plain(s: str, pad: str) -> str:
    if not s:
        return s
    return "\n".join(pad + ln if ln else ln for ln in s.split("\n"))


def indent_lines(
    lines: list[Line],
    pad: str,
    add_level: int = 0,
    default_level: int | None = None,
    point_path: tuple[str, ...] | None = None,
) -> list[Line]:
    out = []
    for ln in lines:
        level = ln.level + add_level if ln.level is not None else default_level
        out.append(
            replace(
                ln,
                text=(h(pad) + ln.text) if ln.text else "",
                level=level,
                point_path=ln.point_path or (point_path or ()),
                prefix=_indent_plain(ln.prefix, pad),
                suffix=_indent_plain(ln.suffix, pad),
            )
        )
    return out


def code_lines(code: str, language: str | None) -> list[Line]:
    """Exact code text inside a fence. Cuts are allowed only between whole lines."""
    fence = "```"
    while fence in code:
        fence += "`"
    opening = fence + (language or "")
    out = [Line(hs(opening), splittable=False)]
    prev: str | None = None
    for i, raw in enumerate(code.split("\n")):
        good = prev is not None and (
            prev.strip() == "" or prev.strip() in {"}", "},", "]", "],", ")", ");", "};", "end"}
        )
        out.append(
            Line(raw, level=0 if good else 1, prefix=opening + "\n", suffix=fence, splittable=i > 0)
        )
        prev = raw
    out.append(Line(hs(fence), splittable=False))
    return out


def list_marker(n: int, depth: int, ordered: bool) -> str:
    if not ordered:
        return "-"
    style = depth % 3
    if style == 0:
        return f"{n}."
    if style == 1:
        return f"{_alpha(n)}."
    return f"{_roman(n)}."


def _alpha(n: int) -> str:
    out = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        out = chr(97 + r) + out
    return out or "a"


def _roman(n: int) -> str:
    vals = [(1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
            (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")]
    out = ""
    for v, s in vals:
        while n >= v:
            out += s
            n -= v
    return out or "i"
