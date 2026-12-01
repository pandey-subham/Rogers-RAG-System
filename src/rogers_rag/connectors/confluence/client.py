"""Confluence Data Center / Server REST client (design doc 4.2).

* PAT auth (``Authorization: Bearer <PAT>``) – or basic auth (e-mail + API token) as a fallback.
* Timeouts, retry with exponential backoff on 429/5xx/network errors (honours ``Retry-After``).
* Transparent pagination (``start``/``limit`` until no ``_links.next``).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any, Self

import httpx

from rogers_rag.core.config import ConfluenceSettings
from rogers_rag.core.exceptions import ConnectorError, NotFoundError
from rogers_rag.core.logging import get_logger

log = get_logger(__name__)

RESTRICTIONS_EXPAND = "restrictions.read.restrictions.user,restrictions.read.restrictions.group"
PAGE_EXPAND = (
    "body.storage,version,ancestors,space,history,metadata.labels," + RESTRICTIONS_EXPAND
)
LISTING_EXPAND = "version," + RESTRICTIONS_EXPAND
COMMENT_EXPAND = (
    "body.storage,version,history,ancestors,extensions.location,"
    "extensions.inlineProperties,extensions.resolution"
)
_RETRY_STATUS = {429, 500, 502, 503, 504}


class ConfluenceClient:
    def __init__(self, settings: ConfluenceSettings, transport: httpx.BaseTransport | None = None):
        settings.require_connection()
        self.settings = settings
        headers = {"Accept": "application/json"}
        auth = None
        if settings.pat:
            headers["Authorization"] = f"Bearer {settings.pat}"
        else:
            auth = (settings.user_email, settings.api_token)
        self._http = httpx.Client(
            base_url=settings.base_url,
            headers=headers,
            auth=auth,
            timeout=settings.http.timeout_seconds,
            transport=transport,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ transport

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        http = self.settings.http
        delay = http.backoff_seconds
        for attempt in range(http.max_retries + 1):
            try:
                resp = self._http.get(path, params=params)
            except httpx.TransportError as exc:
                if attempt >= http.max_retries:
                    raise ConnectorError(f"GET {path} failed: {exc}") from exc
                log.warning("Network error on GET %s (attempt %d): %s", path, attempt + 1, exc)
                time.sleep(delay)
                delay *= 2
                continue
            if resp.status_code == 404:
                raise NotFoundError(f"GET {path} returned 404")
            if resp.status_code in _RETRY_STATUS and attempt < http.max_retries:
                wait = _retry_after(resp) or delay
                log.warning("GET %s returned %d; retrying in %.1fs", path, resp.status_code, wait)
                time.sleep(wait)
                delay *= 2
                continue
            if resp.status_code >= 400:
                raise ConnectorError(f"GET {path} returned {resp.status_code}")
            return resp.json()
        raise ConnectorError(f"GET {path} failed after retries")

    def _paginate(self, path: str, params: dict[str, Any] | None = None,
                  container: str | None = None) -> Iterator[dict[str, Any]]:
        limit = self.settings.http.page_limit
        start = 0
        while True:
            data = self._get(path, {**(params or {}), "start": start, "limit": limit})
            if container and container in data and isinstance(data[container], dict):
                data = data[container]
            results = data.get("results", [])
            yield from results
            if not data.get("_links", {}).get("next") or not results:
                return
            start += len(results)

    # ------------------------------------------------------------------ API

    def iter_space_root_pages(self, space_key: str, content_type: str = "page") -> Iterator[dict[str, Any]]:
        yield from self._paginate(
            f"/rest/api/space/{space_key}/content/{content_type}",
            {"depth": "root", "expand": LISTING_EXPAND},
            container=content_type,
        )

    def iter_child_pages(self, page_id: str) -> Iterator[dict[str, Any]]:
        yield from self._paginate(
            f"/rest/api/content/{page_id}/child/page", {"expand": LISTING_EXPAND}
        )

    def get_page(self, page_id: str, expand: str = PAGE_EXPAND) -> dict[str, Any]:
        return self._get(f"/rest/api/content/{page_id}", {"expand": expand, "status": "any"})

    def get_restrictions(self, page_id: str) -> dict[str, Any]:
        return self.get_page(page_id, expand=RESTRICTIONS_EXPAND + ",ancestors")

    def iter_spaces(self) -> Iterator[dict[str, Any]]:
        """All current global spaces visible to the service account."""
        yield from self._paginate("/rest/api/space", {"type": "global", "status": "current"})

    def search_changed(self, space_key: str, since: str, include_blogposts: bool = False) -> Iterator[dict[str, Any]]:
        """``since`` is a CQL date, e.g. ``2026/11/29 10:00``."""
        types = "page,blogpost" if include_blogposts else "page"
        cql = f'space="{space_key}" and type in ({types}) and lastmodified > "{since}" order by lastmodified'
        yield from self._paginate("/rest/api/content/search", {"cql": cql, "expand": "version,ancestors"})

    def iter_blogposts(self, space_key: str) -> Iterator[dict[str, Any]]:
        yield from self._paginate(
            "/rest/api/content", {"spaceKey": space_key, "type": "blogpost", "expand": LISTING_EXPAND}
        )

    def iter_comments(self, page_id: str) -> Iterator[dict[str, Any]]:
        yield from self._paginate(
            f"/rest/api/content/{page_id}/child/comment",
            {"depth": "all", "expand": COMMENT_EXPAND, "location": ["footer", "inline", "resolved"]},
        )

    def iter_attachments(self, page_id: str) -> Iterator[dict[str, Any]]:
        yield from self._paginate(
            f"/rest/api/content/{page_id}/child/attachment", {"expand": "version,metadata"}
        )

    def get_user(self, user_key: str) -> dict[str, Any]:
        return self._get("/rest/api/user", {"key": user_key})

    def find_page(self, space_key: str, title: str, expand: str = PAGE_EXPAND) -> dict[str, Any] | None:
        data = self._get("/rest/api/content", {"spaceKey": space_key, "title": title, "expand": expand})
        results = data.get("results", [])
        return results[0] if results else None


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return min(float(value), 120.0)
    except ValueError:
        return None
