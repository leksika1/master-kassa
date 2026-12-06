import argparse
import csv
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from .catalog import load_catalog, normalize

HEADER = ("code", "name", "synonyms", "type", "unit", "price", "fractional", "note")
SUBJECTS = {"услуга": "service", "товар": "commodity"}
FRACTIONAL_VALUES = {"да": True, "true": True, "1": True, "нет": False, "false": False, "0": False}
DEFAULT_WARRANTY = {
    "diagnostic": (14, "Подтверждена ошибка при первичной диагностике."),
    "labor": (90, "Подтверждён дефект выполненной работы."),
    "parts": (180, "Подтверждён дефект товара при соблюдении условий эксплуатации."),
}


def read_items(source: Path, vat_code: int) -> list[dict]:
    with source.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, delimiter=";", strict=True)
        if tuple(cell.strip() for cell in next(reader, ())) != HEADER:
            raise ValueError(f"Ожидается заголовок {';'.join(HEADER)}.")
        items = []
        for row in reader:
            if not row:
                continue
            if len(row) != len(HEADER):
                raise ValueError(f"Строка {reader.line_num}: ожидается {len(HEADER)} полей.")
            code, name, synonyms, kind, unit, price, fractional, note = (cell.strip() for cell in row)
            subject = SUBJECTS.get(kind.casefold())
            if subject is None:
                raise ValueError(f"Строка {reader.line_num}: в поле type укажите «услуга» или «товар».")
            item = {
                "code": code,
                "name": name,
                "synonyms": [phrase.strip() for phrase in synonyms.split("|")],
                "unit": unit,
                "price": price.replace(",", "."),
                "vat_code": vat_code,
                "payment_subject": subject,
                "category": "labor" if subject == "service" else "parts",
            }
            if fractional:
                flag = FRACTIONAL_VALUES.get(fractional.casefold())
                if flag is None:
                    raise ValueError(f"Строка {reader.line_num}: в поле fractional укажите «да» или «нет».")
                item["fractional"] = flag
            if note:
                item["note"] = note
            items.append(item)
    return items


def import_catalog(source: Path, target: Path, *, vat_code: int, business_name: str, warranty_text: str | None) -> int:
    items = read_items(source, vat_code)
    services = [item for item in items if item["payment_subject"] == "service"]
    diagnostic = next((item for item in services if item["code"] == "DIAG"), None)
    if diagnostic is None:
        diagnostic = next((item for item in services if "диагностика" in normalize(item["name"]).split()), None)
    if diagnostic is None:
        raise ValueError("Добавьте услугу диагностики с кодом DIAG или словом «диагностика» в названии.")
    diagnostic.update(category="diagnostic", diagnostics=True, min_quantity=1, max_quantity=1)
    data = {
        "business": {
            "name": business_name,
            "niche": business_name,
            "tax_system_code": 2,
            "default_limit": "3000.00",
            "owner_refund_threshold": "5000.00",
        },
        "items": items,
        "warranty": {
            category: {
                "days": days,
                "conditions": default_text if warranty_text is None else warranty_text,
                "refund_calculation": "whole_item",
            }
            for category, (days, default_text) in DEFAULT_WARRANTY.items()
        },
        "messages": {
            "welcome": "Ваш заказ открыт.",
            "object_prompt": "Кратко опишите объект и что нужно проверить.",
        },
    }
    with TemporaryDirectory(prefix=".codifier-", dir=target.parent) as folder:
        candidate = Path(folder) / target.name
        candidate.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        catalog = load_catalog(candidate)
        candidate.replace(target)
    return len(catalog.items)


def main() -> int:
    parser = argparse.ArgumentParser(description="Импорт прайса Мастер-Кассы из CSV")
    parser.add_argument("input", type=Path, metavar="INPUT.csv")
    parser.add_argument("output", type=Path, metavar="OUTPUT.yaml")
    parser.add_argument("--vat-code", type=int, default=1, help="Код НДС, по умолчанию 1")
    parser.add_argument("--business-name", default="Мастер-Касса", help="Название сервиса")
    parser.add_argument("--warranty-text", help="Текст условий гарантии для всех категорий")
    args = parser.parse_args()
    try:
        count = import_catalog(args.input, args.output, vat_code=args.vat_code,
                               business_name=args.business_name, warranty_text=args.warranty_text)
    except (OSError, ValueError, csv.Error) as exc:
        print(f"{args.input}: {exc}", file=sys.stderr)
        return 1
    print(f"{args.output}: ОК, позиций {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
