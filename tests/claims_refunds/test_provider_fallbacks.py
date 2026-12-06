import asyncio
import json
from datetime import date
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from master_kassa.db.models import Approval, Notification
from master_kassa.domain.estimate import estimate
from master_kassa.llm import client
from master_kassa.llm.client import ChatCompletions
from master_kassa.llm.extra_work import ExplanationWriter, ReplyClassifier
from master_kassa.llm.investigation import Investigation
from master_kassa.llm.owner_agent import NO_DATA, OwnerAgent, OwnerChatAdapter
from master_kassa.llm.parser import EstimateParseError, EstimateParser

from .conftest import CLIENT, action


def mock_chat(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(client, "openai_http_client", lambda proxy: httpx.AsyncClient(transport=transport))
    return ChatCompletions(SecretStr("test"), "https://provider.invalid/v1", "test-model")


@pytest.mark.parametrize("body", [
    502,
    "<html>Bad upstream</html>",
    {"choices": [{"message": None}]},
    {"choices": [{"message": {"content": {"malformed": True}}}]},
    {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "broken", "type": "function", "function": None},
    ]}}]},
    {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "broken", "type": "function", "function": {"name": "get_order", "arguments": []}},
    ]}}]},
    {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "broken", "type": "function", "function": {"name": "get_order", "arguments": "broken-json"}},
    ]}}]},
])
async def test_malformed_transport_response_uses_normal_fallbacks(setup, core_catalog, monkeypatch, body):
    def reply(_):
        if body == 502:
            return httpx.Response(502, json={"error": {"message": "Unavailable"}})
        if isinstance(body, str):
            return httpx.Response(200, text=body, headers={"content-type": "text/html"})
        return httpx.Response(200, json=body)

    chat = mock_chat(monkeypatch, reply)
    try:
        with pytest.raises(EstimateParseError, match="введите коды"):
            await EstimateParser(chat).parse("масло 4,5 л", core_catalog)
        lines = {1: estimate(core_catalog, [("PUMP", Decimal(1))])[0]}
        assert await ReplyClassifier(chat).classify("не уверен", lines) is None
        assert await ExplanationWriter(chat).write("течь", lines, Decimal(4900), Decimal(0)) is None
        setup.claims.investigator = Investigation(chat)
        claim_id = await setup.claims.submit(setup.order.id, action(CLIENT, 80, "Снова стучит после ремонта."))
        async with setup.sessions() as session:
            claim = await session.get(Approval, claim_id)
            assert claim.details["state"] == "review"
            notice = await session.scalar(select(Notification).where(Notification.kind == "claim_proposal"))
            assert notice.data["state"] == "review"
        tools = type("Tools", (), {"schema": lambda self: [{"type": "function", "function": {"name": "revenue"}}]})()
        assert await OwnerAgent(OwnerChatAdapter(chat)).answer("Выручка", date(2026, 12, 6), tools) == NO_DATA
    finally:
        await chat.close()


async def test_all_request_modes_send_limits_and_json_fallback_shares_deadline(monkeypatch):
    requests = []

    def reply(request):
        data = json.loads(request.content)
        requests.append((data, request.extensions["timeout"]))
        if data.get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(400, json={"error": {"param": "response_format", "message": "Unsupported"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    chat = mock_chat(monkeypatch, reply)
    try:
        assert await chat.complete("select", "input", {}) == "{}"
        await chat.tool_turn([], [])
        assert len(requests) == 3
        assert all(data.get("max_tokens", 0) > 0 for data, _ in requests)
        assert requests[0][0]["max_tokens"] == requests[1][0]["max_tokens"]
        assert all(all(0 < value <= 35 for value in timeout.values()) for _, timeout in requests)
    finally:
        await chat.close()

    monkeypatch.setattr(client, "REQUEST_DEADLINE", 0.05, raising=False)

    async def slow_fallback(request):
        await asyncio.sleep(0.03)
        return reply(request)

    chat = mock_chat(monkeypatch, slow_fallback)
    try:
        with pytest.raises(ValueError):
            await chat.complete("select", "input", {})
    finally:
        await chat.close()
