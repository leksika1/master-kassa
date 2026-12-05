import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Protocol

from openai import OpenAIError

from master_kassa.llm.client import ChatCompletions
from master_kassa.llm.owner_prompts import OWNER_SYSTEM
from master_kassa.llm.owner_tools import OwnerTools, ToolDenied, ToolFailure
from master_kassa.services.analytics import Report

MAX_TURNS = 6
MAX_CALLS = 12
NO_DATA = "Не удалось получить данные для ответа. Уточните вопрос или период."
READ_ONLY = "В чате аналитики доступны только сведения о заказах и оплатах."
NUMBER = re.compile(r"[+−-]?\d+(?:[ \u00a0\u202f]\d{3}(?!\d))*(?:[.,]\d+)*")
NUMBER_WORD = re.compile(
    r"\b(?:нул\w*|один|одна|одно|одну|одни|одного|одной|дв[аеух]\w*|три|тр[её]х|четыр\w*|"
    r"пят[ьи]\w*|шест[ьи]\w*|сем[ьи]\w*|восем\w*|восьм\w*|девят\w*|десят\w*|"
    r"\w+надцат\w*|\w+десят\w*|сто|ста|сот\w*|\w+сот\w*|двести|триста|сорок\w*|"
    r"тыс\w*|млн|млрд|миллион\w*|миллиард\w*|полтор\w*|половин\w*|"
    r"перв\w*|втор\w*|трет\w*|четв[её]рт\w*|одиннадцат\w*|"
    r"zero|one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|million|billion)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Call:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Turn:
    content: str | None = None
    calls: tuple[Call, ...] = ()


class ToolChat(Protocol):
    async def tool_turn(self, messages: list[dict], tools: list[dict]) -> Turn: ...


class OwnerChatCompletions(ChatCompletions):
    def _redact_value(self, value):
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, dict):
            return {key: self._redact_value(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._redact_value(item) for item in value]
        return value

    def _redact_json(self, value: str) -> str:
        try:
            return json.dumps(self._redact_value(json.loads(value)), ensure_ascii=False)
        except ValueError:
            return self._redact(value)

    async def tool_turn(self, messages: list[dict], tools: list[dict]) -> Turn:
        safe_messages = self._redact_value(messages)
        for original, safe in zip(messages, safe_messages):
            if original["role"] == "tool":
                safe["content"] = self._redact_json(original["content"])
            for call, safe_call in zip(original.get("tool_calls", ()), safe.get("tool_calls", ())):
                safe_call["function"]["arguments"] = self._redact_json(call["function"]["arguments"])
        try:
            response = await self._client.chat.completions.create(
                model=self._redact(self.model), messages=safe_messages, tools=tools, tool_choice="auto",
            )
        except OpenAIError:
            raise ValueError("Owner analytics provider unavailable") from None
        if not response.choices:
            return Turn()
        reply = response.choices[0].message
        calls = tuple(Call(call.id, call.function.name, call.function.arguments)
                      for call in reply.tool_calls or () if call.type == "function")
        return Turn(reply.content, calls)


def numbers(text: str) -> set[Decimal | str]:
    result = set()
    for token in NUMBER.findall(text):
        normalized = re.sub(r"\s", "", token).replace(",", ".").replace("−", "-")
        try:
            result.add(Decimal(normalized))
        except InvalidOperation:
            result.add(normalized)
    return result


def numeric_facts(value) -> set[Decimal]:
    if isinstance(value, dict):
        return numeric_facts(list(value.values()))
    if isinstance(value, list):
        return set().union(*(numeric_facts(item) for item in value))
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        return {Decimal(value)}
    return set()


def grounded(answer: str, reports: list[Report]) -> bool:
    # Keep derived scales, percentages, scientific notation and written-out numerals out of prose.
    if NUMBER_WORD.search(answer) or re.search(r"[%‰²³¼½¾]|\d[eе][+−-]?\d|\d\s*[x×*/]\s*\d", answer, re.I):
        return False
    allowed = set().union(*(numbers(report.text) | numeric_facts(report.data) for report in reports))
    return numbers(answer) <= allowed


class OwnerAgent:
    def __init__(self, chat: ToolChat):
        self.chat = chat

    async def answer(self, question: str, today: date, tools: OwnerTools) -> str:
        messages = [
            {"role": "system", "content": OWNER_SYSTEM.format(today=today.isoformat())},
            {"role": "user", "content": question},
        ]
        schema = tools.schema()
        reports: list[Report] = []
        call_count = 0
        denied = False
        for _ in range(MAX_TURNS):
            try:
                turn = await self.chat.tool_turn(messages, schema)
            except ValueError:
                break
            if not turn.calls:
                answer = (turn.content or "").strip()
                if not denied and reports and 0 < len(answer) <= 3700 and grounded(answer, reports):
                    return answer
                break
            if call_count + len(turn.calls) > MAX_CALLS:
                break
            call_count += len(turn.calls)
            messages.append({"role": "assistant", "tool_calls": [
                {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
                for call in turn.calls
            ]})
            for call in turn.calls:
                try:
                    report = await tools.execute(call.name, call.arguments)
                except ToolFailure as exc:
                    denied |= isinstance(exc, ToolDenied)
                    payload = {"error": str(exc)}
                else:
                    reports.append(report)
                    payload = {"data": report.data, "summary": report.text}
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": json.dumps(payload, ensure_ascii=False, default=str)})
        summaries = list(dict.fromkeys(report.text for report in reports))
        if denied:
            summaries.insert(0, READ_ONLY)
        return "\n\n".join(summaries) or NO_DATA
