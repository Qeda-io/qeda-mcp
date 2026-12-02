"""Step B: deployment history, domains, usage, templates, project deletion."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_tools import call, make_server

NET = {
    "domain": "app-42.qeda.app", "subdomain": "app-42", "port": 3000, "cname_target": "app-42.qeda.app",
    "custom_domains": ["www.example.com", "shop.example.com"],
    "domain_checks": {
        "www.example.com": {"domain": "www.example.com", "verified": True},
        "shop.example.com": {"domain": "shop.example.com", "verified": False, "found": "nothing",
                             "message": "No record found.",
                             "records": [{"type": "CNAME", "name": "shop", "value": "app-42.qeda.app"}]},
    },
}


def api(request: httpx.Request) -> httpx.Response:
    path, method = request.url.path, request.method
    if path == "/projects" and method == "GET":
        return httpx.Response(200, json=[{"id": 42, "name": "shop"}])
    if path == "/projects/42" and method == "DELETE":
        return httpx.Response(200, json={"ok": True})
    if path == "/projects/42/deployments":
        return httpx.Response(200, json=[
            {"id": 9, "status": "running", "branch": "main", "commit_sha": "bbbbbbb9", "trigger": "push", "created_at": "2026-12-02T10:00:00Z"},
            {"id": 8, "status": "failed", "branch": "main", "commit_sha": "aaaaaaa8", "trigger": "manual"},
        ])
    if path == "/projects/42/networking" and method == "GET":
        return httpx.Response(200, json=NET)
    if path == "/projects/42/networking/domains" and method == "POST":
        d = json.loads(request.content)["domain"]
        return httpx.Response(200, json={**NET, "custom_domains": NET["custom_domains"] + [d], "domain_checks": {
            d: {"domain": d, "verified": False, "records": [{"type": "CNAME", "name": "api", "value": "app-42.qeda.app"}]}}})
    if path.startswith("/projects/42/networking/domains/") and path.endswith("/verify"):
        return httpx.Response(200, json=NET)
    if path.startswith("/projects/42/networking/domains/") and method == "DELETE":
        return httpx.Response(200, json=NET)
    if path == "/projects/42/networking/subdomain" and method == "PATCH":
        return httpx.Response(200, json={**NET, "domain": json.loads(request.content)["subdomain"] + ".qeda.app"})
    if path == "/projects/42/usage/history":
        return httpx.Response(200, json={"project_id": 42, "hours": int(request.url.params["hours"]), "points": [
            {"bucket": "2026-12-02T08:00:00Z", "avg_cpu_m": 10.0, "avg_mem_mib": 100.0},
            {"bucket": "2026-12-02T09:00:00Z", "avg_cpu_m": 30.0, "avg_mem_mib": 140.0},
        ], "live": {"cpu_m": 12, "mem_mib": 120, "sampled_at": "2026-12-02T09:30:00Z", "pods": 1}})
    if path == "/templates":
        return httpx.Response(200, json=[{"code": "strapi", "name": "Strapi", "description": "Headless CMS.",
                                          "runtime": "node", "port": 1337, "companions": ["postgres"], "tags": []}])
    if path == "/projects/42/deploy/template":
        return httpx.Response(200, json={"id": 12, "status": "deploying"})
    return httpx.Response(404, json={"detail": "Not found"})


@pytest.fixture
def anyio_backend():
    return "asyncio"


def writes(calls):
    return [c for c in calls if c.method in ("POST", "PUT", "PATCH", "DELETE")]


@pytest.mark.anyio
async def test_list_deployments_shows_history_and_how_to_roll_back():
    server, _ = make_server(api)
    text = await call(server, "list_deployments", project_id=42)
    assert "- 9 · running · main @ bbbbbbb · trigger push · 2026-12-02 10:00" in text
    assert "rebuild_from_branch=false" in text


@pytest.mark.anyio
async def test_get_domains_says_what_is_verified_and_what_to_create():
    server, _ = make_server(api)
    text = await call(server, "get_domains", project_id=42)
    assert "https://app-42.qeda.app (port 3000)" in text
    assert "www.example.com: DNS verified" in text
    assert "shop.example.com: not verified yet. No record found." in text
    assert "Create: CNAME record, name shop, value app-42.qeda.app" in text


@pytest.mark.anyio
async def test_add_domain_normalizes_and_returns_the_records():
    server, calls = make_server(api)
    text = await call(server, "add_domain", project_id=42, domain=" API.Example.com. ")
    assert json.loads(writes(calls)[0].content) == {"domain": "api.example.com"}
    assert "Create: CNAME record, name api" in text and "verify_domain" in text


@pytest.mark.anyio
async def test_add_domain_rejects_garbage_without_calling_the_api():
    server, calls = make_server(api)
    assert (await call(server, "add_domain", project_id=42, domain="not a domain")).startswith("Error:")
    assert calls == []


@pytest.mark.anyio
async def test_verify_domain_escapes_the_domain_in_the_path():
    server, calls = make_server(api)
    await call(server, "verify_domain", project_id=42, domain="shop.example.com")
    assert writes(calls)[0].url.path == "/projects/42/networking/domains/shop.example.com/verify"


@pytest.mark.anyio
async def test_remove_domain_previews_then_removes():
    server, calls = make_server(api)
    preview = await call(server, "remove_domain", project_id=42, domain="shop.example.com")
    assert preview.startswith("Preview:") and writes(calls) == []
    assert "is not attached" in await call(server, "remove_domain", project_id=42, domain="nope.example.com", confirm=True)
    await call(server, "remove_domain", project_id=42, domain="shop.example.com", confirm=True)
    assert [c.method for c in writes(calls)] == ["DELETE"]


@pytest.mark.anyio
async def test_set_subdomain_previews_then_renames():
    server, calls = make_server(api)
    assert (await call(server, "set_subdomain", project_id=42, subdomain="-bad")).startswith("Error:")
    preview = await call(server, "set_subdomain", project_id=42, subdomain="my-shop")
    assert preview.startswith("Preview:") and "app-42.qeda.app will stop working" in preview and writes(calls) == []
    text = await call(server, "set_subdomain", project_id=42, subdomain="my-shop", confirm=True)
    assert json.loads(writes(calls)[0].content) == {"subdomain": "my-shop"} and "https://my-shop.qeda.app" in text


@pytest.mark.anyio
async def test_get_usage_summarizes_live_average_and_peak():
    server, calls = make_server(api)
    text = await call(server, "get_usage", project_id=42, hours=999)
    assert calls[0].url.params["hours"] == str(24 * 14)
    assert "Now: 12 millicores CPU, 120 MiB memory, 1 instance(s)" in text
    assert "CPU 20 m (peak 30 m), memory 120 MiB (peak 140 MiB)" in text and "not a bill" in text


@pytest.mark.anyio
async def test_templates_list_then_deploy():
    server, calls = make_server(api)
    text = await call(server, "list_templates")
    assert "- strapi: Strapi (node) · with postgres. Headless CMS." in text
    text = await call(server, "deploy_template", project_id=42, template=" Strapi ")
    assert json.loads(writes(calls)[0].content) == {"template": "strapi"} and "deployment 12" in text


@pytest.mark.anyio
async def test_delete_project_needs_the_exact_name():
    server, calls = make_server(api)
    preview = await call(server, "delete_project", project_id=42)
    assert preview.startswith("Preview:") and 'confirm_name="shop"' in preview and writes(calls) == []
    wrong = await call(server, "delete_project", project_id=42, confirm_name="Shop")
    assert wrong.startswith("Error:") and writes(calls) == []
    assert "was deleted" in await call(server, "delete_project", project_id=42, confirm_name="shop")
    assert [(c.method, c.url.path) for c in writes(calls)] == [("DELETE", "/projects/42")]
    assert "not found" in await call(server, "delete_project", project_id=7, confirm_name="x")


@pytest.mark.anyio
async def test_annotations_for_step_b():
    server, _ = make_server(api)
    tools = {t.name: t.annotations for t in await server.list_tools()}
    for name in ("list_deployments", "get_domains", "get_usage", "list_templates"):
        assert tools[name].readOnlyHint is True, name
    for name in ("add_domain", "verify_domain", "deploy_template"):
        assert tools[name].destructiveHint is False, name
    for name in ("remove_domain", "set_subdomain", "delete_project"):
        assert tools[name].destructiveHint is True, name
