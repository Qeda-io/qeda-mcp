"""list_github_accounts, and list_repos by account name, against a mocked API."""
from __future__ import annotations

import httpx
import pytest

from tests.test_tools import call, make_server

ACCOUNTS = [
    {"id": 111, "account": "themango314", "type": "User", "avatar_url": ""},
    {"id": 222, "account": "Qeda-io", "type": "Organization", "avatar_url": ""},
]
ORG_REPOS = [{"id": 9, "full_name": "Qeda-io/qeda-pay", "private": True, "default_branch": "main", "language": "TypeScript"}]


def api(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/git/installations":
        return httpx.Response(200, json=ACCOUNTS)
    if path == "/git/repos":
        if request.url.params.get("installation_id") == "222":
            return httpx.Response(200, json=ORG_REPOS)
        return httpx.Response(200, json=[{"id": 1, "full_name": "themango314/old", "default_branch": "master"}])
    return httpx.Response(404, json={"detail": "Not found"})


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_list_github_accounts_names_personal_and_organizations():
    server, _ = make_server(api)
    text = await call(server, "list_github_accounts")
    assert "- themango314 · personal · installation_id 111" in text
    assert "- Qeda-io · organization · installation_id 222" in text


@pytest.mark.anyio
async def test_no_account_points_to_the_dashboard_tab():
    server, _ = make_server(lambda r: httpx.Response(200, json=[]))
    text = await call(server, "list_github_accounts")
    assert "Settings → MCP Server" in text


@pytest.mark.anyio
async def test_list_repos_by_account_name_resolves_the_installation():
    server, calls = make_server(api)
    text = await call(server, "list_repos", account="qeda-io")
    assert calls[-1].url.params["installation_id"] == "222"
    assert "Qeda-io/qeda-pay" in text and "themango314/old" not in text


@pytest.mark.anyio
async def test_list_repos_unknown_account_lists_the_available_ones():
    server, calls = make_server(api)
    text = await call(server, "list_repos", account="acme")
    assert text.startswith("Error: no GitHub account named acme")
    assert "themango314, Qeda-io" in text
    assert all(c.url.path != "/git/repos" for c in calls)


@pytest.mark.anyio
async def test_a_refusal_from_the_api_is_shown_as_the_api_explains_it():
    detail = "This connection can't access Qeda-io/qeda-backend. Allow it in the MCP server tab of the Qeda dashboard."
    server, _ = make_server(lambda r: httpx.Response(403, json={"detail": detail}))
    text = await call(server, "detect_stack", repo_full_name="Qeda-io/qeda-backend")
    assert text == f"Error: {detail}"


@pytest.mark.anyio
async def test_a_missing_github_connection_is_explained():
    detail = "No github connection found."
    server, _ = make_server(lambda r: httpx.Response(404, json={"detail": detail}))
    assert await call(server, "list_github_accounts") == f"Error: {detail}"
