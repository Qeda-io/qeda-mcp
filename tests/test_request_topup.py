"""request_topup: a payment link for the user, never a payment by the agent."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_tools import call, make_server

LINK = {"payment_url": "https://pay.example/ORDER-ABC", "order_id": "ORDER-ABC", "amount_cents": 500000,
        "currency": "XOF", "spending": {"used_24h_cents": 500000, "remaining_cents": 1350000}}


def api(status=200, body=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent/topup" and request.method == "POST":
            return httpx.Response(status, json=body if body is not None else LINK)
        return httpx.Response(404, json={"detail": "Not found"})
    return handler


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_sends_minor_units_and_hands_over_the_link():
    server, calls = make_server(api())
    text = await call(server, "request_topup", amount=5000)
    assert json.loads(calls[0].content) == {"amount": 500000}
    assert "https://pay.example/ORDER-ABC" in text and "5 000 XOF" in text
    assert "Nothing has been paid yet" in text and "13 500 XOF in the next 24 hours" in text


@pytest.mark.anyio
async def test_refuses_a_non_positive_amount_without_calling_the_api():
    server, calls = make_server(api())
    assert (await call(server, "request_topup", amount=0)).startswith("Error:")
    assert calls == []


@pytest.mark.anyio
async def test_a_cap_refusal_reaches_the_agent_word_for_word():
    server, _ = make_server(api(403, {"detail": "Daily spending cap reached for this connection: a top-up of 20 000 XOF…"}))
    text = await call(server, "request_topup", amount=20000)
    assert text.startswith("Error: Daily spending cap reached")
