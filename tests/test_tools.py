"""The tools against a mocked Qeda API: no network, no real token."""
from __future__ import annotations

import json

import httpx
import pytest

from qeda_mcp.api import QedaClient
from qeda_mcp.server import create_server

TOKEN = "qeda_testtoken000000000000000000000000000000"

PROJECTS = [
    {"id": 42, "name": "qeda-pay", "role": "owner", "running_services_count": 0, "stopped_services_count": 1, "deployments_count": 3},
]
DEPLOYMENT = {
    "id": 7, "project_id": 42, "status": "failed", "branch": "main", "commit_sha": "42fe960a1b2c",
    "error_message": "A build step failed (exit 1): `pnpm install --frozen-lockfile`.",
}
LOG_LINES = [
    {"id": i + 1, "source": "build", "message": m, "created_at": "2026-11-26T10:00:00Z"}
    for i, m in enumerate([
        "#7 [install 1/1] RUN pnpm install --frozen-lockfile",
        "#7 6.402 ERR_PNPM_OUTDATED_LOCKFILE  Cannot install with frozen-lockfile",
        "✗ A build step failed (exit 1)",
    ])
]


def make_server(handler):
    calls: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    transport = httpx.MockTransport(record)
    server = create_server(lambda: QedaClient(TOKEN, "https://api.test", transport=transport))
    return server, calls


async def call(server, tool_name: str, /, **arguments) -> str:
    result = await server.call_tool(tool_name, arguments)
    # FastMCP returns (content, structured) in recent versions, a content list in older ones.
    content = result[0] if isinstance(result, tuple) else result
    return "".join(getattr(block, "text", "") for block in content)


def api(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/projects":
        return httpx.Response(200, json=PROJECTS)
    if path == "/projects/42/deployments":
        return httpx.Response(200, json=[DEPLOYMENT])
    if path == "/projects/42/deployments/7":
        return httpx.Response(200, json=DEPLOYMENT)
    if path == "/projects/42/deployments/7/deploy-logs":
        after = int(request.url.params.get("after_id", 0))
        lines = [line for line in LOG_LINES if line["id"] > after]
        return httpx.Response(200, json={"deployment_id": 7, "status": "failed", "lines": lines, "cursor": lines[-1]["id"] if lines else after})
    return httpx.Response(404, json={"detail": "Not found"})


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_list_projects_sends_the_token_and_lists_ids():
    server, calls = make_server(api)
    text = await call(server, "list_projects")
    assert "id 42 · qeda-pay · role owner" in text
    assert calls[0].headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.anyio
async def test_build_logs_default_to_latest_deployment_and_show_the_cause():
    server, calls = make_server(api)
    text = await call(server, "get_build_logs", project_id=42)
    assert [c.url.path for c in calls] == [
        "/projects/42/deployments",
        "/projects/42/deployments/7",
        "/projects/42/deployments/7/deploy-logs",
    ]
    assert "Deployment 7 of project 42: failed" in text
    assert "ERR_PNPM_OUTDATED_LOCKFILE" in text
    assert "Error: A build step failed" in text
    assert "finished (failed). Cursor: 3." in text


@pytest.mark.anyio
async def test_build_logs_keep_only_the_last_lines():
    server, _ = make_server(api)
    text = await call(server, "get_build_logs", project_id=42, deployment_id=7, max_lines=1)
    assert "first 2 omitted" in text
    assert "ERR_PNPM" not in text
    assert "✗ A build step failed" in text


@pytest.mark.anyio
async def test_build_logs_resume_from_cursor():
    server, calls = make_server(api)
    text = await call(server, "get_build_logs", project_id=42, deployment_id=7, after_id=3)
    assert calls[-1].url.params["after_id"] == "3"
    assert "(no new lines)" in text


@pytest.mark.anyio
async def test_a_bad_token_gives_a_clear_message_without_leaking_it():
    server, _ = make_server(lambda r: httpx.Response(401, json={"detail": "Invalid token"}))
    text = await call(server, "list_projects")
    assert "token is invalid, expired or revoked" in text
    assert TOKEN not in text


@pytest.mark.anyio
async def test_unknown_project_is_reported():
    server, _ = make_server(api)
    text = await call(server, "get_build_logs", project_id=999)
    assert text.startswith("Error: Not found")


@pytest.mark.anyio
async def test_tools_are_listed_with_their_parameters():
    server, _ = make_server(api)
    tools = {t.name: t for t in await server.list_tools()}
    assert {"list_projects", "get_build_logs"} <= set(tools)
    schema = json.dumps(tools["get_build_logs"].inputSchema)
    assert "project_id" in schema and "after_id" in schema
