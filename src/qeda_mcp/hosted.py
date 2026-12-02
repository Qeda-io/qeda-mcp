"""Hosted mode: the server behind https://mcp.qeda.io/mcp (streamable HTTP).

Locally, the server runs with one `qeda_` token from the environment (stdio).
Hosted, every request carries its own credential, so one server serves every
Qeda user:

- An MCP client (Claude, Cursor, ChatGPT…) gets an OAuth access token
  (`qoat_…`) from Qeda's authorization server (qeda-backend app/oauth.py),
  which it finds through /.well-known/oauth-protected-resource/mcp.
- A client that can only send a fixed header may send a `qeda_` API token.

Verification asks the Qeda API who the token belongs to (GET /users/me). The
API is the one that knows: it refuses expired and revoked tokens, OAuth
tokens issued for another resource, and applies the connection's scopes and
GitHub access on every call. A successful check is cached for a minute, so
a revocation takes effect within 60 seconds on the MCP side and immediately
on every API call.

The MCP server is a thin front for the Qeda API, run by the same operator
under the same authorization server: each tool call is made with the
caller's own token, never with a credential of the server's.
"""
from __future__ import annotations

import hashlib
import time
from typing import Any

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from .api import QedaClient

TOKEN_PREFIXES = ("qoat_", "qeda_")
CACHE_SECONDS = 60
CACHE_MAX = 10_000


class QedaTokenVerifier(TokenVerifier):
    """Accepts a bearer if the Qeda API accepts it."""

    def __init__(self, api_url: str, resource: str, transport: httpx.AsyncBaseTransport | None = None,
                 cache_seconds: float = CACHE_SECONDS) -> None:
        self._api_url = api_url.rstrip("/")
        self._resource = resource
        self._transport = transport
        self._ttl = cache_seconds
        self._cache: dict[str, tuple[float, AccessToken]] = {}

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token.startswith(TOKEN_PREFIXES) or len(token) > 200:
            return None
        key = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
        try:
            async with httpx.AsyncClient(base_url=self._api_url, timeout=10.0, transport=self._transport) as http:
                r = await http.get("/users/me", headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError:
            return None   # the API is unreachable: refuse rather than guess
        if r.status_code != 200:
            self._cache.pop(key, None)
            return None
        user: dict[str, Any] = r.json()
        access = AccessToken(
            token=token,
            client_id="oauth" if token.startswith("qoat_") else "api-token",
            scopes=[],   # the API enforces scopes on every call
            subject=str(user.get("id")),
            resource=self._resource,
        )
        if len(self._cache) >= CACHE_MAX:
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            if len(self._cache) >= CACHE_MAX:
                self._cache.clear()
        self._cache[key] = (now + self._ttl, access)
        return access


def caller_client_factory(api_url: str, transport: httpx.AsyncBaseTransport | None = None):
    """A QedaClient carrying the token of the request being served."""
    def factory() -> QedaClient:
        access = get_access_token()
        if access is None:   # cannot happen behind RequireAuthMiddleware
            raise RuntimeError("No authenticated caller.")
        return QedaClient(access.token, api_url, transport=transport)
    return factory


def build_hosted_server(api_url: str, public_url: str, issuer: str, *, host: str = "0.0.0.0", port: int = 8000,
                        transport: httpx.AsyncBaseTransport | None = None) -> FastMCP:
    """public_url = the MCP endpoint as clients reach it (https://mcp.qeda.io/mcp): it is the
    OAuth resource identifier. issuer = Qeda's authorization server (https://api.qeda.io)."""
    from .server import create_server

    mcp = create_server(
        caller_client_factory(api_url, transport),
        token_verifier=QedaTokenVerifier(api_url, public_url, transport=transport),
        auth=AuthSettings(issuer_url=issuer, resource_server_url=public_url,
                          # The API checks the token's resource itself (OAUTH_RESOURCES).
                          validate_token_resource=False),
        host=host,
        port=port,
        # No server-side session: any replica can serve any request.
        stateless_http=True,
        json_response=True,
        # Public, behind TLS and bearer auth: DNS-rebinding protection is for localhost servers.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(_: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    return mcp
