import asyncio
import json
import re
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from master_kassa.domain.states import OperationStatus

from .claim_prompts import INVESTIGATE
from .claim_tools import READ_TOOLS, ClaimTools

REFUNDS = {"refund_full", "refund_partial"}
MAX_TURNS = 9
MAX_CALLS = 20
INVESTIGATION_DEADLINE = 90
MONEY_IN_TEXT = re.compile(r"(?:[₽$€]|\d[\d\s.,]*(?:руб|rub\b|коп))", re.IGNORECASE)


class InvestigationUnavailable(ValueError):
    pass


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    decision: Literal["refund_full", "refund_partial", "redo_without_refund", "reject"]
    payment_ref: int | None
    line_indexes: list[int] = Field(max_length=100)
    warranty_category: str | None
    owner_text: str | None = Field(default=None, exclude=True, max_length=500)
    client_text: str | None = Field(default=None, exclude=True, max_length=500)

    @model_validator(mode="after")
    def check_selection(self):
        if (self.decision in REFUNDS) != (self.payment_ref is not None):
            raise ValueError("Refunds require a payment reference")
        if (self.decision == "refund_partial") != bool(self.line_indexes):
            raise ValueError("Only a partial refund specifies receipt indexes")
        if len(set(self.line_indexes)) != len(self.line_indexes):
            raise ValueError("Repeated receipt indexes")
        if any(text and MONEY_IN_TEXT.search(text) for text in (self.owner_text, self.client_text)):
            raise ValueError("Explanations cannot specify a monetary amount")
        return self


class ToolChat(Protocol):
    async def tool_turn(self, messages: list[dict], tools: list[dict]) -> object: ...


class ClaimChat:
    def __init__(self, client: ToolChat):
        self.client = client

    async def turn(self, messages):
        reply = await self.client.tool_turn(messages, list(READ_TOOLS))
        if isinstance(reply, dict):
            return reply.get("content"), reply.get("tool_calls") or []
        try:
            calls = [
                {"id": call.id, "type": "function",
                 "function": {"name": call.name, "arguments": call.arguments}}
                for call in reply.calls
            ]
            return reply.content, calls
        except AttributeError:
            raise ValueError("Unrecognized tool reply") from None


class Investigation:
    def __init__(self, client: ToolChat | None):
        self.chat = ClaimChat(client) if client is not None else None

    async def run(self, complaint: str, tools: ClaimTools) -> Proposal:
        if self.chat is None:
            raise InvestigationUnavailable("No tool-calling provider configured")
        try:
            async with asyncio.timeout(INVESTIGATION_DEADLINE):
                return await self._run(complaint, tools)
        except (ValueError, KeyError, TypeError, TimeoutError, RecursionError):
            raise InvestigationUnavailable("Investigation did not return a usable proposal") from None

    async def _run(self, complaint: str, tools: ClaimTools) -> Proposal:
        messages = [
            {"role": "system", "content": INVESTIGATE},
            {"role": "user", "content": complaint},
        ]
        call_count = 0
        for _ in range(MAX_TURNS):
            content, calls = await self.chat.turn(messages)
            if not calls:
                proposal = Proposal.model_validate_json(content)
                self._validate(proposal, tools)
                return proposal

            if len(calls) > MAX_CALLS - call_count:
                for call in calls:
                    await tools.deny(call["function"]["name"], "claim_tool_budget")
                break
            messages.append({"role": "assistant", "tool_calls": calls})
            for call in calls:
                function = call["function"]
                name = function["name"]
                call_count += 1
                result = await tools.call(name, function["arguments"])
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": json.dumps(result, ensure_ascii=False)})
        raise InvestigationUnavailable("Investigation exhausted its tool budget")

    @staticmethod
    def _validate(proposal: Proposal, tools: ClaimTools):
        if not tools.order_read or not tools.warranty_read:
            raise ValueError("Missing order or warranty evidence")
        if tools.payments and not any(tools.examined(ref) for ref in tools.payments):
            raise ValueError("Missing payment evidence")
        category = proposal.warranty_category
        if category is not None and category not in tools.catalog.warranty:
            raise ValueError("Unknown warranty rule")
        if proposal.decision not in REFUNDS:
            if category is not None and tools.categories and not any(
                category in categories.values() for categories in tools.categories.values()
            ):
                raise ValueError("Warranty rule does not match the order")
            return
        ref = proposal.payment_ref
        if not tools.examined(ref) or tools.payment_reads[ref] != OperationStatus.SUCCEEDED:
            raise ValueError("Refund payment has not been verified")
        categories = tools.categories[ref]
        indexes = proposal.line_indexes if proposal.decision == "refund_partial" else list(categories)
        if (not indexes or any(index not in categories for index in indexes)
                or not category or not any(categories[index] == category for index in indexes)):
            raise ValueError("Warranty rule does not match the refund lines")
        if proposal.decision == "refund_partial" and len(indexes) == len(categories):
            raise ValueError("Partial refund selected every line")
