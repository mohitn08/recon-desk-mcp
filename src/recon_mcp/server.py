"""recon-desk MCP server: Jira + Confluence tools for a reconciliation-exceptions workflow.

Design choices worth talking about:
- Reads are free; writes are two-phase. A write tool called without a confirmation token returns a
  preview plus a short-lived, single-use token (HMAC over the exact arguments). Only a second call
  carrying that token executes. The model cannot skip the preview or change arguments after it.
- Every executed write is appended to an audit log (JSON Lines).
- Works offline against a mock RECON project; switches to Atlassian Cloud when credentials are set.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .backends import Backend, BackendError, backend_from_env, days_since

INSTRUCTIONS = (
    "Tools for a payments reconciliation exceptions queue in Jira, with runbooks in Confluence. "
    "Grounding rules: confluence_search returns only short, truncated excerpts, so never cite an excerpt. "
    "Before stating any procedure, threshold, SLA or deadline, open the page with confluence_get_page and base "
    "the answer on its full text. When a question involves timing (SLA, deadline, 'by when'), also open the SLA "
    "and escalation page. If a search returns nothing, retry with one or two key words before concluding that no "
    "page exists; if none does, say so plainly and label any steps as your own suggestion. "
    "Write tools (jira_create_issue, jira_add_comment) are two-phase: call once without confirm_token to get "
    "a preview, show the preview to the user, and call again with the token only after the user approves."
)

TOKEN_TTL_SECONDS = 300
DEFAULT_AUDIT = Path(__file__).resolve().parents[2] / "audit.jsonl"

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)


class WriteGate:
    """Preview-then-confirm gate for side-effecting tools."""

    def __init__(self, audit_path: Path) -> None:
        self._secret = secrets.token_bytes(32)
        self._used: set[str] = set()
        self.audit_path = audit_path

    def _sign(self, action: str, args: dict[str, Any], issued: int) -> str:
        msg = json.dumps({"a": action, "args": args, "t": issued}, sort_keys=True).encode()
        return f"{issued}.{hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:24]}"

    def issue(self, action: str, args: dict[str, Any]) -> str:
        return self._sign(action, args, int(time.time()))

    def check(self, action: str, args: dict[str, Any], token: str) -> str | None:
        """Return None if the token is valid for exactly these arguments, else the reason it is not."""
        try:
            issued = int(token.split(".", 1)[0])
        except ValueError:
            return "Malformed confirmation token."
        if time.time() - issued > TOKEN_TTL_SECONDS:
            return "Confirmation token expired. Request a fresh preview."
        if token in self._used:
            return "Confirmation token already used."
        if not hmac.compare_digest(token, self._sign(action, args, issued)):
            return "Token does not match these arguments. Request a fresh preview; arguments cannot change after preview."
        self._used.add(token)
        return None

    def audit(self, action: str, args: dict[str, Any], result: dict[str, Any], mode: str) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "mode": mode, "action": action,
                 "args": args, "result": result}
        with self.audit_path.open("a") as f:
            f.write(json.dumps(entry) + "\n")


def build_server(backend: Backend | None = None, audit_path: Path | None = None) -> MCPServer:
    be = backend or backend_from_env()
    gate = WriteGate(audit_path or Path(os.environ.get("RECON_MCP_AUDIT_LOG", DEFAULT_AUDIT)))

    mcp = MCPServer("recon-desk", instructions=INSTRUCTIONS)

    def _gated(action: str, args: dict[str, Any], confirm_token: str | None) -> dict[str, Any] | None:
        if not confirm_token:
            return {
                "status": "preview",
                "action": action,
                "would_send": args,
                "confirm_token": gate.issue(action, args),
                "next_step": "Show this preview to the user. If they approve, call the same tool with identical "
                "arguments plus confirm_token. Token is single-use and expires in 5 minutes.",
            }
        reason = gate.check(action, args, confirm_token)
        if reason:
            return {"status": "rejected", "reason": reason}
        return None

    # ------------------------------------------------------------------ reads

    @mcp.tool(annotations=READ)
    async def jira_search(jql: str, max_results: int = 20) -> dict[str, Any]:
        """Search Jira issues with JQL, e.g. 'project = RECON AND status != Done AND priority in (High, Highest)'."""
        try:
            issues = await be.search_issues(jql, max(1, min(max_results, 100)))
        except BackendError as e:
            return {"error": str(e)}
        return {"mode": be.mode, "count": len(issues), "issues": issues}

    @mcp.tool(annotations=READ)
    async def jira_get_issue(key: str) -> dict[str, Any]:
        """Get one Jira issue with its description, comments and linked Confluence pages, e.g. key='RECON-101'."""
        try:
            issue = await be.get_issue(key)
        except BackendError as e:
            return {"error": str(e)}
        to_open = [p["id"] for p in issue.get("linked_pages", [])]
        sla = getattr(be, "sla_page_id", None)
        if sla:
            issue["sla_policy_page"] = sla
            to_open.append(sla)
        if issue.get("linked_pages"):
            issue["next_step"] = ("Before advising, open these pages with confluence_get_page and base the answer on "
                                  f"their full text: {', '.join(dict.fromkeys(to_open))}.")
        else:
            issue["next_step"] = ("No runbook is linked to this issue. Search Confluence with one or two key words; if "
                                  "nothing fits, say so plainly and label any steps as your own suggestion."
                                  + (f" For deadlines, open the SLA policy page {sla}." if sla else ""))
        return issue

    @mcp.tool(annotations=READ)
    async def confluence_search(text: str, limit: int = 10) -> dict[str, Any]:
        """Full-text search of Confluence pages (runbooks, SLAs, known issues). Returns ids, titles and truncated
        excerpts only: open a page with confluence_get_page before citing it."""
        try:
            pages = await be.search_pages(text, max(1, min(limit, 50)))
        except BackendError as e:
            return {"error": str(e)}
        note = (
            "Excerpts are truncated. Open the relevant page with confluence_get_page before citing it."
            if pages else
            "No page matched every word. Retry with one or two key words (for example 'SLA', 'runbook', 'payout') "
            "before concluding that no page exists."
        )
        return {"mode": be.mode, "count": len(pages), "pages": pages, "note": note}

    @mcp.tool(annotations=READ)
    async def confluence_get_page(page_id: str) -> dict[str, Any]:
        """Get the full text of one Confluence page by id."""
        try:
            return await be.get_page(page_id)
        except BackendError as e:
            return {"error": str(e)}

    @mcp.tool(annotations=READ)
    async def triage_summary(project: str = "RECON") -> dict[str, Any]:
        """Summarize a project's open exceptions: counts by priority and status, unassigned items, and oldest items."""
        try:
            open_issues = await be.search_issues(f"project = {project} AND status != Done", 100)
        except BackendError as e:
            return {"error": str(e)}
        order = {"Highest": 0, "High": 1, "Medium": 2, "Low": 3, "Lowest": 4}
        for i in open_issues:
            i["age_days"] = days_since(i.get("created"))
        oldest = sorted(open_issues, key=lambda i: -(i["age_days"] or 0))[:3]
        urgent = sorted(
            [i for i in open_issues if i.get("priority") in ("Highest", "High")],
            key=lambda i: (order.get(i.get("priority"), 9), -(i["age_days"] or 0)),
        )
        return {
            "mode": be.mode,
            "project": project,
            "open": len(open_issues),
            "by_priority": dict(Counter(i.get("priority") for i in open_issues)),
            "by_status": dict(Counter(i.get("status") for i in open_issues)),
            "unassigned": [i["key"] for i in open_issues if not i.get("assignee")],
            "urgent": [{k: i[k] for k in ("key", "summary", "priority", "status", "age_days")} for i in urgent],
            "oldest": [{k: i[k] for k in ("key", "summary", "age_days")} for i in oldest],
        }

    # ------------------------------------------------------------------ writes (two-phase)

    @mcp.tool(annotations=WRITE)
    async def jira_create_issue(
        project: str,
        summary: str,
        description: str,
        issue_type: str = "Task",
        labels: list[str] | None = None,
        priority: str | None = None,
        confirm_token: str | None = None,
    ) -> dict[str, Any]:
        """Create a Jira issue. Two-phase: first call (no confirm_token) returns a preview and token; call again
        with identical arguments plus confirm_token, only after the user approves, to create it."""
        args = {"project": project, "summary": summary, "description": description, "issue_type": issue_type,
                "labels": labels or [], "priority": priority}
        gated = _gated("jira_create_issue", args, confirm_token)
        if gated:
            return gated
        try:
            created = await be.create_issue(project, summary, description, issue_type, labels or [], priority)
        except BackendError as e:
            return {"status": "failed", "error": str(e)}
        gate.audit("jira_create_issue", args, {"key": created.get("key")}, be.mode)
        return {"status": "created", "issue": created}

    @mcp.tool(annotations=WRITE)
    async def jira_add_comment(key: str, body: str, confirm_token: str | None = None) -> dict[str, Any]:
        """Add a comment to a Jira issue. Two-phase, like jira_create_issue."""
        args = {"key": key, "body": body}
        gated = _gated("jira_add_comment", args, confirm_token)
        if gated:
            return gated
        try:
            res = await be.add_comment(key, body)
        except BackendError as e:
            return {"status": "failed", "error": str(e)}
        gate.audit("jira_add_comment", args, {"key": key}, be.mode)
        return {"status": "commented", **res}

    # ------------------------------------------------------------------ resource + prompt

    @mcp.resource("recon://config", mime_type="application/json")
    def config() -> str:
        """Current mode (mock or live), write policy and audit log location."""
        return json.dumps({
            "mode": be.mode,
            "site": getattr(be, "site", None),
            "write_policy": "two-phase: preview -> user approval -> confirm_token (single-use, 5 min)",
            "audit_log": str(gate.audit_path),
        }, indent=2)

    @mcp.prompt()
    def triage_exceptions(project: str = "RECON") -> str:
        """Agentic triage workflow for the exceptions queue, with a human approving every write."""
        return (
            f"Triage the open reconciliation exceptions in Jira project {project}.\n"
            "1. Call triage_summary to see the queue.\n"
            "2. For each urgent item, call jira_get_issue, then find and read the matching runbook and the SLA page in Confluence.\n"
            "3. Produce a table: key, what happened, runbook step that applies, SLA status, recommended next action, confidence.\n"
            "4. Flag anything that looks like a known anomaly-model false positive.\n"
            "5. Propose (do not post) a comment for each item. Use jira_add_comment previews only for the ones I approve, "
            "and never confirm a write without my explicit yes."
        )

    return mcp


def main() -> None:
    build_server().run()  # stdio transport


if __name__ == "__main__":
    main()
