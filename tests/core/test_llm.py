import json
from decimal import Decimal

import pytest

from master_kassa.llm.parser import EstimateParseError, EstimateParser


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
