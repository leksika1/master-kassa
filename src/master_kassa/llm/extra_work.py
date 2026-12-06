import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from master_kassa.domain.estimate import Line
from master_kassa.domain.money import Quantity, rub

from .extra_work_prompt import CLASSIFY, EXPLAIN
from .parser import StructuredClient
from .quantities import requested_quantity

Label = Literal["yes", "no", "partial", "question"]
CONFIDENCE = 0.85
YES = re.compile(
    r"(?:да|(?:(?:да|хорошо)[, ]+)?(?:давайте|делайте|замените|приступайте|сделайте вс[её]|"
    r"можно делать|давайте делать|согласен|согласна|согласны|подтверждаю))"
    r"(?:[, ]+пожалуйста)?[.! ]*"
)
NO = re.compile(r"(?:нет(?:[, ]+спасибо)?|отказываюсь|не делайте|не надо)[.! ]*")
UNCERTAIN = re.compile(r"\b(?:не сейчас|пока|подумаю|может быть|наверное|позже|потом)\b")
ACK_ONLY = re.compile(r"(?:ок(?:ей)?|окэй|ok(?:ay)?|хорошо|понял[аи]?|ясно|ладно|принято|угу)[.!?,… 👍]*")
PRICE_QUESTION = re.compile(r"\b(?:сколько|какая цена|по цене|стоимост\w*|во сколько)\b")
INFORMATION_QUESTION = re.compile(r"^(?:а\s+)?(?:почему|зачем|что|как|когда|где)\b")
CLASSIFY_TOKENS = 1536
EXPLANATION_TOKENS = 96


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_id: int = Field(strict=True, gt=0)
    quantity: Quantity


class SelectedLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_id: int = Field(strict=True, gt=0)
    quantity_choice: Literal["original", "requested"] = "original"
    quantity: Quantity | None = None


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: Label
    confidence: float = Field(strict=True, ge=0, le=1)
    selection: list[SelectedLine] = Field(max_length=100)


@dataclass(frozen=True)
class Reply:
    label: Label
    selection: tuple[Selection, ...] = ()


REPLY_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["label", "confidence", "selection"],
    "properties": {
        "label": {"type": "string", "enum": ["yes", "no", "partial", "question"]},
        "confidence": {"type": "number"},
        "selection": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["line_id", "quantity_choice"],
            "properties": {"line_id": {"type": "integer"},
                           "quantity_choice": {"type": "string", "enum": ["original", "requested"]}},
        }},
    },
}
EXPLANATIONS = {
    "leak": "Работы помогут устранить утечку.",
    "wear": "Работы нужны, чтобы восстановить работу изношенных деталей.",
    "malfunction": "Работы помогут устранить обнаруженную неисправность.",
    "general": "Мастер предлагает эти работы по результатам осмотра.",
}
EXPLANATION_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["reason"],
    "properties": {"reason": {"type": "string", "enum": list(EXPLANATIONS)}},
}


def line_data(lines: dict[int, Line]) -> list[dict]:
    return [
        {"line_id": line_id, "name": line.name, "unit": line.unit,
         "quantity": str(line.quantity), "amount": str(line.total)}
        for line_id, line in lines.items()
    ]


class ReplyClassifier:
    def __init__(self, client: StructuredClient | None):
        self.client = client

    async def classify(self, text: str, lines: dict[int, Line]) -> Reply | None:
        normalized = " ".join(text.lower().split())
        question = INFORMATION_QUESTION.search(normalized) or PRICE_QUESTION.search(normalized)
        if self.client is None:
            if YES.fullmatch(normalized):
                return Reply("yes")
            if NO.fullmatch(normalized):
                return Reply("no")
            return Reply("question") if question else None
        requested = {line_id: requested_quantity(normalized, line.unit) for line_id, line in lines.items()}
        options = line_data(lines)
        for option in options:
            quantity = requested[option["line_id"]]
            option["requested_quantity"] = str(quantity) if quantity is not None else None
        try:
            raw = await self.client.complete(CLASSIFY, json.dumps(
                {"reply": text, "lines": options}, ensure_ascii=False,
            ), REPLY_SCHEMA, max_tokens=CLASSIFY_TOKENS)
            result = Classification.model_validate(json.loads(raw, parse_float=Decimal))
        except (ValueError, TypeError, ArithmeticError, TimeoutError, RecursionError):
            return None
        if result.confidence < CONFIDENCE or UNCERTAIN.search(normalized) or ACK_ONLY.fullmatch(normalized):
            return None
        if result.label == "yes" and not YES.fullmatch(normalized):
            return None
        if result.label == "no" and not NO.fullmatch(normalized):
            return Reply("question") if question or normalized.endswith("?") else None
        if result.label != "partial":
            return Reply(result.label) if not result.selection else None
        if question:
            return Reply("question")
        selected = {}
        for item in result.selection:
            line = lines.get(item.line_id)
            if line is None or item.line_id in selected:
                return None
            qty = requested[item.line_id] if item.quantity_choice == "requested" else line.quantity
            if item.quantity is not None and item.quantity != qty:
                # Legacy replies can identify an existing option by its exact value.
                qty = requested[item.line_id] if item.quantity == requested[item.line_id] else None
            if qty is None or not 0 < qty <= line.quantity or rub(line.unit_price * qty) <= 0:
                return None
            selected[item.line_id] = qty
        if not selected or selected == {line_id: line.quantity for line_id, line in lines.items()}:
            return None
        try:
            return Reply("partial", tuple(Selection(line_id=line_id, quantity=qty)
                                          for line_id, qty in selected.items()))
        except ValueError:
            return None


class ExplanationWriter:
    def __init__(self, client: StructuredClient | None):
        self.client = client

    async def write(
        self, finding: str, lines: dict[int, Line], total: Decimal, remaining: Decimal | None,
    ) -> str | None:
        if self.client is None:
            return None
        try:
            result = json.loads(await self.client.complete(EXPLAIN, json.dumps({
                "finding": finding, "lines": line_data(lines),
                "total_rub": str(total), "remaining_limit_rub": str(remaining) if remaining is not None else None,
            }, ensure_ascii=False), EXPLANATION_SCHEMA, max_tokens=EXPLANATION_TOKENS))
            if not isinstance(result, dict) or set(result) != {"reason"} or not isinstance(result["reason"], str):
                return None
            return EXPLANATIONS.get(result["reason"])
        except (ValueError, TypeError, ArithmeticError, TimeoutError, RecursionError):
            return None
