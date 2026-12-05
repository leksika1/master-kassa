import json
from collections.abc import Callable

from openai import AsyncOpenAI, BadRequestError, OpenAIError
from pydantic import SecretStr


class ChatCompletions:
    def __init__(self, key: SecretStr, base_url: str | None, model: str,
                 redact: Callable[[str], str] = lambda value: value):
        self._client = AsyncOpenAI(
            api_key=key.get_secret_value(), base_url=base_url, timeout=35, max_retries=1
        )
        self.model = model
        self._redact = redact

    async def close(self):
        await self._client.close()

    async def tool_turn(self, messages: list[dict], tools: list[dict]) -> dict:
        def scrub(value):
            if isinstance(value, str):
                return self._redact(value)
            if isinstance(value, dict):
                return {key: scrub(item) for key, item in value.items()}
            if isinstance(value, list):
                return [scrub(item) for item in value]
            return value

        try:
            result = await self._client.chat.completions.create(
                model=self._redact(self.model), messages=scrub(messages), tools=tools,
            )
            if result.choices:
                return result.choices[0].message.model_dump(
                    include={"content", "tool_calls"}, exclude_none=True,
                )
        except OpenAIError:
            pass
        raise ValueError("Tool-calling provider unavailable")

    async def complete(self, system: str, request: str, schema: dict) -> str:
        messages = [
            {"role": "system", "content": self._redact(system)},
            {"role": "user", "content": self._redact(request)},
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
