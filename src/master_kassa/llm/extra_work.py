import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from master_kassa.domain.estimate import Line
from master_kassa.domain.money import Quantity, rub

from .extra_work_prompt import CLASSIFY, EXPLAIN
from .parser import StructuredClient

Label = Literal["yes", "no", "partial", "question"]
CONFIDENCE = 0.85
YES = re.compile(
    r"(?:да|(?:(?:да|хорошо)[, ]+)?(?:давайте|делайте|замените|приступайте|сделайте вс[её]|"
    r"можно делать|давайте делать|согласен|согласна|согласны|подтверждаю))"
    r"(?:[, ]+пожалуйста)?[.! ]*"
)
NO = re.compile(r"(?:нет(?:[, ]+спасибо)?|отказываюсь|не делайте|не надо)[.! ]*")
UNCERTAIN = re.compile(r"\b(?:не сейчас|пока|подумаю|может быть|наверное|позже|потом)\b")
PRICE_QUESTION = re.compile(r"\b(?:сколько|какая цена|по цене|стоимост\w*|во сколько)\b")
NUMBER_WORD = re.compile(
    r"\b(?:нол\w*|нул\w*|один|одна|одно|одну|одн[ои]м|два|две|двух|двум\w*|дво\w*|"
    r"три|тр[её]х|трем|трём|трем[яи]|трёмя|трет\w*|трое|троих|"
    r"четыр\w*|пят\w*|шест\w*|сем[ьи]\w*|восем\w*|девят\w*|десят\w*|"
    r"перв\w*|втор\w*|сорок\w*|сто|сот\w*|двест\w*|тысяч\w*|миллион\w*|"
    r"полтор\w*|половин\w*|полтысяч\w*|полмиллион\w*|[а-яё]+надцат\w*|[а-яё]+десят\w*|[а-яё]+сот|"
    r"рубл\w*|копе\w*|руб|процент\w*|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"zero|hundred|thousand|million|[ivxlcdm]+)\b", re.IGNORECASE
)


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_id: int = Field(strict=True, gt=0)
    quantity: Quantity


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: Label
    confidence: float = Field(strict=True, ge=0, le=1)
    selection: list[Selection] = Field(max_length=100)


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
            "type": "object", "additionalProperties": False, "required": ["line_id", "quantity"],
            "properties": {"line_id": {"type": "integer"}, "quantity": {"type": "number"}},
        }},
    },
}
EXPLANATION_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["text"],
    "properties": {"text": {"type": "string"}},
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
        if self.client is None:
            if YES.fullmatch(normalized):
                return Reply("yes")
            if NO.fullmatch(normalized):
                return Reply("no")
            return Reply("question") if normalized.endswith("?") and PRICE_QUESTION.search(normalized) else None
        try:
            raw = await self.client.complete(CLASSIFY, json.dumps(
                {"reply": text, "lines": line_data(lines)}, ensure_ascii=False
            ), REPLY_SCHEMA)
            result = Classification.model_validate(json.loads(raw, parse_float=Decimal))
        except (ValueError, TypeError, ArithmeticError, TimeoutError):
            return None
        if result.confidence < CONFIDENCE or UNCERTAIN.search(normalized):
            return None
        if result.label == "yes" and not YES.fullmatch(normalized):
            return None
        if result.label != "partial":
            return Reply(result.label) if not result.selection else None
        if PRICE_QUESTION.search(normalized):
            return Reply("question")
        quantities = {item.line_id: item.quantity for item in result.selection}
        if (not quantities or len(quantities) != len(result.selection)
                or any(line_id not in lines or qty > lines[line_id].quantity or rub(lines[line_id].unit_price * qty) <= 0
                       for line_id, qty in quantities.items())
                or quantities == {line_id: line.quantity for line_id, line in lines.items()}):
            return None
        return Reply("partial", tuple(result.selection))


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
            }, ensure_ascii=False), EXPLANATION_SCHEMA))
            if not isinstance(result, dict) or set(result) != {"text"} or not isinstance(result["text"], str):
                return None
            output = result["text"].strip()
            rest = unicodedata.normalize("NFKC", output.replace("{{total}}", ""))
            if (not 0 < len(output) <= 900 or output.count("{{total}}") != 1
                    or NUMBER_WORD.search(rest)
                    or any(char.isnumeric() or unicodedata.category(char) in {"Sc", "Cf"} for char in rest)
                    or re.search(r"https?://|www\.|[{}%]", rest, re.IGNORECASE)):
                return None
            return output
        except (ValueError, TypeError, ArithmeticError, TimeoutError):
            return None
