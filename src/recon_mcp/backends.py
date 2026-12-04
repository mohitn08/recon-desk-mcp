"""Data backends: an in-memory mock (works offline) and Atlassian Cloud (Jira + Confluence REST)."""

from __future__ import annotations

import copy
import os
import re
from datetime import date, datetime, timezone
from typing import Any, Protocol

import httpx

from .sample_data import SLA_PAGE_ID, SAMPLE_ISSUES, SAMPLE_PAGES


class Backend(Protocol):
    mode: str

    async def search_issues(self, jql: str, max_results: int) -> list[dict[str, Any]]: ...
    async def get_issue(self, key: str) -> dict[str, Any]: ...
    async def create_issue(
        self, project: str, summary: str, description: str, issue_type: str, labels: list[str], priority: str | None
    ) -> dict[str, Any]: ...
    async def add_comment(self, key: str, body: str) -> dict[str, Any]: ...
    async def search_pages(self, text: str, limit: int) -> list[dict[str, Any]]: ...
    async def get_page(self, page_id: str) -> dict[str, Any]: ...


class BackendError(Exception):
    """Raised for not-found or upstream errors; shown to the model as a tool error."""


# --------------------------------------------------------------------------- mock


_CLAUSE = re.compile(
    r"""^\s*(?P<field>project|status|priority|labels|assignee|issuetype|text|summary)\s*
        (?P<op>!=|=|~|\bnot\s+in\b|\bin\b)\s*
        (?P<value>\([^)]*\)|"[^"]*"|'[^']*'|\S+)\s*$""",
    re.IGNORECASE | re.VERBOSE,
)


def _unquote(v: str) -> str:
    v = v.strip()
    return v[1:-1] if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'" else v


def _matches(issue: dict[str, Any], clause: str) -> bool:
    m = _CLAUSE.match(clause)
    if not m:
        raise BackendError(
            f"Mock mode supports simple JQL only (field = / != / ~ / in value, joined by AND). Could not parse: {clause!r}"
        )
    field, op, raw = m["field"].lower(), re.sub(r"\s+", " ", m["op"].lower()), m["value"]
    if field == "text":
        field = "summary+description"
    values = (
        [_unquote(x).lower() for x in raw.strip("()").split(",")] if raw.startswith("(") else [_unquote(raw).lower()]
    )

    def field_values() -> list[str]:
        if field == "summary+description":
            return [(issue["summary"] + " " + issue["description"]).lower()]
        if field == "project":
            return [issue["key"].split("-")[0].lower()]
        if field == "labels":
            return [x.lower() for x in issue["labels"]]
        return [str(issue.get(field) or "").lower()]

    have = field_values()
    if op == "~":
        return any(all(word in h for word in values[0].split()) for h in have)
    hit = any(v in have for v in values)
    return not hit if op in ("!=", "not in") else hit


class MockBackend:
    """In-memory Jira/Confluence with a reconciliation-exceptions sample project (RECON)."""

    mode = "mock"
    sla_page_id: str | None = SLA_PAGE_ID

    def __init__(self) -> None:
        self.issues = copy.deepcopy(SAMPLE_ISSUES)
        self.pages = copy.deepcopy(SAMPLE_PAGES)

    async def search_issues(self, jql: str, max_results: int) -> list[dict[str, Any]]:
        where = re.split(r"\border\s+by\b", jql, flags=re.IGNORECASE)[0].strip()
        clauses = [c for c in re.split(r"\band\b", where, flags=re.IGNORECASE) if c.strip()]
        hits = [i for i in self.issues if all(_matches(i, c) for c in clauses)]
        return [_brief(i) for i in hits[:max_results]]

    async def get_issue(self, key: str) -> dict[str, Any]:
        for i in self.issues:
            if i["key"].lower() == key.lower():
                return copy.deepcopy(i)
        raise BackendError(f"Issue {key} not found")

    async def create_issue(self, project, summary, description, issue_type, labels, priority):
        nums = [int(i["key"].split("-")[1]) for i in self.issues if i["key"].startswith(project + "-")]
        issue = {
            "key": f"{project}-{max(nums, default=0) + 1}",
            "summary": summary,
            "description": description,
            "issuetype": issue_type,
            "status": "To Do",
            "priority": priority or "Medium",
            "labels": labels,
            "assignee": None,
            "created": date.today().isoformat(),
            "comments": [],
        }
        self.issues.append(issue)
        return _brief(issue)

    async def add_comment(self, key: str, body: str) -> dict[str, Any]:
        for i in self.issues:
            if i["key"].lower() == key.lower():
                c = {"author": "recon-desk-mcp", "created": date.today().isoformat(), "body": body}
                i["comments"].append(c)
                return {"key": i["key"], "comment": c}
        raise BackendError(f"Issue {key} not found")

    async def search_pages(self, text: str, limit: int) -> list[dict[str, Any]]:
        words = text.lower().split()
        hits = [p for p in self.pages if all(w in (p["title"] + " " + p["body"]).lower() for w in words)]
        return [{"id": p["id"], "title": p["title"], "space": p["space"], "excerpt": p["body"][:160]} for p in hits[:limit]]

    async def get_page(self, page_id: str) -> dict[str, Any]:
        for p in self.pages:
            if p["id"] == page_id:
                return copy.deepcopy(p)
        raise BackendError(f"Page {page_id} not found")


def _brief(i: dict[str, Any]) -> dict[str, Any]:
    keys = ("key", "summary", "status", "priority", "issuetype", "labels", "assignee", "created")
    return {k: i.get(k) for k in keys}


# --------------------------------------------------------------------------- Atlassian Cloud


def _adf(text: str) -> dict[str, Any]:
    """Plain text -> Atlassian Document Format (one paragraph per line)."""
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": line}]} if line else {"type": "paragraph"}
            for line in text.split("\n")
        ],
    }


def _adf_text(node: Any) -> str:
    """Atlassian Document Format -> plain text (good enough for an LLM to read)."""
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return node.get("text", "")
    inner = "".join(_adf_text(c) for c in node.get("content", []))
    return inner + ("\n" if node.get("type") in ("paragraph", "heading", "listItem") else "")


def _strip_html(s: str) -> str:
    s = re.sub(r"<(br|/p|/h\d|/li|/tr)[^>]*>", "\n", s)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"<[^>]+>", "", s)).strip()


class AtlassianCloudBackend:
    """Talks to https://<site>.atlassian.net with an email + API token (basic auth)."""

    sla_page_id: str | None = os.environ.get("RECON_SLA_PAGE_ID") or None

    mode = "live"

    def __init__(self, site: str, email: str, token: str, timeout: float = 20.0) -> None:
        site = site.removeprefix("https://").removeprefix("http://").rstrip("/")
        if not site.endswith(".atlassian.net"):
            site = f"{site}.atlassian.net"
        self.site = site
        self.http = httpx.AsyncClient(
            base_url=f"https://{site}", auth=(email, token), timeout=timeout, headers={"Accept": "application/json"}
        )

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        r = await self.http.request(method, path, **kw)
        if r.status_code == 404:
            raise BackendError(f"Not found: {path}")
        if r.status_code in (401, 403):
            raise BackendError(f"Atlassian refused the request ({r.status_code}). Check the email, API token and permissions.")
        if r.is_error:
            raise BackendError(f"Atlassian error {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else {}

    @staticmethod
    def _issue(raw: dict[str, Any], full: bool = False) -> dict[str, Any]:
        f = raw.get("fields", {})
        out = {
            "key": raw["key"],
            "summary": f.get("summary"),
            "status": (f.get("status") or {}).get("name"),
            "priority": (f.get("priority") or {}).get("name"),
            "issuetype": (f.get("issuetype") or {}).get("name"),
            "labels": f.get("labels", []),
            "assignee": (f.get("assignee") or {}).get("displayName"),
            "created": (f.get("created") or "")[:10],
        }
        if full:
            out["description"] = _adf_text(f.get("description")).strip()
            out["comments"] = [
                {
                    "author": (c.get("author") or {}).get("displayName"),
                    "created": (c.get("created") or "")[:10],
                    "body": _adf_text(c.get("body")).strip(),
                }
                for c in (f.get("comment") or {}).get("comments", [])
            ]
        return out

    async def search_issues(self, jql: str, max_results: int) -> list[dict[str, Any]]:
        fields = ["summary", "status", "priority", "issuetype", "labels", "assignee", "created"]
        data = await self._req("POST", "/rest/api/3/search/jql", json={"jql": jql, "maxResults": max_results, "fields": fields})
        return [self._issue(i) for i in data.get("issues", [])]

    async def get_issue(self, key: str) -> dict[str, Any]:
        issue = self._issue(await self._req("GET", f"/rest/api/3/issue/{key}"), full=True)
        issue["linked_pages"] = await self._linked_pages(key)
        return issue

    async def _linked_pages(self, key: str) -> list[dict[str, Any]]:
        """Confluence pages linked from the issue (Jira remote links). Best effort: links are context, not required."""
        try:
            links = await self._req("GET", f"/rest/api/3/issue/{key}/remotelink")
        except BackendError:
            return []
        pages = []
        for link in links if isinstance(links, list) else []:
            obj = link.get("object") or {}
            m = re.search(r"/pages/(\d+)|[?&]pageId=(\d+)", obj.get("url") or "")
            if m:
                pages.append({"id": m.group(1) or m.group(2), "title": obj.get("title")})
        return pages

    async def create_issue(self, project, summary, description, issue_type, labels, priority):
        fields: dict[str, Any] = {
            "project": {"key": project},
            "summary": summary,
            "description": _adf(description),
            "issuetype": {"name": issue_type},
            "labels": labels,
        }
        if priority:
            fields["priority"] = {"name": priority}
        created = await self._req("POST", "/rest/api/3/issue", json={"fields": fields})
        return await self.get_issue(created["key"])

    async def add_comment(self, key: str, body: str) -> dict[str, Any]:
        c = await self._req("POST", f"/rest/api/3/issue/{key}/comment", json={"body": _adf(body)})
        return {"key": key, "comment": {"id": c.get("id"), "created": (c.get("created") or "")[:10], "body": body}}

    async def search_pages(self, text: str, limit: int) -> list[dict[str, Any]]:
        safe = text.replace('"', '\\"')
        data = await self._req(
            "GET", "/wiki/rest/api/search", params={"cql": f'type=page AND text ~ "{safe}"', "limit": limit}
        )
        out = []
        for r in data.get("results", []):
            content = r.get("content", {})
            out.append(
                {
                    "id": content.get("id"),
                    "title": content.get("title") or r.get("title"),
                    "space": (r.get("resultGlobalContainer") or {}).get("title"),
                    "excerpt": _strip_html(r.get("excerpt", ""))[:160],
                }
            )
        return out

    async def get_page(self, page_id: str) -> dict[str, Any]:
        p = await self._req("GET", f"/wiki/api/v2/pages/{page_id}", params={"body-format": "storage"})
        return {
            "id": p.get("id"),
            "title": p.get("title"),
            "space": p.get("spaceId"),
            "body": _strip_html(((p.get("body") or {}).get("storage") or {}).get("value", "")),
        }


def backend_from_env() -> Backend:
    """Live mode when all three ATLASSIAN_* variables are set; otherwise the offline mock."""
    site, email, token = (os.environ.get(k, "").strip() for k in ("ATLASSIAN_SITE", "ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN"))
    if site and email and token and os.environ.get("RECON_MCP_MODE", "").lower() != "mock":
        return AtlassianCloudBackend(site, email, token)
    return MockBackend()


def days_since(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso[:10]).date()
    except ValueError:
        return None
    return (datetime.now(timezone.utc).date() - d).days
