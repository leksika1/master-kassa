import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from pydantic import SecretStr

from master_kassa.llm.client import ChatCompletions, EmptyToolTurn
from master_kassa.llm.owner_prompts import OWNER_SYSTEM
from master_kassa.llm.owner_scope import OwnerScope
from master_kassa.llm.owner_tools import OwnerTools, ScopeMismatch, ToolDenied, ToolFailure
from master_kassa.services.analytics import Report

MAX_TURNS = 6
MAX_CALLS = 12
OPERATION_DEADLINE = 60
NO_DATA = "Не удалось получить данные для ответа. Уточните вопрос или период."
READ_ONLY = "В чате аналитики доступны только сведения о заказах и оплатах."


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


class SharedToolChat(Protocol):
    async def tool_turn(self, messages: list[dict], tools: list[dict]) -> dict: ...


class OwnerChatAdapter:
    def __init__(self, client: SharedToolChat):
        self.client = client

    async def tool_turn(self, messages: list[dict], tools: list[dict]) -> Turn:
        try:
            reply = await self.client.tool_turn(messages, tools)
        except EmptyToolTurn:
            return Turn()
        try:
            calls = tuple(
                Call(call["id"], call["function"]["name"], call["function"]["arguments"])
                for call in (reply.get("tool_calls") or ()) if call.get("type") == "function"
            )
            return Turn(reply.get("content"), calls)
        except (AttributeError, KeyError, TypeError):
            raise ValueError("Unrecognized owner tool reply") from None


class OwnerChatCompletions(OwnerChatAdapter):
    def __init__(self, key: SecretStr, base_url: str | None, model: str, redact: Callable[[str], str]):
        self.model = model
        self.chat = ChatCompletions(key, base_url, model, redact)
        super().__init__(self.chat)

    async def close(self) -> None:
        await self.chat.close()


def render_metrics(content: str | None, metrics: dict[str, str]) -> str | None:
    def plan_object(pairs):
        if len(pairs) != 1 or pairs[0][0] != "metrics":
            raise ValueError("Expected one metrics field")
        return dict(pairs)

    if not isinstance(content, str) or not content or len(content) > 3700:
        return None
    try:
        plan = json.loads(content, object_pairs_hook=plan_object)
    except (ValueError, RecursionError):
        return None
    ids = plan.get("metrics") if isinstance(plan, dict) else None
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_CALLS:
        return None
    if any(not isinstance(key, str) or key not in metrics for key in ids) or len(set(ids)) != len(ids):
        return None
    return "\n\n".join(dict.fromkeys(metrics[key] for key in ids))


class OwnerAgent:
    def __init__(self, chat: ToolChat):
        self.chat = chat

    async def answer(self, question: str, today: date, tools: OwnerTools) -> str:
        try:
            scope = OwnerScope.from_question(question, today)
            async with asyncio.timeout(OPERATION_DEADLINE):
                return await self._answer(question, today, tools, scope)
        except (ValueError, TimeoutError, OverflowError):
            return NO_DATA

    async def _answer(self, question: str, today: date, tools: OwnerTools, scope: OwnerScope) -> str:
        messages = [
            {"role": "system", "content": OWNER_SYSTEM.format(today=today.isoformat())},
            {"role": "user", "content": question},
        ]
        schema = tools.schema()
        reports: list[Report] = []
        metrics: dict[str, str] = {}
        call_count = 0
        denied = False
        for _ in range(MAX_TURNS):
            try:
                turn = await self.chat.tool_turn(messages, schema)
            except ValueError:
                break
            if not turn.calls:
                answer = render_metrics(turn.content, metrics)
                if not denied and answer is not None:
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
                    report = await tools.execute(call.name, call.arguments, scope=scope)
                except ScopeMismatch:
                    return NO_DATA
                except ToolFailure as exc:
                    denied |= isinstance(exc, ToolDenied)
                    payload = {"error": str(exc)}
                else:
                    reports.append(report)
                    prefix = f"m{len(reports)}"
                    available = {f"{prefix}.{key}": value
                                 for key, value in (report.metrics or {"summary": report.text}).items()}
                    metrics.update(available)
                    payload = {"data": tools.model_data(call.name, report.data), "metrics": list(available)}
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": json.dumps(payload, ensure_ascii=False, default=str)})
        summaries = list(dict.fromkeys(report.text for report in reports))
        if denied:
            summaries.insert(0, READ_ONLY)
        return "\n\n".join(summaries) or NO_DATA
