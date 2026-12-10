"""Thin client for the Qeda public API.

The MCP server is only a client of the API: it calls the same routes as the
dashboard, with the user's own `qeda_` token. The token allow-list in
qeda-backend (`app/api_tokens.py`) stays the only security boundary.
"""
from __future__ import annotations

from typing import Any

from urllib.parse import quote

import httpx

DEFAULT_API_URL = "https://api.qeda.io"


class QedaApiError(Exception):
    """An API call failed. The message is safe to show to the agent: it never contains the token."""


class QedaClient:
    def __init__(self, token: str, base_url: str = DEFAULT_API_URL, transport: httpx.AsyncBaseTransport | None = None):
        if not token:
            raise QedaApiError("QEDA_API_TOKEN is not set. Create a token in the Qeda dashboard and pass it to the server.")
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}", "User-Agent": "qeda-mcp"},
            timeout=30.0,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def _post(self, path: str, body: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> Any:
        return await self._request("POST", path, params=params, json=body)

    async def _request(self, method: str, path: str, params: dict[str, Any] | None = None,
                       json: dict[str, Any] | None = None) -> Any:
        try:
            response = await self._http.request(method, path, params=params, json=json)
        except httpx.HTTPError as exc:
            raise QedaApiError(f"Could not reach the Qeda API ({type(exc).__name__}).") from exc
        if response.status_code == 401:
            raise QedaApiError("The Qeda token is invalid, expired or revoked. Create a new one in the dashboard.")
        if response.status_code == 403:
            # The API says why (read-only token, repository not allowed in the MCP server tab…).
            detail = _detail(response)
            raise QedaApiError(detail or "This token is not allowed to call this route, or you are not a member of this project.")
        if response.status_code == 402:
            # Prepaid wallet empty: nothing new can be deployed until the user tops up.
            detail = _detail(response)
            raise QedaApiError((detail or "The wallet balance is empty.")
                               + " Ask the user to top up their Qeda wallet (Mobile Money) in the dashboard.")
        if response.status_code == 404:
            # The API names what is missing ("No github connection found…", "Deployment not found").
            detail = _detail(response)
            raise QedaApiError(detail or "Not found: check the project or deployment id.")
        if response.status_code >= 400:
            detail = _detail(response)
            raise QedaApiError(f"The Qeda API returned {response.status_code}{': ' + detail if detail else ''}.")
        return response.json()

    async def list_projects(self) -> list[dict[str, Any]]:
        return await self._get("/projects")

    async def list_deployments(self, project_id: int, limit: int = 1) -> list[dict[str, Any]]:
        return await self._get(f"/projects/{project_id}/deployments", {"limit": limit})

    async def get_deployment(self, project_id: int, deployment_id: int) -> dict[str, Any]:
        return await self._get(f"/projects/{project_id}/deployments/{deployment_id}")

    async def create_project(self, name: str, description: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"name": name}
        if description:
            body["description"] = description
        return await self._post("/projects", body)

    async def deploy_from_git(self, project_id: int, body: dict[str, Any]) -> dict[str, Any]:
        return await self._post(f"/projects/{project_id}/deploy/git", body)

    async def redeploy(self, project_id: int, deployment_id: int, latest: bool) -> dict[str, Any]:
        """latest=True rebuilds from the branch HEAD; False re-deploys that deployment (rollback)."""
        return await self._post(f"/projects/{project_id}/deployments/{deployment_id}/redeploy",
                                params={"latest": str(latest).lower()})

    async def cancel_deployment(self, project_id: int, deployment_id: int) -> dict[str, Any]:
        return await self._post(f"/projects/{project_id}/deployments/{deployment_id}/cancel")

    async def get_wallet(self) -> dict[str, Any]:
        return await self._get("/wallet")

    async def list_installations(self) -> list[dict[str, Any]]:
        """GitHub accounts (App installations) this token may use."""
        return await self._get("/git/installations")

    async def list_repos(self, search: str | None = None, installation_id: int | None = None, page: int = 1) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"provider": "github", "page": page, "per_page": 30}
        if search:
            params["search"] = search
        if installation_id:
            params["installation_id"] = installation_id
        return await self._get("/git/repos", params)

    async def detect_stack(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
        return await self._get(f"/git/detect/{owner}/{repo}", {"branch": branch})

    async def get_deploy_logs(self, project_id: int, deployment_id: int, after_id: int = 0, limit: int = 1000) -> dict[str, Any]:
        """Cursor-paged log lines (build, system and the running app). Pass the returned `cursor` back as `after_id`."""
        return await self._get(
            f"/projects/{project_id}/deployments/{deployment_id}/deploy-logs",
            {"after_id": after_id, "limit": limit},
        )

    async def list_env(self, project_id: int) -> list[dict[str, Any]]:
        """Secrets come back with value "" (write-only on the API side)."""
        return await self._get(f"/projects/{project_id}/env")

    async def put_env(self, project_id: int, variables: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replaces the WHOLE set; a secret sent with value "" keeps its stored value."""
        return await self._request("PUT", f"/projects/{project_id}/env", json={"variables": variables})

    async def restart_with_config(self, project_id: int, rebuild: bool) -> dict[str, Any]:
        """Applies the current variables: re-renders the running service (no rebuild), or rebuilds."""
        return await self._post(f"/projects/{project_id}/redeploy", params={"rebuild": str(rebuild).lower()})

    async def add_companion(self, project_id: int, kind: str) -> dict[str, Any]:
        return await self._post(f"/projects/{project_id}/companions", {"kind": kind})

    async def get_networking(self, project_id: int) -> dict[str, Any]:
        """Generated domain, custom domains and, per custom domain, its DNS check and the records to create."""
        return await self._get(f"/projects/{project_id}/networking")

    async def add_domain(self, project_id: int, domain: str) -> dict[str, Any]:
        return await self._post(f"/projects/{project_id}/networking/domains", {"domain": domain})

    async def verify_domain(self, project_id: int, domain: str) -> dict[str, Any]:
        return await self._post(f"/projects/{project_id}/networking/domains/{quote(domain, safe='')}/verify")

    async def remove_domain(self, project_id: int, domain: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/projects/{project_id}/networking/domains/{quote(domain, safe='')}")

    async def set_subdomain(self, project_id: int, subdomain: str) -> dict[str, Any]:
        return await self._request("PATCH", f"/projects/{project_id}/networking/subdomain", json={"subdomain": subdomain})

    async def usage_history(self, project_id: int, hours: int) -> dict[str, Any]:
        """Hourly average CPU (millicores) and memory (MiB), plus the live sample. Not a bill."""
        return await self._get(f"/projects/{project_id}/usage/history", {"hours": hours})

    async def list_templates(self) -> list[dict[str, Any]]:
        return await self._get("/templates")

    async def deploy_template(self, project_id: int, template: str) -> dict[str, Any]:
        return await self._post(f"/projects/{project_id}/deploy/template", {"template": template})

    async def delete_project(self, project_id: int) -> dict[str, Any]:
        return await self._request("DELETE", f"/projects/{project_id}")

    async def request_topup(self, amount_cents: int) -> dict[str, Any]:
        """A payment link for the account owner (qeda-backend POST /agent/topup)."""
        return await self._post("/agent/topup", {"amount": amount_cents})

    async def estimate_cost(self, cpu_millicores: int | None, memory_mb: int | None, databases: int) -> dict[str, Any]:
        """Price on the user's country grid; for a connection, also what it may still add today."""
        params: dict[str, Any] = {"databases": databases}
        if cpu_millicores is not None:
            params["cpu_millicores"] = cpu_millicores
        if memory_mb is not None:
            params["memory_mb"] = memory_mb
        return await self._get("/pricing/estimate", params)


def _detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except Exception:
        return ""
    return detail[:200] if isinstance(detail, str) else ""
