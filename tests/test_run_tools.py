"""Step 2b: runtime logs and errors, env vars (secrets write-only), databases."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_tools import call, make_server

LOGS = [
    {"id": 1, "source": "build", "message": "#7 RUN pnpm install", "created_at": "t1"},
    {"id": 2, "source": "system", "message": "✓ Image built & pushed", "created_at": "t2"},
    {"id": 3, "source": "app", "message": "Listening on 3000", "created_at": "t3"},
    {"id": 4, "source": "app", "message": "Error: connect ECONNREFUSED 10.0.0.5:5432", "created_at": "t4"},
    {"id": 5, "source": "app", "message": "GET /health 200 3ms", "created_at": "t5"},
    {"id": 6, "source": "app", "message": "Error: connect ECONNREFUSED 10.0.0.9:5432", "created_at": "t6"},
    {"id": 7, "source": "app", "message": "TypeError: cannot read properties of undefined", "created_at": "t7"},
]
ENV = [
    {"key": "NODE_ENV", "value": "production", "is_secret": False, "build_time": False, "has_value": True},
    {"key": "DATABASE_URL", "value": "", "is_secret": True, "build_time": False, "has_value": True},
]


def api(request: httpx.Request) -> httpx.Response:
    path, method = request.url.path, request.method
    if path == "/projects/42/deployments" and method == "GET":
        return httpx.Response(200, json=[{"id": 9, "project_id": 42, "status": "running"}])
    if path == "/projects/42/deployments/9/deploy-logs":
        after = int(request.url.params.get("after_id", 0))
        lines = [l for l in LOGS if l["id"] > after]
        return httpx.Response(200, json={"lines": lines, "cursor": lines[-1]["id"] if lines else after,
                                         "hint": None, "status": "running", "deployment_id": 9})
    if path == "/projects/42/env" and method == "GET":
        return httpx.Response(200, json=ENV)
    if path == "/projects/42/env" and method == "PUT":
        return httpx.Response(200, json=json.loads(request.content)["variables"])
    if path == "/projects/42/redeploy" and method == "POST":
        return httpx.Response(200, json={"id": 10, "status": "deploying"})
    if path == "/projects/42/companions" and method == "POST":
        return httpx.Response(200, json={"extra_companions": [json.loads(request.content)["kind"]]})
    return httpx.Response(404, json={"detail": "Not found"})


@pytest.fixture
def anyio_backend():
    return "asyncio"


def writes(calls):
    return [c for c in calls if c.method in ("POST", "PUT")]


@pytest.mark.anyio
async def test_runtime_logs_leave_the_build_out():
    server, _ = make_server(api)
    text = await call(server, "get_runtime_logs", project_id=42)
    assert "Listening on 3000" in text and "pnpm install" not in text and "Image built" not in text
    assert "Cursor: 7" in text


@pytest.mark.anyio
async def test_runtime_logs_search_and_errors_only():
    server, _ = make_server(api)
    text = await call(server, "get_runtime_logs", project_id=42, errors_only=True)
    assert "ECONNREFUSED" in text and "TypeError" in text and "GET /health" not in text and "Listening" not in text
    text = await call(server, "get_runtime_logs", project_id=42, search="health")
    assert "GET /health 200" in text and "Listening" not in text


@pytest.mark.anyio
async def test_runtime_errors_are_grouped_most_frequent_first():
    server, _ = make_server(api)
    text = await call(server, "get_runtime_errors", project_id=42)
    assert "2 distinct error(s)" in text
    lines = [l for l in text.splitlines() if l.startswith("- ")]
    assert lines[0].startswith("- 2× Error: connect ECONNREFUSED") and lines[1].startswith("- 1× TypeError")


@pytest.mark.anyio
async def test_list_env_never_shows_secret_values():
    server, _ = make_server(api)
    text = await call(server, "list_env", project_id=42)
    assert "NODE_ENV = production" in text and "DATABASE_URL = secret, set" in text


@pytest.mark.anyio
async def test_set_env_merges_and_keeps_secrets():
    server, calls = make_server(api)
    text = await call(server, "set_env", project_id=42, variables={"API_KEY": "s3cr3t", "NODE_ENV": "staging"}, secret=True)
    sent = json.loads(writes(calls)[0].content)["variables"]
    by_key = {v["key"]: v for v in sent}
    assert by_key["DATABASE_URL"] == {"key": "DATABASE_URL", "value": "", "is_secret": True, "build_time": False}
    assert by_key["API_KEY"]["is_secret"] is True and by_key["NODE_ENV"]["value"] == "staging"
    assert "s3cr3t" not in text and "added API_KEY" in text and "updated NODE_ENV" in text


@pytest.mark.anyio
async def test_set_env_rejects_bad_names_without_calling_the_api():
    server, calls = make_server(api)
    text = await call(server, "set_env", project_id=42, variables={"1BAD": "x"})
    assert text.startswith("Error:") and calls == []


@pytest.mark.anyio
async def test_unset_env_previews_then_removes():
    server, calls = make_server(api)
    preview = await call(server, "unset_env", project_id=42, keys=["NODE_ENV", "NOPE"])
    assert preview.startswith("Preview:") and "NOPE not found" in preview and writes(calls) == []
    await call(server, "unset_env", project_id=42, keys=["NODE_ENV"], confirm=True)
    keys = [v["key"] for v in json.loads(writes(calls)[0].content)["variables"]]
    assert keys == ["DATABASE_URL"]


@pytest.mark.anyio
async def test_apply_env_changes_previews_then_restarts():
    server, calls = make_server(api)
    assert (await call(server, "apply_env_changes", project_id=42)).startswith("Preview:") and writes(calls) == []
    await call(server, "apply_env_changes", project_id=42, rebuild=True, confirm=True)
    post = writes(calls)[0]
    assert post.url.path == "/projects/42/redeploy" and post.url.params["rebuild"] == "true"


@pytest.mark.anyio
async def test_add_database_validates_the_kind():
    server, calls = make_server(api)
    assert (await call(server, "add_database", project_id=42, kind="oracle")).startswith("Error:") and calls == []
    text = await call(server, "add_database", project_id=42, kind="Postgres")
    assert json.loads(writes(calls)[0].content) == {"kind": "postgres"} and "next redeploy" in text


@pytest.mark.anyio
async def test_annotations_for_step_2b():
    server, _ = make_server(api)
    tools = {t.name: t.annotations for t in await server.list_tools()}
    for name in ("get_runtime_logs", "get_runtime_errors", "list_env"):
        assert tools[name].readOnlyHint is True, name
    for name in ("set_env", "add_database"):
        assert tools[name].destructiveHint is False, name
    for name in ("unset_env", "apply_env_changes"):
        assert tools[name].destructiveHint is True, name
