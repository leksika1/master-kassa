from dataclasses import dataclass
from decimal import Decimal

from pydantic import TypeAdapter

from master_kassa.codifier import Catalog

from .money import MAX_AMOUNT, Quantity, rub

quantity_adapter = TypeAdapter(Quantity)


@dataclass(frozen=True)
class Line:
    code: str
    name: str
    quantity: Decimal
    unit: str
    unit_price: Decimal
    total: Decimal
    vat_code: int
    payment_subject: str


def estimate(catalog: Catalog, requests: list[tuple[str, Decimal]]) -> list[Line]:
    if not 1 <= len(requests) <= 100:
        raise ValueError("В смете должно быть от 1 до 100 позиций.")
    lines = []
    for code, quantity in requests:
        item = catalog.by_code.get(code)
        if item is None:
            raise ValueError(f"Неизвестный код «{code}».")
        try:
            quantity = quantity_adapter.validate_python(quantity)
        except ValueError:
            raise ValueError(f"Недопустимое количество для «{code}».") from None
        total = rub(item.price * quantity)
        if total <= 0:
            raise ValueError(f"Стоимость строки «{code}» меньше копейки.")
        lines.append(Line(code, item.name, quantity, item.unit, item.price,
                          total, item.vat_code, item.payment_subject))
    if total_amount(lines) > MAX_AMOUNT:
        raise ValueError("Итог сметы превышает допустимую сумму.")
    return lines


def total_amount(lines: list[Line]) -> Decimal:
    return sum((line.total for line in lines), Decimal("0.00"))
