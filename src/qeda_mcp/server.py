"""Qeda MCP server — prototype.

Two tools for now: `list_projects` and `get_build_logs`. Enough for an agent to
answer "why did my deploy fail?" on its own. Authentication uses an existing
`qeda_` API token; OAuth comes later (see the MCP spec doc).
"""
from __future__ import annotations

import argparse
import os
from typing import Any

from mcp.server.fastmcp import FastMCP

from .api import DEFAULT_API_URL, QedaApiError, QedaClient

INSTRUCTIONS = (
    "Qeda Cloud is a deployment platform paid from a prepaid wallet (Mobile Money). "
    "Use list_projects to find a project id, then get_build_logs to see why a deployment failed: "
    "the lines that start with ✗ or contain ERROR usually name the cause."
)

# Keep answers small enough for an agent's context: the cause of a failed build
# is almost always in the last lines.
DEFAULT_MAX_LINES = 150
TERMINAL_STATUSES = {"running", "built", "failed", "cancelled"}


def create_server(client_factory) -> FastMCP:
    """`client_factory()` returns a QedaClient; injected so tests can mock the API."""
    mcp = FastMCP("qeda", instructions=INSTRUCTIONS)

    @mcp.tool()
    async def list_projects() -> str:
        """List the Qeda projects you can access, with their id, your role and their services."""
        client = client_factory()
        try:
            projects = await client.list_projects()
        except QedaApiError as exc:
            return f"Error: {exc}"
        finally:
            await client.aclose()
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

    @mcp.tool()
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
        client = client_factory()
        try:
            if deployment_id is None:
                latest = await client.list_deployments(project_id, limit=1)
                if not latest:
                    return f"Project {project_id} has no deployment yet."
                deployment_id = int(latest[0]["id"])
            deployment = await client.get_deployment(project_id, deployment_id)
            chunk = await client.get_deploy_logs(project_id, deployment_id, after_id=after_id)
        except QedaApiError as exc:
            return f"Error: {exc}"
        finally:
            await client.aclose()

        return _format_logs(deployment, chunk, after_id, max_lines)

    return mcp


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
    parser = argparse.ArgumentParser(description="Qeda MCP server (prototype)")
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
