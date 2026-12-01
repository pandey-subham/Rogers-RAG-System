from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from rogers_rag.core.config import (
    ChunkingSettings,
    ConfluenceSettings,
    PageRules,
    Settings,
    SpaceSettings,
    StorageSettings,
)
from rogers_rag.core.exceptions import NotFoundError

FIXTURES = Path(__file__).parent / "fixtures" / "confluence"


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeConfluenceClient:
    """In-memory stand-in for :class:`ConfluenceClient`, shaped like the POM sidebar."""

    def __init__(self) -> None:
        self.pages: dict[str, dict[str, Any]] = {}
        self.children: dict[str | None, list[str]] = {}
        self.users = {"key-cheryl": "Cheryl Vardon"}
        self.attachments: dict[str, list[dict[str, Any]]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.restrictions: dict[str, dict[str, list[str]]] = {}
        self.space_keys = ["POM"]
        self.calls: list[str] = []

    # -- tree building helpers
    def add(self, page_id: str, title: str, parent: str | None, body: str = "", version: int = 1) -> None:
        self.pages[page_id] = {"id": page_id, "title": title, "body": body, "version": version,
                               "status": "current", "labels": []}
        self.children.setdefault(parent, []).append(page_id)

    def move(self, page_id: str, new_parent: str) -> None:
        for kids in self.children.values():
            if page_id in kids:
                kids.remove(page_id)
        self.children.setdefault(new_parent, []).append(page_id)
        self.pages[page_id]["version"] += 1

    def remove(self, page_id: str) -> None:
        for kids in self.children.values():
            if page_id in kids:
                kids.remove(page_id)
        self.pages.pop(page_id, None)

    def _parent(self, page_id: str) -> str | None:
        return next((p for p, kids in self.children.items() if page_id in kids), None)

    def _ancestors(self, page_id: str) -> list[str]:
        out, cur = [], self._parent(page_id)
        while cur is not None:
            out.insert(0, cur)
            cur = self._parent(cur)
        return out

    def _restrictions(self, page_id: str) -> dict[str, Any]:
        r = self.restrictions.get(page_id) or {}
        return {"read": {"restrictions": {
            "user": {"results": [{"userKey": u} for u in r.get("users", [])]},
            "group": {"results": [{"name": g} for g in r.get("groups", [])]},
        }}}

    def _listing(self, page_id: str) -> dict[str, Any]:
        p = self.pages[page_id]
        return {"id": page_id, "type": "page", "status": p["status"], "title": p["title"],
                "version": {"number": p["version"]}, "restrictions": self._restrictions(page_id),
                "_links": {"webui": f"/pages/viewpage.action?pageId={page_id}"}}

    # -- client API
    def iter_space_root_pages(self, space_key: str, content_type: str = "page"):
        self.calls.append("roots")
        return [self._listing(i) for i in self.children.get(None, [])]

    def iter_child_pages(self, page_id: str):
        return [self._listing(i) for i in self.children.get(page_id, [])]

    def get_page(self, page_id: str, expand: str = "") -> dict[str, Any]:
        self.calls.append(f"get_page:{page_id}")
        if page_id not in self.pages:
            raise NotFoundError(page_id)
        p = self.pages[page_id]
        return {
            **self._listing(page_id),
            "space": {"key": "POM"},
            "body": {"storage": {"value": p["body"]}},
            "ancestors": [{"id": a, "title": self.pages[a]["title"]} for a in self._ancestors(page_id)],
            "history": {"createdBy": {"userKey": "key-cheryl"}, "createdDate": "2026-08-12T10:21:00Z"},
            "version": {"number": p["version"], "when": "2026-08-12T10:21:00Z"},
            "metadata": {"labels": {"results": [{"name": n} for n in p["labels"]]}},
        }

    def get_restrictions(self, page_id: str) -> dict[str, Any]:
        return {"restrictions": self._restrictions(page_id)}

    def search_changed(self, space_key: str, since: str, include_blogposts: bool = False):
        return [{"id": i, "version": {"number": p["version"]},
                 "ancestors": [{"id": a} for a in self._ancestors(i)]} for i, p in self.pages.items()]

    def iter_blogposts(self, space_key: str):
        return []

    def iter_spaces(self):
        return [{"key": k} for k in self.space_keys]

    def iter_comments(self, page_id: str):
        return copy.deepcopy(self.comments.get(page_id, []))

    def iter_attachments(self, page_id: str):
        return copy.deepcopy(self.attachments.get(page_id, []))

    def get_user(self, user_key: str) -> dict[str, Any]:
        if user_key not in self.users:
            raise NotFoundError(user_key)
        return {"displayName": self.users[user_key]}

    def find_page(self, space_key: str, title: str, expand: str = ""):
        pid = next((i for i, p in self.pages.items() if p["title"] == title), None)
        return self.get_page(pid) if pid else None

    def close(self) -> None:
        pass


@pytest.fixture
def pom_tree() -> FakeConfluenceClient:
    """POM sidebar from design doc 5.1 (synthetic content)."""
    c = FakeConfluenceClient()
    c.add("1", "Release Train Dashboard", None,
          '<ac:structured-macro ac:name="jira"><ac:parameter ac:name="jqlQuery">project = POM</ac:parameter></ac:structured-macro>')
    c.add("2", "Promotion & Offer Manager (WLS)", None, '<ac:structured-macro ac:name="children" />')
    c.add("3", "Initiative 1: Epics", "2", '<ac:structured-macro ac:name="children" />')
    c.add("10", "POM-0 Sample Epic", "3", "<p>&lt;Describe the epic&gt;</p>")
    c.add("11", "POM-94 - Promotion Distribution - MVP", "3",
          '<ac:structured-macro ac:name="excerpt"><ac:rich-text-body><p>Distribute promotions to channels.</p></ac:rich-text-body></ac:structured-macro>')
    c.add("12", "POM-380 - POM Benefits - Hardware Financing", "3", "<p>Hardware financing benefits.</p>")
    c.add("13", "POM-999 - Confidential Epic", "3", "<p>Secret plans.</p>")
    c.restrictions["13"] = {"groups": ["exec-team"]}
    c.add("14", "POM-664 - Multiple Benefits Per Promotion", "3", "<p>Multiple benefits per promotion epic.</p>")
    c.add("20", "POM-664: Technical Requirements", "14", load_fixture("pom_technical_requirements.xml"))
    c.add("21", "Technical Requirements", "12", "<p>Max 2 HW benefits.</p>")
    c.add("22", "Confidential Details", "13", "<p>Very secret.</p>")
    c.add("4", "Initiative 2: Epics", "2", '<ac:structured-macro ac:name="children" />')
    c.attachments["20"] = [{"id": "att1", "title": "ssp-hardware-page.png",
                            "extensions": {"mediaType": "image/png", "fileSize": 1000},
                            "version": {"number": 1}, "_links": {"download": "/download/x.png"}}]
    c.comments["20"] = [
        {"id": "c1", "body": {"storage": {"value": "<p>Decision: keep max 2 HW benefits.</p>"}},
         "history": {"createdBy": {"displayName": "Cheryl Vardon", "userKey": "key-cheryl"},
                     "createdDate": "2026-08-12T10:21:00Z"},
         "extensions": {"location": "inline", "inlineProperties": {"originalSelection": "Max 2, if benefit is of type HW"},
                        "resolution": {"status": "open"}}, "ancestors": [], "version": {"number": 1}},
        {"id": "c2", "body": {"storage": {"value": "<p>Agreed.</p>"}},
         "history": {"createdBy": {"displayName": "Ryan", "userKey": "key-ryan"},
                     "createdDate": "2026-08-13T10:21:00Z"},
         "extensions": {"location": "inline", "resolution": {"status": "open"}},
         "ancestors": [{"id": "c1", "type": "comment"}], "version": {"number": 1}},
        {"id": "c3", "body": {"storage": {"value": "<p>Old resolved note.</p>"}},
         "history": {"createdBy": {"displayName": "Ryan"}, "createdDate": "2026-08-14T10:21:00Z"},
         "extensions": {"location": "footer", "resolution": {"status": "resolved"}},
         "ancestors": [], "version": {"number": 1}},
    ]
    return c


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    pom_rules = PageRules(template_titles=("POM-0 Sample Epic",),
                          dashboard_titles=("Release Train Dashboard",))
    return Settings(
        confluence=ConfluenceSettings(
            base_url="https://wiki.example.com",
            pat="test",
            spaces=(SpaceSettings(key="POM", rules=pom_rules),),
        ),
        chunking=ChunkingSettings(),
        storage=StorageSettings(database_path=str(tmp_path / "test.db")),
    )
