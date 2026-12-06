import asyncio
import json
import socket
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from jsonschema import Draft202012Validator
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import Tool
from starlette.requests import Request
from starlette.responses import Response

from master_kassa.mcp.fake import FakeYooKassaMCP

from .support import Journal, WAIT

ROOT = Path(__file__).resolve().parents[2]
WRITE_TOOLS = {"create_payment", "create_invoice", "create_refund"}
DATE_FIELDS = {"status", "created_at_gte", "created_at_lte"}
LIST_FIELDS = DATE_FIELDS | {"next_cursor"}


def read_schema(fields, required=()):
    return {"type": "object", "properties": {
        field: {"type": "integer", "minimum": 1} if field == "limit" else {"type": "string"}
        for field in sorted(fields)
    }, "required": list(required), "additionalProperties": False}


def tools():
    contract = json.loads((ROOT / "docs/mcp_write_contract.json").read_text(encoding="utf-8"))
    schemas = [Tool(name=row["name"], inputSchema={**row["inputSchema"], "$defs": contract["$defs"]})
               for row in contract["tools"]]
    schemas += [Tool(name=name, inputSchema=read_schema({"id"}, ("id",)))
                for name in ("get_payment", "get_invoice", "get_refund")]
    for name, fields in {
        "get_payments_list": LIST_FIELDS | {"payment_method", "limit"},
        "get_refunds_list": LIST_FIELDS | {"payment_id", "limit"},
        "get_receipts": DATE_FIELDS | {"payment_id", "refund_id", "cursor", "limit"},
    }.items():
        schemas.append(Tool(name=name, inputSchema=read_schema(fields)))
    return schemas


@dataclass
class ToolCall:
    name: str
    arguments: dict
    result: dict | None = None


class MCP:
    def __init__(self, token):
        self.token = token
        self.state = FakeYooKassaMCP()
        self.calls = Journal[ToolCall]()
        self.protocol = Journal[str]()
        self.errors = []
        self.before_execution = 0
        self.drop_next = set()
        self.pages = {}
        server = Server("master-kassa-e2e")
        catalog = tools()
        self.schemas = {tool.name: Draft202012Validator(tool.inputSchema) for tool in catalog}

        @server.list_tools()
        async def list_tools():
            return catalog

        @server.call_tool(validate_input=False)
        async def call_tool(name, arguments):
            call = ToolCall(name, deepcopy(arguments))
            try:
                if name not in self.schemas or not self.schemas[name].is_valid(arguments):
                    self.errors.append(f"Invalid MCP arguments for {name}")
                    raise ValueError("Invalid tool arguments")
                if name in self.pages:
                    page = self.pages[name]
                    call.result = deepcopy(page(arguments) if callable(page) else page)
                else:
                    call.result = await self.state.request(name, arguments)
                    if name in WRITE_TOOLS:
                        row = getattr(self.state, name.removeprefix("create_") + "s")[call.result["id"]]
                        row["created_at"] = call.result["created_at"] = datetime.now(UTC).isoformat()
                return call.result
            finally:
                self.calls.append(call)

        self.manager = StreamableHTTPSessionManager(server, stateless=True, json_response=True)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            async with self.manager.run():
                await receive()
                await send({"type": "lifespan.startup.complete"})
                await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        request = Request(scope, receive)
        if request.url.path != "/mcp" or request.headers.get("authorization") != f"Bearer {self.token}":
            self.errors.append("MCP endpoint or Bearer token rejected")
            await Response(status_code=401)(scope, receive, send)
            return
        if request.method != "POST":
            await self.manager.handle_request(scope, receive, send)
            return
        body = await request.body()
        payload = json.loads(body)
        method = payload.get("method")
        self.protocol.append(method)
        if method == "initialize" and self.before_execution:
            self.before_execution -= 1
            self.protocol.append("initialize_rejected")
            await Response(status_code=503)(scope, receive, send)
            return
        name = payload.get("params", {}).get("name") if method == "tools/call" else None
        if name and name not in self.schemas:
            self.errors.append(f"Unknown MCP tool {name}")
        lost = name in self.drop_next
        if lost:
            self.drop_next.remove(name)
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body}

        async def capture(event):
            if lost:
                if event["type"] == "http.response.start":
                    self.protocol.append(f"response_lost:{name}")
                    await Response(status_code=503)(scope, receive, send)
            else:
                await send(event)

        await self.manager.handle_request(scope, replay, capture)

    async def wait_call(self, name, *, after=0, where=lambda arguments: True, timeout=WAIT):
        return await self.calls.wait(
            lambda call: call.name == name and where(call.arguments),
            after=after, timeout=timeout, label=f"MCP {name}",
        )

    @property
    def writes(self):
        return [call for call in self.calls.entries if call.name in WRITE_TOOLS]

    def pay(self, identifier, *, save_card=False):
        payment_id = self.state.pay(identifier, save_card=save_card)
        payment = self.state.payments[payment_id]
        payment.setdefault("created_at", datetime.now(UTC).isoformat())
        payment.setdefault("captured_at", datetime.now(UTC).isoformat())
        return payment_id

    def cancel(self, identifier):
        self.state.cancel(identifier)

    def expire_invoice(self, identifier):
        self.state.invoices[identifier]["expires_at"] = "2000-01-01T00:00:00+00:00"

    def add_external_refund(self, payment_id, amount):
        identifier = f"external-refund-{len(self.state.refunds) + 1}"
        self.state.refunds[identifier] = {
            "id": identifier, "payment_id": payment_id, "status": "succeeded",
            "amount": {"value": amount, "currency": "RUB"}, "created_at": datetime.now(UTC).isoformat(),
        }
        return identifier


@asynccontextmanager
async def serve_mcp(mcp):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.setblocking(False)
        _, port = listener.getsockname()
        server = uvicorn.Server(uvicorn.Config(
            mcp, log_config=None, access_log=False, lifespan="on", timeout_graceful_shutdown=2,
        ))
        # Avoid installing signal handlers in the pytest process.
        server.capture_signals = nullcontext
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("MCP HTTP server could not start")
                    await asyncio.sleep(0)
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)
