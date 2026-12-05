import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from master_kassa.mcp.real import YooKassaMCP
from master_kassa.mcp.types import MCPError


async def test_transport_retries_reads_but_never_reissues_writes(monkeypatch):
    client = YooKassaMCP(SecretStr(uuid4().hex), read_attempts=2)
    calls = []

    async def call(tool, args, **kwargs):
        calls.append(tool)
        if calls.count(tool) == 1:
            raise OSError("network")
        return SimpleNamespace(isError=False, structuredContent={"status": "succeeded"}, content=[])

    @asynccontextmanager
    async def ready():
        yield SimpleNamespace(call_tool=call)

    monkeypatch.setattr(client, "_session", ready)
    assert await client.request("get_payment", {"id": "test"}) == {"status": "succeeded"}
    with pytest.raises(MCPError, match="unavailable") as error:
        await client.request("create_payment", {})
    assert type(error.value) is MCPError
    assert calls == ["get_payment", "get_payment", "create_payment"]


async def test_falls_back_to_sse_on_failed_initialization(monkeypatch):
    import master_kassa.mcp.real as module

    token = SecretStr(uuid4().hex)
    client = YooKassaMCP(token)
    visited = []

    @asynccontextmanager
    async def http(*args, **kwargs):
        visited.append("http")
        yield "http", None, None

    @asynccontextmanager
    async def sse(*args, **kwargs):
        visited.append("sse")
        assert kwargs["headers"]["Authorization"] == f"Bearer {token.get_secret_value()}"
        yield "sse", None

    class Session:
        def __init__(self, mode, *_args, **_kwargs):
            self.mode = mode

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def initialize(self):
            if self.mode == "http":
                raise OSError("not supported")

        async def call_tool(self, *args, **kwargs):
            payload = json.dumps({"echo": token.get_secret_value()})
            return SimpleNamespace(isError=False, structuredContent=None, content=[
                SimpleNamespace(type="text", text=payload),
            ])

    monkeypatch.setattr(module, "streamable_http_client", http)
    monkeypatch.setattr(module, "sse_client", sse)
    monkeypatch.setattr(module, "ClientSession", Session)
    assert await client.request("get_payment", {"id": "test"}) == {"echo": "[redacted]"}
    assert visited == ["http", "sse"]
    assert await client.request("get_payment", {"id": "test"}) == {"echo": "[redacted]"}
    assert visited == ["http", "sse", "sse"]


async def test_tool_discovery_paginates_and_redacts_values(monkeypatch):
    token = SecretStr(uuid4().hex)
    client = YooKassaMCP(token)
    seen = []

    async def page(cursor):
        seen.append(cursor)
        tool = SimpleNamespace(model_dump=lambda **kwargs: {"name": token.get_secret_value() if cursor else "get_payment"})
        return SimpleNamespace(tools=[tool], nextCursor=None if cursor else "first")

    @asynccontextmanager
    async def ready():
        yield SimpleNamespace(list_tools=page)

    monkeypatch.setattr(client, "_session", ready)
    assert await client.list_tools() == {"tools": [{"name": "get_payment"}, {"name": "[redacted]"}]}
    assert seen == [None, "first"]


class EventStream(httpx.AsyncByteStream):
    def __init__(self, queue):
        self.queue = queue

    async def __aiter__(self):
        yield b"event: endpoint\ndata: /messages\n\n"
        while True:
            response = await self.queue.get()
            yield f"event: message\ndata: {json.dumps(response)}\n\n".encode()


def rpc_response(request):
    if request["method"] == "initialize":
        payload = {"protocolVersion": "2025-03-26", "capabilities": {},
                   "serverInfo": {"name": "tests", "version": "1.0"}}
    elif request["method"] == "tools/list":
        payload = {"tools": [{"name": "get_payment", "inputSchema": {"type": "object"}}]}
    else:
        payload = {"content": [], "structuredContent": {"status": "succeeded"}}
    return {"jsonrpc": "2.0", "id": request["id"], "result": payload}


def configured_sdk(client, monkeypatch, handle):
    transport = httpx.MockTransport(handle)

    def factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(transport=transport, headers=headers, timeout=timeout, auth=auth)

    monkeypatch.setattr(client, "_sse_http", factory)


async def test_real_sdk_falls_back_to_sse_after_streamable_http_405(monkeypatch):
    client = YooKassaMCP(SecretStr(uuid4().hex), timeout=1, read_attempts=1)
    requests = []
    events = asyncio.Queue()

    async def handle(request):
        requests.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=EventStream(events))
        if request.url.path == "/hackathon":
            return httpx.Response(405)
        payload = json.loads(request.content)
        if "id" in payload:
            events.put_nowait(rpc_response(payload))
        return httpx.Response(202)

    configured_sdk(client, monkeypatch, handle)
    assert await client.request("get_payment", {"id": "test"}) == {"status": "succeeded"}
    assert requests[:2] == [("POST", "/hackathon"), ("GET", "/hackathon")]
    assert requests.count(("POST", "/messages")) == 4


async def test_real_sdk_does_not_try_sse_after_money_tool_is_sent(monkeypatch):
    client = YooKassaMCP(SecretStr(uuid4().hex), timeout=1, read_attempts=3)
    requests = []

    async def handle(request):
        assert request.method == "POST"
        payload = json.loads(request.content)
        requests.append(payload["method"])
        if payload["method"] == "initialize":
            return httpx.Response(200, json=rpc_response(payload))
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(500)

    configured_sdk(client, monkeypatch, handle)
    with pytest.raises(MCPError, match="unavailable"):
        await client.request("create_payment", {})
    assert requests == ["initialize", "notifications/initialized", "tools/call"]
