"""search_docs and read_doc against a mocked qeda.io: no network."""
from __future__ import annotations

import httpx
import pytest

from qeda_mcp.api import QedaClient
from qeda_mcp.docs import DocsClient, parse_index, search
from qeda_mcp.server import create_server
from tests.test_tools import call

LLMS = """# Qeda

> Qeda is a cloud platform.

## Guides

- [Deploy FastAPI + PostgreSQL to Production](https://qeda.io/deploy-fastapi-postgres-qeda): DATABASE_URL injection, health check.
- [Mobile Money API Integration](https://qeda.io/mobile-money-api-integration): Paystack, Wave, M-PESA.

## Documentation

- [Billing & Wallet](https://docs.qeda.io/billing-wallet/prepaid-wallet): How the prepaid wallet works, adding credit, invoices.
- [Deploy your Infrastructure](https://docs.qeda.io/deploy-infrastructure/git-deploy): Git, Docker, Templates, custom domains, env vars.

## Français

- [API Wave en Node.js : intégration pas à pas](https://qeda.io/fr/api-wave-nodejs): Créer une session Wave Checkout, déployer en HTTPS.
"""
PAGE = """<html><head><title>Prepaid wallet — Qeda Docs</title><script>var x=1</script></head>
<body><nav><a href="/">Home</a></nav><main><h1>The prepaid wallet</h1>
<p>Top up with <b>Mobile Money</b>.</p><p>At zero, services stop &amp; data stays.</p>
<a href="/billing-wallet/invoices">Invoices</a> <a href="https://evil.example/x">Elsewhere</a></main></body></html>"""


def site(requests: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        url = str(request.url)
        if url == "https://qeda.io/llms.txt":
            return httpx.Response(200, text=LLMS)
        if url == "https://docs.qeda.io/billing-wallet/prepaid-wallet":
            return httpx.Response(200, html=PAGE)
        if url == "https://docs.qeda.io/moved":
            return httpx.Response(302, headers={"location": "https://evil.example/landing"})
        return httpx.Response(404, text="not found")
    return httpx.MockTransport(handler)


def make(requests):
    docs = DocsClient(transport=site(requests))
    api = httpx.MockTransport(lambda r: httpx.Response(404, json={"detail": "x"}))
    return create_server(lambda: QedaClient("qeda_x", "https://api.test", transport=api), docs=docs)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_parse_and_rank():
    entries = parse_index(LLMS)
    assert len(entries) == 5 and entries[0].section == "Guides"
    assert search(entries, "how do I deploy FastAPI")[0].title.startswith("Deploy FastAPI")
    assert search(entries, "wallet top up")[0].url.endswith("prepaid-wallet")
    assert search(entries, "intégration wave")[0].url.endswith("api-wave-nodejs")   # accents folded
    assert search(entries, "the and of") == []


@pytest.mark.anyio
async def test_search_docs_lists_links_and_caches_the_index():
    requests: list[httpx.Request] = []
    server = make(requests)
    text = await call(server, "search_docs", query="custom domains")
    assert "Deploy your Infrastructure (Documentation): https://docs.qeda.io/deploy-infrastructure/git-deploy" in text
    await call(server, "search_docs", query="wallet")
    assert len([r for r in requests if r.url.path == "/llms.txt"]) == 1


@pytest.mark.anyio
async def test_search_docs_says_when_nothing_matches():
    server = make([])
    assert "Nothing in Qeda's documentation matches" in await call(server, "search_docs", query="kubernetes operator")


@pytest.mark.anyio
async def test_read_doc_returns_text_and_qeda_links_only():
    server = make([])
    text = await call(server, "read_doc", url="https://docs.qeda.io/billing-wallet/prepaid-wallet")
    assert text.startswith("Prepaid wallet — Qeda Docs")
    assert "Top up with Mobile Money" in text and "services stop & data stays" in text
    assert "var x" not in text
    assert "- Invoices: https://docs.qeda.io/billing-wallet/invoices" in text and "evil.example" not in text


@pytest.mark.anyio
async def test_read_doc_refuses_other_sites_and_redirects_out():
    requests: list[httpx.Request] = []
    server = make(requests)
    assert (await call(server, "read_doc", url="https://evil.example/")).startswith("Error:")
    assert (await call(server, "read_doc", url="http://qeda.io/")).startswith("Error:")
    assert requests == []
    text = await call(server, "read_doc", url="https://docs.qeda.io/moved")
    assert text.startswith("Error:") and "redirected outside" in text
