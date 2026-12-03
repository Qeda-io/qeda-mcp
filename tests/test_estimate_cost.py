"""estimate_cost, and how spending refusals reach the agent."""
from __future__ import annotations

import httpx
import pytest

from tests.test_tools import call, make_server

EST = {"currency": "XOF", "country": "SN", "cpu_millicores": 500, "memory_mb": 512, "databases": 1,
       "app_monthly_cents": 277400, "databases_monthly_cents": 184690, "monthly_cents": 462090,
       "daily_cents": 15403, "hourly_cents": 633, "qcu_month_cents": 370000}


def api_with(connection):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/pricing/estimate":
            body = dict(EST)
            if connection is not None:
                body["connection"] = connection
            return httpx.Response(200, json=body)
        if request.url.path == "/projects/42/companions":
            return httpx.Response(403, json={"detail": "This connection may not add costs: adding a redis database "
                                                       "would cost about 1 847 XOF per month."})
        return httpx.Response(404, json={"detail": "Not found"})
    return handler


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_estimate_in_local_currency_with_the_query_sent():
    server, calls = make_server(api_with(None))
    text = await call(server, "estimate_cost", databases=1, memory_mb=512)
    assert calls[0].url.params["databases"] == "1" and calls[0].url.params["memory_mb"] == "512"
    assert "cpu_millicores" not in calls[0].url.params
    assert "costs about 4 621 XOF per month" in text and "about 154 XOF per day" in text
    assert "databases 1 847 XOF" in text


@pytest.mark.anyio
async def test_estimate_says_when_the_connection_cannot_spend():
    server, _ = make_server(api_with({"spend_allowed": False, "daily_cap_cents": 1850000, "remaining_cents": 1850000}))
    assert "may NOT add costs" in await call(server, "estimate_cost")


@pytest.mark.anyio
async def test_estimate_shows_what_is_left_today():
    server, _ = make_server(api_with({"spend_allowed": True, "daily_cap_cents": 1850000, "remaining_cents": 1572600}))
    assert "up to 18 500 XOF" in (text := await call(server, "estimate_cost")) and "15 726 XOF left now" in text


@pytest.mark.anyio
async def test_a_spending_refusal_reaches_the_agent_word_for_word():
    server, _ = make_server(api_with(None))
    text = await call(server, "add_database", project_id=42, kind="redis")
    assert text.startswith("Error: This connection may not add costs")
