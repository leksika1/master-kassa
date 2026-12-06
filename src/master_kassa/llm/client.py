import json
from collections.abc import Callable

from openai import AsyncOpenAI, BadRequestError, OpenAIError
from pydantic import SecretStr

from master_kassa.http import openai_http_client
from master_kassa.llm.privacy import redact_personal_data


class EmptyToolTurn(ValueError):
    pass


class ChatCompletions:
    def __init__(self, key: SecretStr, base_url: str | None, model: str,
                 redact: Callable[[str], str] = lambda value: value, *, proxy: SecretStr | None = None):
        self._client = AsyncOpenAI(
            api_key=key.get_secret_value(), base_url=base_url, timeout=35, max_retries=1,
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
            result = await self._client.chat.completions.create(
                model=self._redact(self.model), messages=safe_messages, tools=tools, tool_choice="auto",
            )
            if result.choices:
                reply = result.choices[0].message
                turn = {"content": reply.content} if reply.content is not None else {}
                if reply.tool_calls is not None:
                    turn["tool_calls"] = [
                        {"id": call.id, "type": "function",
                         "function": {"name": call.function.name, "arguments": call.function.arguments}}
                        for call in reply.tool_calls if call.type == "function"
                    ]
                return turn
            raise EmptyToolTurn("Tool-calling provider unavailable")
        except OpenAIError:
            pass
        raise ValueError("Tool-calling provider unavailable")

    async def complete(self, system: str, request: str, schema: dict) -> str:
        messages = [
            {"role": "system", "content": self._redact(system)},
            {"role": "user", "content": self._scrub_json(request)},
        ]
        try:
            try:
                result = await self._client.chat.completions.create(
                    model=self._redact(self.model), messages=messages,
                    response_format={"type": "json_schema", "json_schema": {
                        "name": "repair_estimate", "strict": True, "schema": schema,
                    }},
                )
            except BadRequestError as exc:
                if exc.param != "response_format" and "json_schema" not in str(exc).lower():
                    raise
                messages[0]["content"] += "\nJSON schema: " + self._redact(json.dumps(schema))
                result = await self._client.chat.completions.create(
                    model=self._redact(self.model), messages=messages, response_format={"type": "json_object"},
                )
            if result.choices and result.choices[0].message.content:
                return result.choices[0].message.content
        except OpenAIError:
            pass
        raise ValueError("Estimate provider unavailable")
