from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated

from pydantic import Field

CENT = Decimal("0.01")
MAX_AMOUNT = Decimal("999999999999.99")
Price = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]
Quantity = Annotated[Decimal, Field(gt=0, le=10000, decimal_places=3)]


def rub(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def amount_json(value: Decimal) -> dict[str, str]:
    return {"value": format(value, ".2f"), "currency": "RUB"}


def parse_amount(data: dict) -> Decimal:
    if not isinstance(data, dict) or data.get("currency") != "RUB":
        raise ValueError("Expected a RUB amount")
    value = data.get("value")
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise ValueError("Invalid amount")
    number = Decimal(value)
    if not number.is_finite() or not 0 < number <= MAX_AMOUNT or number != rub(number):
        raise ValueError("Invalid amount")
    return number
