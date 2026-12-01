"""Qeda MCP server.

Read-only tools for now: projects, repositories, stack detection, deployments,
build logs and the wallet. Enough for an agent to find a project, understand
how Qeda will build a repo, and explain why a deploy failed. Authentication
uses an existing `qeda_` API token; OAuth comes later (see the MCP spec doc).
"""
from __future__ import annotations

import argparse
import os
import re
from typing import Any, Awaitable, Callable

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .api import DEFAULT_API_URL, QedaApiError, QedaClient

INSTRUCTIONS = (
    "Qeda Cloud is a deployment platform paid from a prepaid wallet (Mobile Money). "
    "Use list_projects to find a project id, get_deployment for its status, and get_build_logs "
    "to see why a deployment failed: the lines that start with ✗ or contain ERROR usually name the cause. "
    "Before deploying a repository, list_github_accounts shows the accounts this connection may use, "
    "list_repos finds the repository and detect_stack shows how Qeda will build it. "
    "get_wallet tells whether the balance can pay for running services. "
    "To deploy: create_project (or reuse a project), then deploy_from_git, then follow it with get_build_logs. "
    "redeploy and cancel_deployment first return a preview: show it to the user, and call again with "
    "confirm=true only after they agree."
)

# Keep answers small enough for an agent's context: the cause of a failed build
# is almost always in the last lines.
DEFAULT_MAX_LINES = 150
TERMINAL_STATUSES = {"running", "built", "failed", "cancelled"}
SEARCH_PAGES = 5

# MCP tool annotations: clients use them to decide when to ask the user first.
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def create_server(client_factory: Callable[[], QedaClient]) -> FastMCP:
    """`client_factory()` returns a QedaClient; injected so tests can mock the API."""
    mcp = FastMCP("qeda", instructions=INSTRUCTIONS)

    async def run(call: Callable[[QedaClient], Awaitable[str]]) -> str:
        """One client per tool call; API errors become a readable answer, never an exception."""
        client = client_factory()
        try:
            return await call(client)
        except QedaApiError as exc:
            return f"Error: {exc}"
        finally:
            await client.aclose()

    @mcp.tool(annotations=READ)
    async def list_projects() -> str:
        """List the Qeda projects you can access, with their id, your role and their services."""
        async def call(client: QedaClient) -> str:
            projects = await client.list_projects()
            if not projects:
                return "No projects on this Qeda account yet."
            lines = [f"{len(projects)} project(s):"]
            for p in projects:
                lines.append(
                    f"- id {p.get('id')} · {p.get('name')} · role {p.get('role')} · "
                    f"{p.get('running_services_count', 0)} running, {p.get('stopped_services_count', 0)} stopped · "
                    f"{p.get('deployments_count', 0)} deployment(s)"
                )
            return "\n".join(lines)
        return await run(call)

    @mcp.tool(annotations=READ)
    async def list_github_accounts() -> str:
        """List the GitHub accounts (personal and organizations) this connection may
        use. Pass an account's name to list_repos to see its repositories. The user
        chooses these accounts in the Qeda dashboard, Settings → MCP Server."""
        async def call(client: QedaClient) -> str:
            accounts = await client.list_installations()
            if not accounts:
                return ("No GitHub account is available to this connection. Ask the user to allow one in the "
                        "Qeda dashboard, Settings → MCP Server.")
            lines = [f"{len(accounts)} GitHub account(s):"]
            for a in accounts:
                kind = "organization" if a.get("type") == "Organization" else "personal"
                lines.append(f"- {a.get('account')} · {kind} · installation_id {a.get('id')}")
            return "\n".join(lines)
        return await run(call)

    @mcp.tool(annotations=READ)
    async def list_repos(
        account: str | None = None,
        search: str | None = None,
        installation_id: int | None = None,
        page: int = 1,
    ) -> str:
        """List the GitHub repositories Qeda can deploy (30 per page).

        account is a GitHub account or organization name from list_github_accounts
        (for example "Qeda-io"); installation_id does the same by id. Without
        either, the first account is listed. search filters by name, across up to
        5 pages (150 repositories).
        """
        async def call(client: QedaClient) -> str:
            nonlocal installation_id
            if account and installation_id is None:
                accounts = await client.list_installations()
                match = next((a for a in accounts if str(a.get("account", "")).lower() == account.lower()), None)
                if match is None:
                    names = ", ".join(str(a.get("account")) for a in accounts) or "none"
                    return (f"Error: no GitHub account named {account} for this connection (available: {names}). "
                            "The user can add it in the Qeda dashboard, Settings → MCP Server.")
                installation_id = int(match["id"])
            if search:
                # The API filters each page separately: walk pages until we have matches.
                repos = []
                for p in range(max(1, page), max(1, page) + SEARCH_PAGES):
                    found = await client.list_repos(None, installation_id, p)
                    repos += [r for r in found if search.lower() in str(r.get("full_name", "")).lower()]
                    if len(found) < 30:
                        break
            else:
                repos = await client.list_repos(None, installation_id, max(1, page))
            if not repos:
                return "No repository found." + (" Try another search, or the next page." if search or page > 1 else
                                                 " Connect GitHub in the Qeda dashboard first.")
            lines = [f"{len(repos)} repositor{'y' if len(repos) == 1 else 'ies'} (page {page}):"]
            for r in repos:
                details = [f"branch {r.get('default_branch')}", "private" if r.get("private") else "public"]
                if r.get("language"):
                    details.append(r["language"])
                lines.append(f"- {r.get('full_name')} · " + " · ".join(details))
            if not search and len(repos) == 30:
                lines.append(f"More may exist: call again with page={page + 1}.")
            return "\n".join(lines)
        return await run(call)

    @mcp.tool(annotations=READ)
    async def detect_stack(repo_full_name: str, branch: str = "main") -> str:
        """Show how Qeda will build a GitHub repository: runtime, framework, build and
        start commands, port, databases it needs, environment variables it expects,
        and version alerts. Nothing is deployed.

        repo_full_name is "owner/repo".
        """
        if not REPO_NAME.match(repo_full_name):
            return 'Error: repo_full_name must look like "owner/repo".'
        owner, repo = repo_full_name.split("/")

        async def call(client: QedaClient) -> str:
            return _format_stack(repo_full_name, branch, await client.detect_stack(owner, repo, branch))
        return await run(call)

    @mcp.tool(annotations=READ)
    async def get_deployment(project_id: int, deployment_id: int | None = None) -> str:
        """Get a deployment's status, URL, commit, build time and cluster health,
        plus the project's recent deployments. Without deployment_id, reads the
        latest one. Use get_build_logs for the log lines.
        """
        async def call(client: QedaClient) -> str:
            recent = await client.list_deployments(project_id, limit=5)
            if not recent:
                return f"Project {project_id} has no deployment yet."
            dep_id = deployment_id if deployment_id is not None else int(recent[0]["id"])
            deployment = await client.get_deployment(project_id, dep_id)
            return _format_deployment(deployment, recent)
        return await run(call)

    @mcp.tool(annotations=READ)
    async def get_build_logs(
        project_id: int,
        deployment_id: int | None = None,
        after_id: int = 0,
        max_lines: int = DEFAULT_MAX_LINES,
    ) -> str:
        """Get a deployment's status, error message and build log lines.

        Without deployment_id, reads the project's latest deployment. To follow a
        build in progress, call again with after_id set to the cursor returned.
        Only the last max_lines lines are returned.
        """
        max_lines = max(1, min(max_lines, 1000))

        async def call(client: QedaClient) -> str:
            dep_id = deployment_id
            if dep_id is None:
                latest = await client.list_deployments(project_id, limit=1)
                if not latest:
                    return f"Project {project_id} has no deployment yet."
                dep_id = int(latest[0]["id"])
            deployment = await client.get_deployment(project_id, dep_id)
            chunk = await client.get_deploy_logs(project_id, dep_id, after_id=after_id)
            return _format_logs(deployment, chunk, after_id, max_lines)
        return await run(call)

    @mcp.tool(annotations=READ)
    async def get_wallet() -> str:
        """Get the prepaid wallet: balance, daily burn, days left, whether new deploys
        are blocked, and the monthly cost of each running project."""
        async def call(client: QedaClient) -> str:
            return _format_wallet(await client.get_wallet())
        return await run(call)

    # ── Step 2: deploying ───────────────────────────────────────────────────

    @mcp.tool(annotations=WRITE)
    async def create_project(name: str, description: str | None = None) -> str:
        """Create an empty Qeda project, then deploy a repository into it with deploy_from_git."""
        name = name.strip()
        if not name:
            return "Error: give the project a name."

        async def call(client: QedaClient) -> str:
            p = await client.create_project(name, description)
            return f"Project created: id {p.get('id')} · {p.get('name')}. Deploy into it with deploy_from_git(project_id={p.get('id')}, …)."
        return await run(call)

    @mcp.tool(annotations=WRITE)
    async def deploy_from_git(
        project_id: int,
        repo_full_name: str,
        branch: str = "main",
        build_command: str | None = None,
        start_command: str | None = None,
        port: int | None = None,
    ) -> str:
        """Deploy a GitHub repository ("owner/repo") into a Qeda project. Qeda detects the
        stack (see detect_stack); pass build_command, start_command or port only to override
        it. Running services are paid from the user's prepaid wallet. Returns the deployment
        id: follow the build with get_build_logs."""
        if not REPO_NAME.match(repo_full_name):
            return 'Error: repo_full_name must look like "owner/repo".'
        body: dict[str, Any] = {"repo_full_name": repo_full_name, "branch": branch, "provider": "github"}
        if build_command:
            body["build_command"] = build_command
        if start_command:
            body["start_command"] = start_command
        if port:
            body["port"] = port

        async def call(client: QedaClient) -> str:
            d = await client.deploy_from_git(project_id, body)
            return (
                f"Deployment {d.get('id')} started for {repo_full_name} ({branch}) in project {project_id}: {d.get('status')}.\n"
                f"Follow it with get_build_logs(project_id={project_id}, deployment_id={d.get('id')}), "
                "passing the returned cursor as after_id until it is finished."
            )
        return await run(call)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def redeploy(
        project_id: int,
        deployment_id: int | None = None,
        rebuild_from_branch: bool = True,
        confirm: bool = False,
    ) -> str:
        """Redeploy a project. rebuild_from_branch=true (default) rebuilds from the latest
        commit of its branch; false re-deploys the given deployment as it was (rollback).
        Without deployment_id, the latest deployment is used. It replaces what is live:
        the first call only returns a preview; call again with confirm=true once the user agrees."""
        async def call(client: QedaClient) -> str:
            recent = await client.list_deployments(project_id, limit=5)
            if not recent:
                return f"Project {project_id} has no deployment to redeploy. Use deploy_from_git first."
            src = next((r for r in recent if int(r["id"]) == deployment_id), None) if deployment_id else recent[0]
            if src is None:
                src = await client.get_deployment(project_id, int(deployment_id))
            sha = (src.get("commit_sha") or "")[:7]
            what = (f"rebuild project {project_id} from the latest commit of branch {src.get('branch')}"
                    if rebuild_from_branch else
                    f"roll project {project_id} back to deployment {src.get('id')}{' (commit ' + sha + ')' if sha else ''}")
            if not confirm:
                return (f"Preview: this will {what}, replacing what is live now. Nothing was done.\n"
                        "Ask the user; if they agree, call redeploy again with the same arguments and confirm=true.")
            d = await client.redeploy(project_id, int(src["id"]), latest=rebuild_from_branch)
            return (f"Redeploy started: deployment {d.get('id')} ({what}): {d.get('status')}.\n"
                    f"Follow it with get_build_logs(project_id={project_id}, deployment_id={d.get('id')}).")
        return await run(call)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def cancel_deployment(project_id: int, deployment_id: int, confirm: bool = False) -> str:
        """Cancel a deployment that is still building. Its work is discarded; what was live
        before stays live. The first call only returns a preview; call again with
        confirm=true once the user agrees."""
        async def call(client: QedaClient) -> str:
            d = await client.get_deployment(project_id, deployment_id)
            status = d.get("status")
            if status in TERMINAL_STATUSES:
                return f"Deployment {deployment_id} is already finished ({status}): nothing to cancel."
            if not confirm:
                return (f"Preview: this will cancel deployment {deployment_id} of project {project_id} "
                        f"(now {status}). Nothing was done.\n"
                        "Ask the user; if they agree, call cancel_deployment again with confirm=true.")
            c = await client.cancel_deployment(project_id, deployment_id)
            return f"Deployment {deployment_id} cancelled: {c.get('status')}."
        return await run(call)

    return mcp


def _money(cents: Any, currency: str) -> str:
    """Wallet amounts are minor units (x100) of the wallet currency."""
    try:
        value = int(cents) / 100
    except (TypeError, ValueError):
        return "unknown"
    return f"{value:,.0f} {currency}".replace(",", " ")


def _format_wallet(w: dict[str, Any]) -> str:
    cur = w.get("currency") or ""
    lines = [f"Balance: {_money(w.get('balance_cents'), cur)}"]
    if w.get("pending_usage_cents"):
        lines.append(f"Usage not yet billed: {_money(w['pending_usage_cents'], cur)} "
                     f"(balance after billing: {_money(w.get('effective_balance_cents'), cur)})")
    lines.append(f"Spending: {_money(w.get('daily_burn_cents'), cur)} per day, "
                 f"about {_money(w.get('monthly_projection_cents'), cur)} per month")
    if w.get("days_left") is not None:
        lines.append(f"Days left at this rate: {w['days_left']}")
    if w.get("blocked"):
        lines.append("New deploys are BLOCKED: the balance is zero or negative. Ask the user to top up in the dashboard.")
    elif w.get("low_balance"):
        lines.append("Low balance: less than 2 days left. Suggest a top-up to the user.")
    if w.get("metering_enabled") is False:
        lines.append("Note: usage metering is off on this platform for now, so nothing is being debited.")
    projects = w.get("projects") or []
    if projects:
        lines.append("")
        lines.append("Running projects (allocated cost):")
        for p in projects:
            hourly = p.get("total_cents")
            monthly = int(hourly) * 730 if isinstance(hourly, (int, float)) else None
            lines.append(f"- id {p.get('project_id')} · {p.get('project_name')} · "
                         f"{_money(monthly, cur) if monthly is not None else 'unknown'} per month")
    return "\n".join(lines)


def _format_stack(repo: str, branch: str, s: dict[str, Any]) -> str:
    lines = [f"{repo} ({branch}): how Qeda will build it"]
    lines.append(f"Runtime: {s.get('runtime') or 'not detected'}" + (f" · framework {s['framework']}" if s.get("framework") else ""))
    if s.get("has_dockerfile"):
        lines.append("A Dockerfile is present: Qeda builds it as-is.")
    lines.append(f"Build command: {s.get('build_command') or 'none (dependencies are installed automatically)'}")
    lines.append(f"Start command: {s.get('start_command') or 'not detected: set one before deploying'}")
    if s.get("port"):
        lines.append(f"Port: {s['port']}")
    companions = s.get("companions") or []
    if companions:
        lines.append("Services it seems to need: " + "; ".join(f"{c.get('label')} ({c.get('reason')})" for c in companions))
    env = s.get("env_template") or []
    if env:
        names = []
        for v in env:
            tags = [t for t, on in (("secret", v.get("is_secret")), ("generated by Qeda", v.get("generated"))) if on]
            names.append(v.get("key", "?") + (f" [{', '.join(tags)}]" if tags else ""))
        lines.append(f"Environment variables it expects ({len(env)}): " + ", ".join(names))
    for alert in s.get("version_alerts") or []:
        lines.append(f"Version alert: {alert}")
    for note in s.get("notes") or []:
        lines.append(f"Note: {note}")
    return "\n".join(lines)


def _format_deployment(d: dict[str, Any], recent: list[dict[str, Any]]) -> str:
    lines = [f"Deployment {d.get('id')} of project {d.get('project_id')}: {d.get('status')}"]
    commit = d.get("commit_sha")
    lines.append(f"Branch {d.get('branch')}{' · commit ' + commit[:7] if commit else ''} · trigger {d.get('trigger')}")
    if d.get("runtime") or d.get("framework"):
        lines.append(f"Runtime {d.get('runtime') or '?'}" + (f" · framework {d['framework']}" if d.get("framework") else ""))
    if d.get("build_duration_seconds") is not None:
        lines.append(f"Build time: {d['build_duration_seconds']} s")
    if d.get("public_url"):
        lines.append(f"URL: {d['public_url']}")
    if d.get("health_status") or d.get("sync_status"):
        lines.append(f"Cluster: health {d.get('health_status') or '?'}, sync {d.get('sync_status') or '?'}"
                     + (f" ({d['status_message']})" if d.get("status_message") else ""))
    if d.get("error_message"):
        lines.append(f"Error: {d['error_message']}")
    if len(recent) > 1:
        lines.append("")
        lines.append("Recent deployments:")
        for r in recent:
            sha = (r.get("commit_sha") or "")[:7]
            lines.append(f"- {r.get('id')} · {r.get('status')}{' · ' + sha if sha else ''}")
    return "\n".join(lines)


def _format_logs(deployment: dict[str, Any], chunk: dict[str, Any], after_id: int, max_lines: int) -> str:
    status = deployment.get("status", "unknown")
    head = [
        f"Deployment {deployment.get('id')} of project {deployment.get('project_id')}: {status}",
    ]
    commit = deployment.get("commit_sha")
    if commit or deployment.get("branch"):
        head.append(f"Branch {deployment.get('branch')}{' · commit ' + commit[:7] if commit else ''}")
    if deployment.get("error_message"):
        head.append(f"Error: {deployment['error_message']}")
    if deployment.get("public_url"):
        head.append(f"URL: {deployment['public_url']}")
    if chunk.get("hint"):
        head.append(f"Hint: {chunk['hint']}")

    lines = [line.get("message", "") for line in chunk.get("lines", [])]
    skipped = max(0, len(lines) - max_lines)
    shown = lines[-max_lines:]
    cursor = chunk.get("cursor", after_id)

    body = ["", f"Log lines ({len(lines)} new since cursor {after_id}{f', first {skipped} omitted' if skipped else ''}):"]
    body.extend(shown if shown else ["(no new lines)"])
    body.append("")
    if status in TERMINAL_STATUSES:
        body.append(f"The deployment is finished ({status}). Cursor: {cursor}.")
    else:
        body.append(f"Still in progress. Call again with after_id={cursor} for new lines.")
    return "\n".join(head + body)


def main() -> None:
    parser = argparse.ArgumentParser(description="Qeda MCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    args = parser.parse_args()

    token = os.environ.get("QEDA_API_TOKEN", "")
    base_url = os.environ.get("QEDA_API_URL", DEFAULT_API_URL)
    if not token:  # fail fast, before the agent connects
        raise SystemExit("QEDA_API_TOKEN is not set. Create a token in the Qeda dashboard and pass it to the server.")
    server = create_server(lambda: QedaClient(token, base_url))
    server.run(transport=args.transport)


if __name__ == "__main__":
    main()
