"""Qeda MCP server.

Tools to find, deploy, run and look after apps on Qeda (see README.md).

Two ways to run it:
- local (stdio, default): one `qeda_` API token from QEDA_API_TOKEN;
- hosted (streamable HTTP, `--transport streamable-http`): every request
  brings its own OAuth or API token (see hosted.py).
"""
from __future__ import annotations

import argparse
import os
import re
from typing import Any, Awaitable, Callable

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .api import DEFAULT_API_URL, QedaApiError, QedaClient
from .docs import DocsClient, is_allowed as doc_url_allowed, search as search_entries

INSTRUCTIONS = (
    "Qeda Cloud is a deployment platform paid from a prepaid wallet (Mobile Money). "
    "Use list_projects to find a project id, get_deployment for its status, and get_build_logs "
    "to see why a deployment failed: the lines that start with ✗ or contain ERROR usually name the cause. "
    "Before deploying a repository, list_github_accounts shows the accounts this connection may use, "
    "list_repos finds the repository and detect_stack shows how Qeda will build it. "
    "get_wallet tells whether the balance can pay for running services. "
    "To deploy: create_project (or reuse a project), then deploy_from_git, then follow it with get_build_logs. "
    "redeploy and cancel_deployment first return a preview: show it to the user, and call again with "
    "confirm=true only after they agree. "
    "When the app misbehaves after a deploy, start with get_runtime_errors, then get_runtime_logs. "
    "Variables: list_env, set_env (secret values can be written, never read), then apply_env_changes. "
    "add_database attaches a database; it is created on the next redeploy. "
    "list_deployments shows the history; redeploy with rebuild_from_branch=false rolls back to one of them. "
    "Domains: get_domains, add_domain (returns the DNS records the user must create), then verify_domain. "
    "get_usage shows CPU and memory over time. list_templates and deploy_template start a ready-made app. "
    "Destructive tools (redeploy, cancel_deployment, unset_env, apply_env_changes, remove_domain, "
    "set_subdomain, delete_project) first return a preview: confirm only after the user agrees. "
    "For how-to questions about Qeda (features, pricing, billing, limits), search_docs then read_doc: "
    "answer from Qeda's documentation rather than from memory."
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
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Lines that are not the running app: the build and Qeda's own timeline.
NON_APP_SOURCES = {"build", "system"}
ERROR_LINE = re.compile(
    # Case-insensitive words (TypeError, Exception, Traceback, panic, npm ERR!...), plus
    # case-SENSITIVE errno codes (ECONNREFUSED, EADDRINUSE) and HTTP 5xx statuses.
    r"(?i:\w*(?:error|exception)\b|traceback|\bpanic\b|\bfatal\b|unhandled|uncaught|segfault|err!)"
    r"|\bE[A-Z]{4,}\b"
    r"|(?i:status(?:code)?[=: ]+5\d\d)"
)
DATABASE_KINDS = {"postgres": "PostgreSQL", "mysql": "MySQL", "mongodb": "MongoDB", "redis": "Redis",
                  "rabbitmq": "RabbitMQ", "s3": "S3-compatible storage"}
DOMAIN_NAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
SUBDOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]{1,61}[a-z0-9])$")
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def create_server(client_factory: Callable[[], QedaClient], docs: DocsClient | None = None,
                  **fastmcp_options: Any) -> FastMCP:
    """`client_factory()` returns a QedaClient; injected so tests can mock the API and so
    hosted mode can build one per request. `fastmcp_options` go to FastMCP (auth, host…)."""
    mcp = FastMCP("qeda", instructions=INSTRUCTIONS, website_url="https://qeda.io", **fastmcp_options)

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

    @mcp.tool(annotations=READ)
    async def estimate_cost(cpu_millicores: int | None = None, memory_mb: int | None = None, databases: int = 0) -> str:
        """What an app would cost per month, day and hour in the user's own currency,
        before deploying it: CPU in millicores (default 500), memory in MB (default 1024)
        and how many databases it needs. Also says whether this connection may add
        costs and how much of its daily cap is left. Tell the user the cost first."""
        async def call(client: QedaClient) -> str:
            return _format_estimate(await client.estimate_cost(cpu_millicores, memory_mb, max(0, databases)))
        return await run(call)

    @mcp.tool(annotations=WRITE)
    async def request_topup(amount: int) -> str:
        """Ask for a wallet top-up when the balance is too low (see get_wallet). `amount` is in
        whole units of the wallet's currency, e.g. 5000 for 5 000 XOF. Returns a payment link:
        give it to the user, who pays with Mobile Money and confirms on their phone. Nothing is
        paid until they do; then check get_wallet. Needs the connection's spend right, and the
        amount counts against its daily cap. Never claim the wallet was topped up before the
        user confirms."""
        if amount <= 0:
            return "Error: give a positive amount, in whole units of the wallet currency (e.g. 5000 for 5 000 XOF)."

        async def call(client: QedaClient) -> str:
            return _format_topup(await client.request_topup(amount * 100))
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

    # ── Step 2b: running the app ────────────────────────────────────────────

    async def _deployment_id(client: QedaClient, project_id: int, deployment_id: int | None) -> int | None:
        if deployment_id is not None:
            return deployment_id
        latest = await client.list_deployments(project_id, limit=1)
        return int(latest[0]["id"]) if latest else None

    async def _app_lines(client: QedaClient, project_id: int, dep_id: int, after_id: int, pages: int):
        """Runtime lines of the app (build and Qeda timeline left out), oldest first."""
        lines, cursor, hint = [], after_id, None
        for _ in range(pages):
            chunk = await client.get_deploy_logs(project_id, dep_id, after_id=cursor)
            hint = chunk.get("hint") or hint
            batch = chunk.get("lines", [])
            lines += [l for l in batch if (l.get("source") or "").lower() not in NON_APP_SOURCES]
            cursor = chunk.get("cursor", cursor)
            if len(batch) < 1000:
                break
        return lines, cursor, hint

    @mcp.tool(annotations=READ)
    async def get_runtime_logs(
        project_id: int,
        deployment_id: int | None = None,
        after_id: int = 0,
        search: str | None = None,
        errors_only: bool = False,
        max_lines: int = DEFAULT_MAX_LINES,
    ) -> str:
        """Logs of the running app (its own output, not the build): latest deployment by
        default. search keeps lines containing a text; errors_only keeps error-looking
        lines. Pass the returned cursor as after_id to get only newer lines."""
        max_lines = max(1, min(max_lines, 1000))

        async def call(client: QedaClient) -> str:
            dep_id = await _deployment_id(client, project_id, deployment_id)
            if dep_id is None:
                return f"Project {project_id} has no deployment yet."
            lines, cursor, hint = await _app_lines(client, project_id, dep_id, after_id, pages=5)
            if search:
                lines = [l for l in lines if search.lower() in str(l.get("message", "")).lower()]
            if errors_only:
                lines = [l for l in lines if ERROR_LINE.search(str(l.get("message", "")))]
            shown = lines[-max_lines:]
            head = [f"Runtime logs of deployment {dep_id} (project {project_id}): {len(lines)} line(s)"
                    + (f", last {len(shown)} shown" if len(shown) < len(lines) else "")]
            if hint:
                head.append(f"Hint: {hint}")
            body = [f"[{l.get('source') or 'app'}] {l.get('message', '')}" for l in shown] or ["(no matching lines)"]
            return "\n".join(head + [""] + body + ["", f"Cursor: {cursor}. Call again with after_id={cursor} for newer lines."])
        return await run(call)

    @mcp.tool(annotations=READ)
    async def get_runtime_errors(project_id: int, deployment_id: int | None = None) -> str:
        """Errors of the running app, grouped: each distinct error once, with how many
        times it appeared and an example. Start here when the app misbehaves."""
        async def call(client: QedaClient) -> str:
            dep_id = await _deployment_id(client, project_id, deployment_id)
            if dep_id is None:
                return f"Project {project_id} has no deployment yet."
            lines, _, hint = await _app_lines(client, project_id, dep_id, 0, pages=5)
            groups: dict[str, dict[str, Any]] = {}
            for l in lines:
                msg = str(l.get("message", ""))
                if not ERROR_LINE.search(msg):
                    continue
                key = _error_signature(msg)
                g = groups.setdefault(key, {"count": 0, "example": msg, "last": l.get("created_at")})
                g["count"] += 1
                g["last"] = l.get("created_at") or g["last"]
            if not groups:
                return (f"No error in the {len(lines)} runtime line(s) of deployment {dep_id}."
                        + (f" Hint: {hint}" if hint else ""))
            ranked = sorted(groups.values(), key=lambda g: g["count"], reverse=True)
            out = [f"{len(ranked)} distinct error(s) in deployment {dep_id} (project {project_id}), most frequent first:"]
            if hint:
                out.append(f"Hint: {hint}")
            for g in ranked[:15]:
                out.append(f"- {g['count']}× {g['example'][:300]}" + (f" (last {g['last']})" if g["last"] else ""))
            return "\n".join(out)
        return await run(call)

    @mcp.tool(annotations=READ)
    async def list_env(project_id: int) -> str:
        """Environment variables of a project's service. Secret values are never shown
        (they can be written with set_env, not read)."""
        async def call(client: QedaClient) -> str:
            env = await client.list_env(project_id)
            if not env:
                return f"Project {project_id} has no environment variable."
            out = [f"{len(env)} variable(s) for project {project_id}:"]
            for v in sorted(env, key=lambda x: x.get("key", "")):
                flags = [f for f, on in (("build time", v.get("build_time")),) if on]
                if v.get("is_secret"):
                    value = "secret, set" if v.get("has_value") else "secret, empty"
                else:
                    raw = str(v.get("value", ""))
                    value = raw if len(raw) <= 80 else raw[:77] + "..."
                out.append(f"- {v.get('key')} = {value}" + (f" ({', '.join(flags)})" if flags else ""))
            out.append("Changes take effect after apply_env_changes.")
            return "\n".join(out)
        return await run(call)

    @mcp.tool(annotations=WRITE)
    async def set_env(
        project_id: int,
        variables: dict[str, str],
        secret: bool = False,
        build_time: bool = False,
    ) -> str:
        """Add or change environment variables (others are kept). secret=true stores the
        values as secrets: they can never be read back. build_time=true for variables
        the build needs (they require a rebuild). Then call apply_env_changes."""
        bad = [k for k in variables if not ENV_KEY.match(k)]
        if bad:
            return f"Error: invalid variable name(s): {', '.join(bad)}. Use letters, digits and _, not starting with a digit."
        if not variables:
            return "Error: give at least one variable."

        async def call(client: QedaClient) -> str:
            current = await client.list_env(project_id)
            by_key = {v["key"]: v for v in current}
            merged = [
                # Secrets come back with value "": sending "" keeps their stored value.
                {"key": v["key"], "value": v.get("value", ""), "is_secret": bool(v.get("is_secret")),
                 "build_time": bool(v.get("build_time"))}
                for v in current if v["key"] not in variables
            ]
            for k, val in variables.items():
                merged.append({"key": k, "value": val, "is_secret": secret, "build_time": build_time})
            await client.put_env(project_id, merged)
            added = [k for k in variables if k not in by_key]
            changed = [k for k in variables if k in by_key]
            parts = []
            if added:
                parts.append("added " + ", ".join(added))
            if changed:
                parts.append("updated " + ", ".join(changed))
            kind = "secret " if secret else ""
            return (f"Project {project_id}: {kind}variables {'; '.join(parts)}. Values are not echoed.\n"
                    f"Apply them with apply_env_changes(project_id={project_id}"
                    + (", rebuild=true" if build_time else "") + ").")
        return await run(call)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def unset_env(project_id: int, keys: list[str], confirm: bool = False) -> str:
        """Remove environment variables. The first call only returns a preview; call again
        with confirm=true once the user agrees. Then call apply_env_changes."""
        async def call(client: QedaClient) -> str:
            current = await client.list_env(project_id)
            present = [k for k in keys if any(v["key"] == k for v in current)]
            missing = [k for k in keys if k not in present]
            if not present:
                return f"None of these variables exist in project {project_id}: {', '.join(keys)}."
            if not confirm:
                return (f"Preview: this will remove {', '.join(present)} from project {project_id}"
                        + (f" ({', '.join(missing)} not found)" if missing else "")
                        + ". Nothing was done.\nAsk the user; if they agree, call unset_env again with confirm=true.")
            kept = [{"key": v["key"], "value": v.get("value", ""), "is_secret": bool(v.get("is_secret")),
                     "build_time": bool(v.get("build_time"))} for v in current if v["key"] not in present]
            await client.put_env(project_id, kept)
            return (f"Removed {', '.join(present)} from project {project_id}. "
                    f"Apply with apply_env_changes(project_id={project_id}).")
        return await run(call)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def apply_env_changes(project_id: int, rebuild: bool = False, confirm: bool = False) -> str:
        """Restart the service with its current variables (about a second, no rebuild).
        rebuild=true rebuilds the image instead: needed when a build-time variable changed.
        The first call only returns a preview; call again with confirm=true once the user agrees."""
        what = "rebuild and redeploy" if rebuild else "restart"

        async def call(client: QedaClient) -> str:
            if not confirm:
                return (f"Preview: this will {what} project {project_id} with its current variables. Nothing was done.\n"
                        "Ask the user; if they agree, call apply_env_changes again with confirm=true.")
            d = await client.restart_with_config(project_id, rebuild)
            dep = d.get("id") or d.get("deployment_id")
            return (f"Project {project_id}: {what} started" + (f" (deployment {dep})" if dep else "") + ". "
                    f"Check it with get_deployment(project_id={project_id}).")
        return await run(call)

    @mcp.tool(annotations=WRITE)
    async def add_database(project_id: int, kind: str) -> str:
        """Attach a database or service to a project: postgres, mysql, mongodb, redis,
        rabbitmq or s3. Its connection variables (e.g. DATABASE_URL) are injected into
        the app. It is created on the next redeploy and billed per hour from the wallet."""
        kind = kind.strip().lower()
        if kind not in DATABASE_KINDS:
            return f"Error: unknown kind {kind!r}. Choose one of: {', '.join(DATABASE_KINDS)}."

        async def call(client: QedaClient) -> str:
            await client.add_companion(project_id, kind)
            return (f"{DATABASE_KINDS[kind]} added to project {project_id}. It is created on the next redeploy: "
                    f"redeploy(project_id={project_id}) after the user agrees. "
                    "Its connection variables are injected automatically (see list_env afterwards).")
        return await run(call)

    # ── Step B: history, domains, usage, templates, deletion ───────────────────

    @mcp.tool(annotations=READ)
    async def list_deployments(project_id: int, limit: int = 10) -> str:
        """Deployment history of a project, newest first: id, status, commit, trigger and
        date. To roll back, pass an id to redeploy with rebuild_from_branch=false."""
        limit = max(1, min(limit, 50))

        async def call(client: QedaClient) -> str:
            deps = await client.list_deployments(project_id, limit=limit)
            if not deps:
                return f"Project {project_id} has no deployment yet."
            out = [f"{len(deps)} deployment(s) of project {project_id}, newest first:"]
            for d in deps:
                sha = (d.get("commit_sha") or "")[:7]
                parts = [str(d.get("id")), str(d.get("status"))]
                if d.get("branch"):
                    parts.append(f"{d['branch']}{' @ ' + sha if sha else ''}")
                if d.get("trigger"):
                    parts.append(f"trigger {d['trigger']}")
                if d.get("created_at"):
                    parts.append(str(d["created_at"])[:16].replace("T", " "))
                out.append("- " + " · ".join(parts))
            out.append(f"Roll back with redeploy(project_id={project_id}, deployment_id=<id>, rebuild_from_branch=false).")
            return "\n".join(out)
        return await run(call)

    @mcp.tool(annotations=READ)
    async def get_domains(project_id: int) -> str:
        """The project's web addresses: its generated domain and its custom domains, with,
        for each custom domain, whether DNS is verified and the records still to create."""
        async def call(client: QedaClient) -> str:
            return _format_networking(project_id, await client.get_networking(project_id))
        return await run(call)

    @mcp.tool(annotations=WRITE)
    async def add_domain(project_id: int, domain: str) -> str:
        """Attach a custom domain (e.g. www.example.com) to a project. Returns the DNS
        record(s) the user must create at their registrar; then call verify_domain.
        HTTPS certificates are issued automatically once DNS is verified."""
        domain = domain.strip().lower().rstrip(".")
        if not DOMAIN_NAME.match(domain):
            return f"Error: {domain!r} is not a valid domain name (e.g. www.example.com)."

        async def call(client: QedaClient) -> str:
            net = await client.add_domain(project_id, domain)
            return f"{domain} attached to project {project_id}.\n" + _format_networking(project_id, net, only=domain)
        return await run(call)

    @mcp.tool(annotations=WRITE)
    async def verify_domain(project_id: int, domain: str) -> str:
        """Check a custom domain's DNS again, after the user created the record(s).
        DNS changes can take a few minutes to an hour to propagate."""
        domain = domain.strip().lower().rstrip(".")

        async def call(client: QedaClient) -> str:
            return _format_networking(project_id, await client.verify_domain(project_id, domain), only=domain)
        return await run(call)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def remove_domain(project_id: int, domain: str, confirm: bool = False) -> str:
        """Detach a custom domain: it stops serving the app. The first call only returns a
        preview; call again with confirm=true once the user agrees."""
        domain = domain.strip().lower().rstrip(".")

        async def call(client: QedaClient) -> str:
            net = await client.get_networking(project_id)
            if domain not in (net.get("custom_domains") or []):
                return f"{domain} is not attached to project {project_id}."
            if not confirm:
                return (f"Preview: {domain} will stop serving project {project_id}. Nothing was done.\n"
                        "Ask the user; if they agree, call remove_domain again with confirm=true.")
            await client.remove_domain(project_id, domain)
            return f"{domain} removed from project {project_id}. The user can delete its DNS record."
        return await run(call)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def set_subdomain(project_id: int, subdomain: str, confirm: bool = False) -> str:
        """Rename the project's generated address (the part before the platform domain).
        The old address stops working. The first call only returns a preview; call again
        with confirm=true once the user agrees."""
        slug = subdomain.strip().lower()
        if not SUBDOMAIN.match(slug):
            return "Error: 3 to 63 lowercase letters, digits or hyphens, not starting or ending with a hyphen."

        async def call(client: QedaClient) -> str:
            net = await client.get_networking(project_id)
            current = net.get("domain") or "?"
            if not confirm:
                return (f"Preview: project {project_id} will move from {current} to {slug}.<platform domain>; "
                        f"{current} will stop working. Nothing was done.\n"
                        "Ask the user; if they agree, call set_subdomain again with confirm=true.")
            new = await client.set_subdomain(project_id, slug)
            return f"Project {project_id} now answers at https://{new.get('domain')} (was {current})."
        return await run(call)

    @mcp.tool(annotations=READ)
    async def get_usage(project_id: int, hours: int = 24) -> str:
        """CPU and memory the project's app actually used: live sample, then hourly averages
        and peaks (up to 14 days). Billing is based on the allocated size, not on this:
        use get_wallet for costs."""
        hours = max(1, min(hours, 24 * 14))

        async def call(client: QedaClient) -> str:
            return _format_usage(project_id, await client.usage_history(project_id, hours))
        return await run(call)

    @mcp.tool(annotations=READ)
    async def list_templates() -> str:
        """Ready-made apps that deploy in seconds without a build (e.g. a CMS or a starter),
        with the services they bring. Deploy one with deploy_template."""
        async def call(client: QedaClient) -> str:
            tpls = await client.list_templates()
            if not tpls:
                return "No template is available right now."
            out = [f"{len(tpls)} template(s):"]
            for t in tpls:
                extra = f" · with {', '.join(t['companions'])}" if t.get("companions") else ""
                out.append(f"- {t.get('code')}: {t.get('name')} ({t.get('runtime')}){extra}. {t.get('description', '')}".rstrip())
            out.append("Deploy into an empty project: create_project, then deploy_template(project_id, template=<code>).")
            return "\n".join(out)
        return await run(call)

    @mcp.tool(annotations=WRITE)
    async def deploy_template(project_id: int, template: str) -> str:
        """Deploy a template (see list_templates) into an empty project. No build: it is
        live in seconds, with its databases. Running services are paid from the wallet."""
        code = template.strip().lower()
        if not code:
            return "Error: give a template code from list_templates."

        async def call(client: QedaClient) -> str:
            d = await client.deploy_template(project_id, code)
            return (f"Template {code} is deploying in project {project_id}: deployment {d.get('id')}, {d.get('status')}.\n"
                    f"Check it with get_deployment(project_id={project_id}).")
        return await run(call)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def delete_project(project_id: int, confirm_name: str | None = None) -> str:
        """Delete a project for good: its app, databases and their data, variables and
        history. Cannot be undone. The first call only returns a preview with the project's
        name; to delete, call again with confirm_name set to that exact name, once the user
        has agreed. Only the project's owner can delete it."""
        async def call(client: QedaClient) -> str:
            projects = await client.list_projects()
            p = next((x for x in projects if int(x.get("id", -1)) == project_id), None)
            if p is None:
                return f"Project {project_id} not found among the user's projects."
            name = str(p.get("name"))
            if confirm_name is None:
                return (f"Preview: this will permanently delete project {project_id} \"{name}\": its app, its "
                        "databases and their data, its variables and its history. It cannot be undone. Nothing was done.\n"
                        f"Ask the user; if they agree, call delete_project again with confirm_name=\"{name}\".")
            if confirm_name != name:
                return f"Error: confirm_name does not match the project's name (\"{name}\"). Nothing was deleted."
            await client.delete_project(project_id)
            return f"Project {project_id} \"{name}\" was deleted."
        return await run(call)

    # ── Documentation ───────────────────────────────────────────────────────
    docs_client = docs or DocsClient()

    @mcp.tool(annotations=READ)
    async def search_docs(query: str, limit: int = 5) -> str:
        """Search Qeda's public documentation and guides (English and French): how to
        deploy, custom domains, variables, databases, the wallet and Mobile Money,
        pricing, comparisons. Returns titles, links and summaries; open one with read_doc."""
        try:
            entries = await docs_client.entries()
        except Exception as exc:  # noqa: BLE001 — network or HTTP error, said plainly
            return f"Error: the documentation index could not be loaded ({type(exc).__name__})."
        found = search_entries(entries, query, max(1, min(limit, 10)))
        if not found:
            return (f"Nothing in Qeda's documentation matches {query!r}. Try other words, "
                    "or read_doc(url=\"https://docs.qeda.io/\") for the full index.")
        out = [f"{len(found)} result(s) for {query!r}:"]
        for e in found:
            out.append(f"- {e.title} ({e.section}): {e.url}" + (f"\n  {e.description}" if e.description else ""))
        out.append("Open one with read_doc(url=...).")
        return "\n".join(out)

    @mcp.tool(annotations=READ)
    async def read_doc(url: str) -> str:
        """Read a page of Qeda's documentation or website as text (qeda.io and
        docs.qeda.io only), with the links it contains to other Qeda pages."""
        if not doc_url_allowed(url):
            return "Error: only https pages on qeda.io or docs.qeda.io can be read. Use search_docs to find one."
        try:
            title, text, links = await docs_client.read(url)
        except Exception as exc:  # noqa: BLE001
            return f"Error: the page could not be read ({exc if isinstance(exc, ValueError) else type(exc).__name__})."
        cut = len(text) > 12_000
        out = [f"{title or url}", url, "", text[:12_000] + ("\n[…page cut]" if cut else "")]
        if links:
            out += ["", "Links on this page:"] + [f"- {t}: {u}" for t, u in links]
        return "\n".join(out)

    return mcp


def _format_networking(project_id: int, net: dict[str, Any], only: str | None = None) -> str:
    out = []
    if only is None:
        out.append(f"Project {project_id} answers at https://{net.get('domain')}"
                   + (f" (port {net['port']})" if net.get("port") else "") + ".")
    checks = net.get("domain_checks") or {}
    domains = [only] if only else list(net.get("custom_domains") or [])
    if not domains:
        out.append("No custom domain. Attach one with add_domain.")
    for d in domains:
        c = checks.get(d) or {}
        if c.get("verified"):
            out.append(f"- {d}: DNS verified, served over HTTPS.")
            continue
        out.append(f"- {d}: not verified yet." + (f" {c['message']}" if c.get("message") else ""))
        if c.get("found"):
            out.append(f"  DNS currently returns: {c['found']}")
        for r in c.get("records") or []:
            out.append(f"  Create: {r.get('type')} record, name {r.get('name')}, value {r.get('value')}"
                       + (f" ({r['note']})" if r.get("note") else ""))
    if any(not (checks.get(d) or {}).get("verified") for d in domains):
        out.append(f"Once the record exists, call verify_domain(project_id={project_id}, domain=…).")
    return "\n".join(out)


def _format_usage(project_id: int, u: dict[str, Any]) -> str:
    out = [f"Usage of project {project_id} over the last {u.get('hours')} h (not a bill):"]
    live = u.get("live")
    if live:
        out.append(f"Now: {live.get('cpu_m')} millicores CPU, {live.get('mem_mib')} MiB memory, "
                   f"{live.get('pods')} instance(s) (sampled {str(live.get('sampled_at'))[:16].replace('T', ' ')}).")
    else:
        out.append("Now: no live sample (the app may be stopped or just deployed).")
    points = u.get("points") or []
    if not points:
        out.append("No hourly data yet.")
        return "\n".join(out)
    cpu = [float(p.get("avg_cpu_m") or 0) for p in points]
    mem = [float(p.get("avg_mem_mib") or 0) for p in points]
    out.append(f"Hourly average: CPU {sum(cpu) / len(cpu):.0f} m (peak {max(cpu):.0f} m), "
               f"memory {sum(mem) / len(mem):.0f} MiB (peak {max(mem):.0f} MiB), over {len(points)} hour(s).")
    out.append("Last hours:")
    for p in points[-12:]:
        out.append(f"- {str(p.get('bucket'))[:16].replace('T', ' ')}: {p.get('avg_cpu_m')} m, {p.get('avg_mem_mib')} MiB")
    return "\n".join(out)


def _error_signature(message: str) -> str:
    """Same error, different numbers/ids/timestamps → same group."""
    sig = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", message.lower())
    sig = re.sub(r"\d+", "<n>", sig)
    sig = re.sub(r"\s+", " ", sig).strip()
    return sig[:200]


def _money(cents: Any, currency: str) -> str:
    """Wallet amounts are minor units (x100) of the wallet currency."""
    try:
        value = int(cents) / 100
    except (TypeError, ValueError):
        return "unknown"
    return f"{value:,.0f} {currency}".replace(",", " ")


def _format_estimate(e: dict[str, Any]) -> str:
    cur = e.get("currency") or ""
    dbs = e.get("databases") or 0
    lines = [
        f"An app with {e.get('cpu_millicores')} millicores CPU and {e.get('memory_mb')} MB memory"
        + (f" plus {dbs} database(s)" if dbs else "") + f" costs about {_money(e.get('monthly_cents'), cur)} per month",
        f"(about {_money(e.get('daily_cents'), cur)} per day), paid by the hour from the prepaid wallet while it runs.",
    ]
    if dbs:
        lines.append(f"App {_money(e.get('app_monthly_cents'), cur)} + databases {_money(e.get('databases_monthly_cents'), cur)} per month.")
    c = e.get("connection")
    if c:
        if not c.get("spend_allowed"):
            lines.append("This connection may NOT add costs (no spend right): it can operate existing services, "
                         "not create new ones, add databases or grow them. The account owner can allow it in "
                         "Settings → MCP Server.")
        else:
            lines.append(f"This connection may add up to {_money(c.get('daily_cap_cents'), cur)} of monthly costs per 24 hours; "
                         f"{_money(c.get('remaining_cents'), cur)} left now.")
    return "\n".join(lines)


def _format_topup(t: dict[str, Any]) -> str:
    cur = t.get("currency") or ""
    lines = [
        f"Payment link for a top-up of {_money(t.get('amount_cents'), cur)}: {t.get('payment_url')}",
        "Give this link to the user: they pay with Mobile Money and confirm on their phone. "
        "Nothing has been paid yet; the wallet is credited once the payment is confirmed "
        "(check get_wallet).",
        f"Order: {t.get('order_id')}.",
    ]
    s = t.get("spending") or {}
    if s.get("remaining_cents") is not None:
        lines.append(f"This connection can still request or add {_money(s.get('remaining_cents'), cur)} in the next 24 hours.")
    return "\n".join(lines)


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

    base_url = os.environ.get("QEDA_API_URL", DEFAULT_API_URL)
    if args.transport == "streamable-http":
        # Hosted: no token of our own; each request is authenticated (hosted.py).
        from .hosted import build_hosted_server

        public_url = os.environ.get("QEDA_PUBLIC_URL", "")
        if not public_url:
            raise SystemExit("QEDA_PUBLIC_URL is not set: the MCP endpoint as clients reach it, "
                             "e.g. https://mcp.qeda.io/mcp.")
        server = build_hosted_server(
            base_url, public_url, os.environ.get("QEDA_AUTH_ISSUER", base_url),
            host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8000")),
        )
        server.run(transport="streamable-http")
        return

    token = os.environ.get("QEDA_API_TOKEN", "")
    if not token:  # fail fast, before the agent connects
        raise SystemExit("QEDA_API_TOKEN is not set. Create a token in the Qeda dashboard and pass it to the server.")
    server = create_server(lambda: QedaClient(token, base_url))
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
