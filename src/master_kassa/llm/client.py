import asyncio
import json
from collections.abc import Callable

from openai import AsyncOpenAI, BadRequestError, OpenAIError
from pydantic import SecretStr

from master_kassa.http import openai_http_client
from master_kassa.llm.privacy import redact_personal_data


REQUEST_TIMEOUT = 35
REQUEST_DEADLINE = 45
ESTIMATE_TOKENS = 4096
TOOL_TOKENS = 1536


class ProviderError(ValueError):
    pass


class EmptyToolTurn(ProviderError):
    pass


def _reply(result):
    choices = getattr(result, "choices", None)
    if not isinstance(choices, list):
        raise ProviderError("Malformed provider choices")
    if not choices:
        raise EmptyToolTurn("Provider returned no choices")
    choice = choices[0]
    reply = getattr(choice, "message", None)
    if reply is None or not hasattr(reply, "content") or getattr(choice, "finish_reason", None) == "length":
        raise ProviderError("Malformed or incomplete provider message")
    if reply.content is not None and not isinstance(reply.content, str):
        raise ProviderError("Malformed provider content")
    return reply


def _tool_calls(reply) -> list[dict]:
    calls = getattr(reply, "tool_calls", None)
    if calls is None:
        return []
    if not isinstance(calls, list):
        raise ProviderError("Malformed provider tool calls")
    result, ids = [], set()
    for call in calls:
        call_id = getattr(call, "id", None)
        function = getattr(call, "function", None)
        name, arguments = getattr(function, "name", None), getattr(function, "arguments", None)
        if (getattr(call, "type", None) != "function" or not isinstance(call_id, str)
                or not call_id.strip() or call_id in ids or not isinstance(name, str)
                or not name.strip() or not isinstance(arguments, str)):
            raise ProviderError("Malformed provider function call")
        if not isinstance(json.loads(arguments), dict):
            raise ProviderError("Malformed provider function arguments")
        ids.add(call_id)
        result.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}})
    return result


class ChatCompletions:
    def __init__(self, key: SecretStr, base_url: str | None, model: str,
                 redact: Callable[[str], str] = lambda value: value, *, proxy: SecretStr | None = None):
        self._client = AsyncOpenAI(
            api_key=key.get_secret_value(), base_url=base_url, timeout=REQUEST_TIMEOUT, max_retries=1,
            http_client=openai_http_client(proxy),
        )
        self.model = model
        self._redact = redact

    async def close(self):
        await self._client.close()

    def _scrub(self, value):
        if isinstance(value, str):
            return redact_personal_data(self._redact(value))
        if isinstance(value, dict):
            return {self._redact(key): self._scrub(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._scrub(item) for item in value]
        return value

    def _scrub_json(self, value: str) -> str:
        try:
            parsed = json.loads(value)
        except ValueError:
            return self._scrub(value)
        if isinstance(parsed, (dict, list)):
            return json.dumps(self._scrub(parsed), ensure_ascii=False)
        return self._scrub(value)

    async def tool_turn(self, messages: list[dict], tools: list[dict]) -> dict:
        safe_messages = self._scrub(messages)
        for original, safe in zip(messages, safe_messages):
            if original.get("role") == "tool" and isinstance(original.get("content"), str):
                safe["content"] = self._scrub_json(original["content"])
            for call, safe_call in zip(original.get("tool_calls") or (), safe.get("tool_calls") or ()):
                function = call.get("function") or {}
                if isinstance(function.get("arguments"), str):
                    safe_call["function"]["arguments"] = self._scrub_json(function["arguments"])

        try:
            async with asyncio.timeout(REQUEST_DEADLINE):
                result = await self._client.chat.completions.create(
                    model=self._redact(self.model), messages=safe_messages, tools=tools, tool_choice="auto",
                    max_tokens=TOOL_TOKENS, timeout=REQUEST_TIMEOUT,
                )
                reply = _reply(result)
                calls = _tool_calls(reply)
                if not calls and not (reply.content and reply.content.strip()):
                    raise ProviderError("Empty provider message")
                return {"content": reply.content, "tool_calls": calls}
        except ProviderError:
            raise
        except (OpenAIError, TimeoutError, TypeError, RecursionError, ValueError):
            raise ProviderError("Tool-calling provider unavailable") from None

    async def complete(self, system: str, request: str, schema: dict, *, max_tokens: int = ESTIMATE_TOKENS) -> str:
        messages = [
            {"role": "system", "content": self._redact(system)},
            {"role": "user", "content": self._scrub_json(request)},
        ]
        options = {"model": self._redact(self.model), "messages": messages,
                   "max_tokens": max_tokens, "timeout": REQUEST_TIMEOUT}
        try:
            async with asyncio.timeout(REQUEST_DEADLINE):
                try:
                    result = await self._client.chat.completions.create(
                        **options, response_format={"type": "json_schema", "json_schema": {
                            "name": "repair_estimate", "strict": True, "schema": schema,
                        }},
                    )
                except BadRequestError as exc:
                    if exc.param != "response_format" and "json_schema" not in str(exc).lower():
                        raise
                    messages[0]["content"] += "\nJSON schema: " + self._redact(json.dumps(schema))
                    result = await self._client.chat.completions.create(
                        **options, response_format={"type": "json_object"},
                    )
                reply = _reply(result)
                if not reply.content or not reply.content.strip() or _tool_calls(reply):
                    raise ProviderError("Expected a nonempty structured response")
                return reply.content
        except ProviderError:
            raise
        except (OpenAIError, TimeoutError, TypeError, RecursionError, ValueError):
            raise ProviderError("Structured provider unavailable") from None
