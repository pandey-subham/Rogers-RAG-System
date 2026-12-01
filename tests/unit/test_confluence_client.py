from __future__ import annotations

import httpx
import pytest

from rogers_rag.connectors.confluence import client as client_module
from rogers_rag.connectors.confluence.client import ConfluenceClient
from rogers_rag.core.config import ConfluenceSettings, HttpSettings
from rogers_rag.core.exceptions import ConnectorError, NotFoundError


def _client(handler) -> ConfluenceClient:
    settings = ConfluenceSettings(base_url="https://wiki.example.com", pat="secret-pat",
                                  http=HttpSettings(max_retries=2, backoff_seconds=0, page_limit=2))
    return ConfluenceClient(settings, transport=httpx.MockTransport(handler))


def test_pagination_auth_and_retry_after(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    seen: list[httpx.Request] = []
    throttled = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if not throttled["done"]:
            throttled["done"] = True
            return httpx.Response(429, headers={"Retry-After": "3"})
        start = int(request.url.params["start"])
        pages = [{"id": str(i), "title": f"P{i}"} for i in range(5)][start:start + 2]
        links = {"next": "/more"} if start + 2 < 5 else {}
        return httpx.Response(200, json={"results": pages, "_links": links})

    with _client(handler) as c:
        ids = [p["id"] for p in c.iter_child_pages("100")]
    assert ids == ["0", "1", "2", "3", "4"]
    assert sleeps == [3.0]
    assert all(r.headers["Authorization"] == "Bearer secret-pat" for r in seen)
    assert seen[-1].url.path == "/rest/api/content/100/child/page"


def test_404_and_persistent_errors(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    with _client(lambda r: httpx.Response(404)) as c, pytest.raises(NotFoundError):
        c.get_page("1")
    with _client(lambda r: httpx.Response(503)) as c, pytest.raises(ConnectorError):
        c.get_page("1")
