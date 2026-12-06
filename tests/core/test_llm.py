import json
from decimal import Decimal
from pathlib import Path

import pytest

from master_kassa.codifier import load_catalog
from master_kassa.domain.estimate import estimate, total_amount
from master_kassa.domain.receipt import receipt_for
from master_kassa.llm.parser import EstimateParseError, EstimateParser
from master_kassa.llm.quantities import requested_quantity


class Stub:
    def __init__(self, value):
        self.value = value

    async def complete(self, system, request, schema, **options):
        self.catalog = json.loads(request)["catalog"]
        assert "prices" in system
        assert schema["properties"]["items"]["items"]["additionalProperties"] is False
        return json.dumps(self.value, ensure_ascii=False)


def output(**changes):
    return {"items": [{
        "code": "OIL_5W30", "quantity": 4.5, "source_phrase": "масло", "confidence": 0.9, **changes
    }], "unmatched": ["проверить свист"]}


async def test_structured_data_keeps_currency_out_of_model(core_catalog):
    stub = Stub(output())
    parsed = await EstimateParser(stub).parse("масло 4,5 л, проверить свист", core_catalog)
    assert parsed.items[0].quantity == Decimal("4.5")
    assert parsed.unmatched == ["проверить свист"]
    assert all(set(item) == {"code", "name", "synonyms", "unit"} for item in stub.catalog)
    assert "DIAG" not in {item["code"] for item in stub.catalog}


@pytest.mark.parametrize("changes", [
    {"code": "MADE_UP"}, {"code": "DIAG"}, {"quantity": -1}, {"quantity": 0}, {"quantity": True},
    {"confidence": 1.1}, {"source_phrase": "придумано"}, {"price": 0}, {"amount": 1},
    {"source_phrase": "..."}, {"source_phrase": "мас"}, {"source_phrase": "сло"},
])
async def test_invalid_llm_items_rejected(core_catalog, changes):
    with pytest.raises(EstimateParseError):
        await EstimateParser(Stub(output(**changes))).parse("масло", core_catalog)


async def test_offline_synonyms_quantities_and_unmatched(core_catalog):
    result = await EstimateParser().parse("Помпа течёт; масло х 4,5\nпослушать свист", core_catalog)
    assert [(item.code, item.quantity) for item in result.items] == [
        ("PUMP", Decimal(1)), ("OIL_5W30", Decimal("4.5")),
    ]
    assert result.unmatched == ["послушать свист"]


async def test_unmatched_prose_must_come_from_the_transcript(core_catalog):
    stub = Stub({**output(), "unmatched": ["Заменить за 99999 ₽."]})
    with pytest.raises(EstimateParseError):
        await EstimateParser(stub).parse("масло 4,5 л", core_catalog)


@pytest.mark.parametrize(("text", "unit", "quantity"), [
    ("два часа", "н/ч", 2), ("2 часа", "н/ч", 2), ("1 час", "н/ч", 1), ("5 часов", "н/ч", 5),
    ("один квадрат", "м²", 1), ("двадцать квадратов", "м²", 20),
    ("двадцать четыре квадратных метра", "м²", 24), ("сорок квадратных метров", "м²", 40),
    ("сорок метров", "м²", 40), ("8 м2", "м²", 8), ("8 м²", "м²", 8),
    ("девяносто метров", "м²", 90), ("сто пятьдесят квадратов", "м²", 150),
    ("двадцать сорок метров", "м²", None), ("около сорока квадратов", "м²", None),
    ("двадцать погонных метров", "м²", None), ("два часа", "л", None),
])
def test_spoken_quantity_uses_catalog_unit(text, unit, quantity):
    assert requested_quantity(text, unit) == quantity


async def test_renovation_spoken_estimate():
    catalog = load_catalog(Path(__file__).resolve().parents[2] / "codifiers/renovation.yaml")
    message = "плитку двадцать квадратов, шпаклёвка сорок метров, две розетки"
    stub = Stub({"items": [
        {"code": "R010", "source_phrase": "плитку двадцать квадратов", "confidence": 0.99},
        {"code": "R008", "source_phrase": "шпаклёвка сорок метров", "confidence": 0.99},
        {"code": "R015", "source_phrase": "две розетки", "confidence": 0.99},
    ], "unmatched": []})
    parsed = await EstimateParser(stub).parse(message, catalog)
    assert not parsed.unmatched
    lines = estimate(catalog, [(item.code, item.quantity) for item in parsed.items])
    assert [(line.code, line.quantity, line.unit, line.total) for line in lines] == [
        ("R010", 20, "м²", Decimal("52000")),
        ("R008", 40, "м²", Decimal("21600")),
        ("R015", 2, "шт", Decimal("1300")),
    ]
    assert total_amount(lines) == Decimal("74900")
    area = estimate(catalog, [("R010", Decimal("20.5"))])
    receipt = receipt_for(area, {"email": "test@example.invalid"}, catalog.business.tax_system_code)
    [tile] = receipt["items"]
    assert tile["description"].endswith(", 20,5 м²")
    assert (tile["measure"], tile["quantity"], tile["amount"]["value"]) == ("piece", 1, "53300.00")


async def test_offline_matches_spoken_quantity_without_accepting_unknown_qualifiers(core_catalog):
    parsed = await EstimateParser().parse(
        "масло 4,5 л, не менять колодосы; работа 2 часа; посторонняя работа 2 часа", core_catalog,
    )
    assert [(item.code, item.quantity) for item in parsed.items] == [
        ("OIL_5W30", Decimal("4.5")), ("LABOR_HOUR", 2),
    ]
    assert parsed.unmatched == ["не менять колодосы", "посторонняя работа 2 часа"]


async def test_structured_estimate_rejects_fractional_pack(core_catalog):
    phrase = "передние колодки полтора комплекта"
    stub = Stub({"items": [
        {"code": "PAD_FRONT", "source_phrase": phrase, "confidence": 0.99},
    ], "unmatched": []})
    parsed = await EstimateParser(stub).parse(phrase, core_catalog)
    assert not parsed.items
    assert parsed.unmatched == [phrase]
