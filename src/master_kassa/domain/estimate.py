from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal

from master_kassa.codifier import Catalog
from master_kassa.codifier.catalog import Item

from .money import MAX_AMOUNT, rub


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


def checked_quantities(
    catalog: Catalog, requests: Iterable[tuple[str, Decimal]],
) -> Iterator[tuple[Item, Decimal]]:
    by_code = catalog.by_code
    quantities: dict[str, Decimal] = {}
    for code, quantity in requests:
        item = by_code.get(code)
        if item is None:
            raise ValueError(f"Неизвестный код «{code}».")
        quantity = item.checked_quantity(quantity)
        quantities[code] = item.checked_quantity(quantities.get(code, Decimal(0)) + quantity)
        yield item, quantity


def check_draft_quantities(catalog: Catalog, lines: list[Line]) -> None:
    quantities = checked_quantities(catalog, ((line.code, line.quantity) for line in lines))
    for line, (item, _) in zip(lines, quantities, strict=True):
        if line.unit != item.unit:
            raise ValueError(f"Уточните единицу измерения для «{line.code}».")


def estimate(catalog: Catalog, requests: list[tuple[str, Decimal]]) -> list[Line]:
    if not 1 <= len(requests) <= 100:
        raise ValueError("В смете должно быть от 1 до 100 позиций.")
    lines = []
    for item, quantity in checked_quantities(catalog, requests):
        total = rub(item.price * quantity)
        if total <= 0:
            raise ValueError(f"Стоимость строки «{item.code}» меньше копейки.")
        lines.append(Line(item.code, item.name, quantity, item.unit, item.price,
                          total, item.vat_code, item.payment_subject))
    if total_amount(lines) > MAX_AMOUNT:
        raise ValueError("Итог сметы превышает допустимую сумму.")
    return lines


def total_amount(lines: list[Line]) -> Decimal:
    return sum((line.total for line in lines), Decimal("0.00"))
