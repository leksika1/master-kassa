import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta

import httpx
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr

from .types import MCPError, MCPNotSent, READ_TOOLS, ReadTool, WriteTool

ENDPOINT = "https://mcp.yookassa.ru/hackathon"


class YooKassaMCP:
    def __init__(self, token: SecretStr, timeout: float = 12, read_attempts: int = 3, *, endpoint: str | None = None):
        if not token.get_secret_value().strip():
            raise ValueError("YOOKASSA_MCP_TOKEN is required")
        self._token = token
        self.timeout = timeout
        self.read_attempts = read_attempts
        self.endpoint = endpoint
        self._preferred = "http"
        for name in ("mcp", "httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.CRITICAL + 1)

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[ClientSession]:
        headers = {"Authorization": f"Bearer {self._token.get_secret_value()}"}
        endpoint = self.endpoint or ENDPOINT
        transports = (self._preferred, "sse" if self._preferred == "http" else "http")
        for transport in transports:
            initialized = False
            try:
                async with AsyncExitStack() as stack:
                    async with asyncio.timeout(self.timeout):
                        if transport == "http":
                            http = await stack.enter_async_context(
                                self._sse_http(headers=headers, timeout=self.timeout)
                            )
                            reader, writer, _ = await stack.enter_async_context(
                                streamable_http_client(endpoint, http_client=http)
                            )
                        else:
                            reader, writer = await stack.enter_async_context(sse_client(
                                endpoint, headers=headers, timeout=self.timeout,
                                sse_read_timeout=self.timeout, httpx_client_factory=self._sse_http,
                            ))
                        session = await stack.enter_async_context(ClientSession(
                            reader, writer, read_timeout_seconds=timedelta(seconds=self.timeout)
                        ))
                        await session.initialize()
                    initialized = True
                    self._preferred = transport
                    yield session
                    return
            except Exception:
                if initialized:
                    raise
        raise MCPError("MCP transport unavailable")

    @staticmethod
    def _sse_http(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth, follow_redirects=False, trust_env=False)

    def _scrub(self, payload: dict) -> dict:
        token = self._token.get_secret_value()
        def clean(value):
            if isinstance(value, str):
                return value.replace(token, "[redacted]")
            if isinstance(value, list):
                return [clean(item) for item in value]
            if isinstance(value, dict):
                return {clean(key): clean(item) for key, item in value.items()}
            return value
        return clean(payload)

    async def request(self, tool: ReadTool | WriteTool, arguments: dict) -> dict:
        attempts = self.read_attempts if tool in READ_TOOLS else 1
        for attempt in range(attempts):
            invoked = False
            try:
                async with self._session() as session:
                    invoked = True
                    response = await session.call_tool(
                        tool, arguments, read_timeout_seconds=timedelta(seconds=self.timeout)
                    )
                    if response.isError:
                        raise MCPError("MCP tool returned an error")
                    payload = response.structuredContent
                    if payload is None:
                        for part in response.content:
                            if part.type == "text":
                                try:
                                    candidate = json.loads(part.text)
                                except ValueError:
                                    continue
                                if isinstance(candidate, dict):
                                    payload = candidate
                                    break
                    if not isinstance(payload, dict):
                        raise MCPError("MCP response is not an object")
                    return self._scrub(payload)
            except Exception:
                if tool not in READ_TOOLS and not invoked:
                    raise MCPNotSent("MCP session unavailable before tool invocation") from None
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(0.25 * 2 ** attempt, 2))
        raise MCPError("MCP tool unavailable")

    async def list_tools(self) -> dict:
        tools = []
        seen = set()
        cursor = None
        try:
            async with self._session() as session:
                while True:
                    page = await session.list_tools(cursor=cursor)
                    tools.extend(tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in page.tools)
                    cursor = page.nextCursor
                    if not cursor:
                        return self._scrub({"tools": tools})
                    if cursor in seen:
                        raise MCPError("MCP tools pagination repeated a cursor")
                    seen.add(cursor)
        except Exception:
            raise MCPError("MCP tools discovery unavailable") from None
