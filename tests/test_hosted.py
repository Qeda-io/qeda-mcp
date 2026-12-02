"""Hosted mode (streamable HTTP + OAuth resource server), against a mocked Qeda API."""
from __future__ import annotations

import json

import httpx
import pytest
from starlette.testclient import TestClient

from qeda_mcp.hosted import QedaTokenVerifier, build_hosted_server

PUBLIC = "https://mcp.test/mcp"
ISSUER = "https://api.test"
GOOD = "qoat_" + "a" * 40
GOOD_PAT = "qeda_" + "b" * 40
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
           "MCP-Protocol-Version": "2025-06-18"}


def make_api():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        auth = request.headers.get("authorization", "")
        if auth not in (f"Bearer {GOOD}", f"Bearer {GOOD_PAT}"):
            return httpx.Response(401, json={"detail": "Invalid access token."})
        if request.url.path == "/users/me":
            return httpx.Response(200, json={"id": 5, "email": "x@example.com"})
        if request.url.path == "/projects":
            return httpx.Response(200, json=[{"id": 42, "name": "shop", "role": "owner",
                                              "running_services_count": 1, "stopped_services_count": 0,
                                              "deployments_count": 2}])
        return httpx.Response(404, json={"detail": "Not found"})

    return httpx.MockTransport(handler), calls


def rpc(client: TestClient, method: str, params: dict | None = None, token: str | None = GOOD):
    headers = dict(HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", headers=headers, content=json.dumps(body))


@pytest.fixture
def hosted():
    transport, calls = make_api()
    app = build_hosted_server(ISSUER, PUBLIC, ISSUER, transport=transport).streamable_http_app()
    with TestClient(app, base_url="https://mcp.test") as client:
        yield client, calls


def test_health(hosted):
    client, _ = hosted
    assert client.get("/healthz").text == "ok"


def test_protected_resource_metadata_points_to_qeda(hosted):
    client, _ = hosted
    r = client.get("/.well-known/oauth-protected-resource/mcp")
    meta = r.json()
    assert r.status_code == 200 and meta["resource"].rstrip("/") == PUBLIC
    assert [s.rstrip("/") for s in meta["authorization_servers"]] == [ISSUER]


def test_no_token_gets_401_with_the_metadata_url(hosted):
    client, calls = hosted
    r = rpc(client, "tools/list", token=None)
    assert r.status_code == 401
    assert 'resource_metadata="https://mcp.test/.well-known/oauth-protected-resource/mcp"' in r.headers["www-authenticate"]
    assert calls == []


def test_unknown_or_foreign_tokens_are_refused(hosted):
    client, calls = hosted
    assert rpc(client, "tools/list", token="qoat_" + "z" * 40).status_code == 401
    assert len(calls) == 1   # asked the API once
    assert rpc(client, "tools/list", token="ghp_notours").status_code == 401
    assert len(calls) == 1   # never forwards a token that isn't Qeda's


def test_a_tool_call_runs_with_the_callers_own_token(hosted):
    client, calls = hosted
    r = rpc(client, "tools/call", {"name": "list_projects", "arguments": {}})
    assert r.status_code == 200, r.text
    text = r.json()["result"]["content"][0]["text"]
    assert "id 42 · shop" in text
    project_calls = [c for c in calls if c.url.path == "/projects"]
    assert project_calls and project_calls[0].headers["authorization"] == f"Bearer {GOOD}"


def test_an_api_token_works_too(hosted):
    client, _ = hosted
    r = rpc(client, "tools/list", token=GOOD_PAT)
    assert r.status_code == 200 and any(t["name"] == "delete_project" for t in r.json()["result"]["tools"])


@pytest.mark.anyio
async def test_verifier_caches_a_success_for_a_minute():
    transport, calls = make_api()
    v = QedaTokenVerifier(ISSUER, PUBLIC, transport=transport)
    first = await v.verify_token(GOOD)
    second = await v.verify_token(GOOD)
    assert first is second and first.subject == "5" and first.resource == PUBLIC
    assert len([c for c in calls if c.url.path == "/users/me"]) == 1


@pytest.mark.anyio
async def test_verifier_refuses_when_the_api_is_down():
    def down(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")
    v = QedaTokenVerifier(ISSUER, PUBLIC, transport=httpx.MockTransport(down))
    assert await v.verify_token(GOOD) is None


@pytest.fixture
def anyio_backend():
    return "asyncio"
