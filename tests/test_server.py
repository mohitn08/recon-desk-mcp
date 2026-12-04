import json

import httpx
import pytest
from mcp import Client

from recon_mcp.backends import AtlassianCloudBackend, MockBackend, _adf, _adf_text
from recon_mcp.server import build_server


@pytest.fixture
def audit(tmp_path):
    return tmp_path / "audit.jsonl"


@pytest.fixture
def server(audit):
    return build_server(MockBackend(), audit)


async def call(client, name, args=None):
    r = await client.call_tool(name, args or {})
    return r.structured_content


# ---------------------------------------------------------------- reads


async def test_lists_tools_resource_prompt(server):
    async with Client(server) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert names == {"jira_search", "jira_get_issue", "confluence_search", "confluence_get_page",
                         "triage_summary", "jira_create_issue", "jira_add_comment"}
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert tools["jira_search"].annotations.read_only_hint is True
        assert tools["jira_add_comment"].annotations.read_only_hint is False
        cfg = await c.read_resource("recon://config")
        assert json.loads(cfg.contents[0].text)["mode"] == "mock"
        p = await c.get_prompt("triage_exceptions", {"project": "RECON"})
        assert "never confirm a write" in p.messages[0].content.text


async def test_jql_filters(server):
    async with Client(server) as c:
        r = await call(c, "jira_search", {"jql": "project = RECON AND status != Done AND priority in (High, Highest) ORDER BY created"})
        assert {i["key"] for i in r["issues"]} == {"RECON-101", "RECON-102", "RECON-104", "RECON-107", "RECON-108"}
        r = await call(c, "jira_search", {"jql": 'labels = duplicate AND text ~ "reversal"'})
        assert [i["key"] for i in r["issues"]] == ["RECON-108"]


async def test_bad_jql_is_a_clear_error(server):
    async with Client(server) as c:
        r = await call(c, "jira_search", {"jql": "project = RECON OR status = Done"})
        assert "Could not parse" in r["error"]


async def test_get_issue_and_not_found(server):
    async with Client(server) as c:
        r = await call(c, "jira_get_issue", {"key": "recon-102"})
        assert r["comments"][0]["author"] == "Priya S"
        r = await call(c, "jira_get_issue", {"key": "RECON-999"})
        assert "not found" in r["error"]


async def test_confluence(server):
    async with Client(server) as c:
        r = await call(c, "confluence_search", {"text": "duplicate payout"})
        assert r["pages"][0]["id"] == "9002"
        page = await call(c, "confluence_get_page", {"page_id": "9003"})
        assert "Highest" in page["body"]


async def test_search_results_steer_the_agent_to_open_pages(server):
    async with Client(server) as c:
        hit = await call(c, "confluence_search", {"text": "SLA"})
        assert hit["count"] >= 1 and "confluence_get_page" in hit["note"]
        miss = await call(c, "confluence_search", {"text": "FX rounding tolerance runbook policy"})
        assert miss["count"] == 0 and "one or two key words" in miss["note"]


async def test_issue_points_to_its_runbook_and_sla_page(server):
    async with Client(server) as c:
        linked = await call(c, "jira_get_issue", {"key": "RECON-108"})
        assert [p["id"] for p in linked["linked_pages"]] == ["9002"]
        assert linked["sla_policy_page"] == "9003" and "9002, 9003" in linked["next_step"]
        unlinked = await call(c, "jira_get_issue", {"key": "RECON-104"})  # chargeback: no runbook exists
        assert unlinked["linked_pages"] == [] and "No runbook is linked" in unlinked["next_step"]


async def test_live_issue_reads_confluence_remote_links():
    def handler(req: httpx.Request):
        if req.url.path.endswith("/remotelink"):
            return httpx.Response(200, json=[
                {"object": {"title": "Runbook: payouts", "url": "https://example.atlassian.net/wiki/spaces/R/pages/123456/Runbook"}},
                {"object": {"title": "Legacy", "url": "https://example.atlassian.net/wiki/pages/viewpage.action?pageId=777"}},
                {"object": {"title": "Not Confluence", "url": "https://status.example.com"}},
            ])
        return httpx.Response(200, json={"key": "RECON-1", "fields": {"summary": "s", "comment": {"comments": []}}})

    issue = await live_backend(handler).get_issue("RECON-1")
    assert issue["linked_pages"] == [{"id": "123456", "title": "Runbook: payouts"}, {"id": "777", "title": "Legacy"}]


async def test_triage_summary(server):
    async with Client(server) as c:
        r = await call(c, "triage_summary")
        assert r["open"] == 7
        assert r["urgent"][0]["priority"] == "Highest"
        assert "RECON-105" not in r["unassigned"]  # Done items excluded


# ---------------------------------------------------------------- two-phase writes


async def test_write_requires_preview_then_token(server, audit):
    args = {"key": "RECON-101", "body": "Grouped by reference pattern; raising with acquirer."}
    async with Client(server) as c:
        preview = await call(c, "jira_add_comment", args)
        assert preview["status"] == "preview" and not audit.exists()
        done = await call(c, "jira_add_comment", {**args, "confirm_token": preview["confirm_token"]})
        assert done["status"] == "commented"
        issue = await call(c, "jira_get_issue", {"key": "RECON-101"})
        assert issue["comments"][-1]["body"] == args["body"]
        log = [json.loads(line) for line in audit.read_text().splitlines()]
        assert log[0]["action"] == "jira_add_comment" and log[0]["args"] == args


async def test_token_is_single_use(server):
    args = {"key": "RECON-101", "body": "x"}
    async with Client(server) as c:
        tok = (await call(c, "jira_add_comment", args))["confirm_token"]
        assert (await call(c, "jira_add_comment", {**args, "confirm_token": tok}))["status"] == "commented"
        again = await call(c, "jira_add_comment", {**args, "confirm_token": tok})
        assert again["status"] == "rejected" and "already used" in again["reason"]


async def test_arguments_cannot_change_after_preview(server, audit):
    async with Client(server) as c:
        tok = (await call(c, "jira_add_comment", {"key": "RECON-101", "body": "benign"}))["confirm_token"]
        r = await call(c, "jira_add_comment", {"key": "RECON-101", "body": "something else", "confirm_token": tok})
        assert r["status"] == "rejected" and not audit.exists()


async def test_forged_and_expired_tokens(server, monkeypatch):
    args = {"key": "RECON-101", "body": "x"}
    async with Client(server) as c:
        assert (await call(c, "jira_add_comment", {**args, "confirm_token": "nonsense"}))["status"] == "rejected"
        tok = (await call(c, "jira_add_comment", args))["confirm_token"]
        import recon_mcp.server as srv
        monkeypatch.setattr(srv.time, "time", lambda: int(tok.split(".")[0]) + srv.TOKEN_TTL_SECONDS + 1)
        r = await call(c, "jira_add_comment", {**args, "confirm_token": tok})
        assert "expired" in r["reason"]


async def test_create_issue_flow(server):
    args = {"project": "RECON", "summary": "Rate table not loaded", "description": "Line 1\nLine 2",
            "issue_type": "Exception", "labels": ["fees"], "priority": "Medium"}
    async with Client(server) as c:
        tok = (await call(c, "jira_create_issue", args))["confirm_token"]
        r = await call(c, "jira_create_issue", {**args, "confirm_token": tok})
        assert r["issue"]["key"] == "RECON-109"


# ---------------------------------------------------------------- live backend request shapes (no network)


def live_backend(handler):
    be = AtlassianCloudBackend("example", "me@example.com", "test-token")
    be.http = httpx.AsyncClient(base_url="https://example.atlassian.net", transport=httpx.MockTransport(handler))
    return be


async def test_live_search_uses_new_jql_endpoint():
    seen = {}

    def handler(req: httpx.Request):
        seen["path"], seen["body"] = req.url.path, json.loads(req.content)
        return httpx.Response(200, json={"issues": [{"key": "A-1", "fields": {"summary": "s", "status": {"name": "To Do"}}}]})

    out = await live_backend(handler).search_issues("project = A", 5)
    assert seen["path"] == "/rest/api/3/search/jql" and seen["body"]["maxResults"] == 5
    assert out[0] == {"key": "A-1", "summary": "s", "status": "To Do", "priority": None, "issuetype": None,
                      "labels": [], "assignee": None, "created": ""}


async def test_live_comment_sends_adf_and_maps_auth_errors():
    def handler(req: httpx.Request):
        if req.url.path.endswith("/comment"):
            body = json.loads(req.content)["body"]
            assert body["type"] == "doc" and _adf_text(body).strip() == "hello"
            return httpx.Response(201, json={"id": "10", "created": "2026-11-28T10:00:00.000+0000"})
        return httpx.Response(401, json={})

    be = live_backend(handler)
    assert (await be.add_comment("A-1", "hello"))["comment"]["id"] == "10"
    from recon_mcp.backends import BackendError
    with pytest.raises(BackendError, match="API token"):
        await be.get_issue("A-1")


def test_adf_roundtrip():
    assert _adf_text(_adf("a\n\nb")) == "a\n\nb\n"
