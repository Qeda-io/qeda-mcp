"""Step 2: create_project, deploy_from_git, redeploy, cancel_deployment, and tool annotations."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_tools import call, make_server

DEPLOYMENTS = [
    {"id": 9, "project_id": 42, "status": "running", "branch": "main", "commit_sha": "bbbbbbb9"},
    {"id": 8, "project_id": 42, "status": "failed", "branch": "main", "commit_sha": "aaaaaaa8"},
]


def api(request: httpx.Request) -> httpx.Response:
    path, method = request.url.path, request.method
    if method == "POST" and path == "/projects":
        body = json.loads(request.content)
        return httpx.Response(201, json={"id": 77, "name": body["name"], "description": body.get("description")})
    if method == "POST" and path == "/projects/42/deploy/git":
        return httpx.Response(200, json={"id": 10, "project_id": 42, "status": "pending"})
    if method == "GET" and path == "/projects/42/deployments":
        return httpx.Response(200, json=DEPLOYMENTS)
    if method == "GET" and path == "/projects/42/deployments/12":
        return httpx.Response(200, json={"id": 12, "project_id": 42, "status": "building", "branch": "main"})
    if method == "GET" and path == "/projects/42/deployments/9":
        return httpx.Response(200, json=DEPLOYMENTS[0])
    if method == "POST" and path.endswith("/redeploy"):
        return httpx.Response(200, json={"id": 11, "project_id": 42, "status": "pending"})
    if method == "POST" and path == "/projects/42/deployments/12/cancel":
        return httpx.Response(200, json={"id": 12, "project_id": 42, "status": "cancelled"})
    return httpx.Response(404, json={"detail": "Not found"})


@pytest.fixture
def anyio_backend():
    return "asyncio"


def posts(calls):
    return [c for c in calls if c.method == "POST"]


@pytest.mark.anyio
async def test_create_project_posts_name_and_description():
    server, calls = make_server(api)
    text = await call(server, "create_project", name=" demo ", description="for the agent")
    assert json.loads(posts(calls)[0].content) == {"name": "demo", "description": "for the agent"}
    assert "id 77" in text and "deploy_from_git(project_id=77" in text


@pytest.mark.anyio
async def test_deploy_from_git_sends_only_the_overrides_given():
    server, calls = make_server(api)
    text = await call(server, "deploy_from_git", project_id=42, repo_full_name="Qeda-io/qeda-pay", port=4040)
    body = json.loads(posts(calls)[0].content)
    assert body == {"repo_full_name": "Qeda-io/qeda-pay", "branch": "main", "provider": "github", "port": 4040}
    assert "Deployment 10 started" in text and "get_build_logs(project_id=42, deployment_id=10)" in text


@pytest.mark.anyio
async def test_deploy_rejects_a_bad_repo_name_without_calling_the_api():
    server, calls = make_server(api)
    text = await call(server, "deploy_from_git", project_id=42, repo_full_name="not a repo")
    assert text.startswith("Error:") and calls == []


@pytest.mark.anyio
async def test_an_empty_wallet_tells_the_agent_to_ask_for_a_top_up():
    server, _ = make_server(lambda r: httpx.Response(402, json={"detail": "Your wallet balance is empty."}))
    text = await call(server, "deploy_from_git", project_id=42, repo_full_name="Qeda-io/qeda-pay")
    assert "wallet balance is empty" in text and "top up" in text


@pytest.mark.anyio
async def test_a_read_only_token_is_explained():
    server, _ = make_server(lambda r: httpx.Response(403, json={"detail": "This API token is read-only."}))
    assert await call(server, "create_project", name="x") == "Error: This API token is read-only."


@pytest.mark.anyio
async def test_redeploy_without_confirm_is_only_a_preview():
    server, calls = make_server(api)
    text = await call(server, "redeploy", project_id=42)
    assert text.startswith("Preview:") and "latest commit of branch main" in text
    assert posts(calls) == []


@pytest.mark.anyio
async def test_redeploy_confirmed_rebuilds_from_the_branch():
    server, calls = make_server(api)
    text = await call(server, "redeploy", project_id=42, confirm=True)
    post = posts(calls)[0]
    assert post.url.path == "/projects/42/deployments/9/redeploy" and post.url.params["latest"] == "true"
    assert "deployment 11" in text


@pytest.mark.anyio
async def test_rollback_targets_the_chosen_deployment():
    server, calls = make_server(api)
    preview = await call(server, "redeploy", project_id=42, deployment_id=8, rebuild_from_branch=False)
    assert "roll project 42 back to deployment 8 (commit aaaaaaa)" in preview and posts(calls) == []
    await call(server, "redeploy", project_id=42, deployment_id=8, rebuild_from_branch=False, confirm=True)
    post = posts(calls)[0]
    assert post.url.path == "/projects/42/deployments/8/redeploy" and post.url.params["latest"] == "false"


@pytest.mark.anyio
async def test_cancel_preview_then_confirm():
    server, calls = make_server(api)
    preview = await call(server, "cancel_deployment", project_id=42, deployment_id=12)
    assert preview.startswith("Preview:") and posts(calls) == []
    text = await call(server, "cancel_deployment", project_id=42, deployment_id=12, confirm=True)
    assert posts(calls)[0].url.path == "/projects/42/deployments/12/cancel" and "cancelled" in text


@pytest.mark.anyio
async def test_cancel_a_finished_deployment_does_nothing():
    server, calls = make_server(api)
    text = await call(server, "cancel_deployment", project_id=42, deployment_id=9, confirm=True)
    assert "already finished" in text and posts(calls) == []


@pytest.mark.anyio
async def test_annotations_tell_clients_what_each_tool_does():
    server, _ = make_server(api)
    tools = {t.name: t.annotations for t in await server.list_tools()}
    for name in ("list_projects", "get_build_logs", "get_wallet", "detect_stack", "list_repos",
                 "get_deployment", "list_github_accounts"):
        assert tools[name].readOnlyHint is True, name
    for name in ("create_project", "deploy_from_git"):
        assert tools[name].readOnlyHint is False and tools[name].destructiveHint is False, name
    for name in ("redeploy", "cancel_deployment"):
        assert tools[name].destructiveHint is True, name
