from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from master_kassa.codifier import load_catalog
from master_kassa.codifier.check import main
from master_kassa.domain.estimate import estimate, total_amount
from master_kassa.domain.receipt import cart_for, check_receipt, receipt_for

ROOT = Path(__file__).resolve().parents[2]


def test_demo_catalogs_and_wildcard_cli(monkeypatch, capsys):
    for name, count in (("auto_service", 43), ("appliance_repair", 15), ("renovation", 27)):
        catalog = load_catalog(ROOT / "codifiers" / f"{name}.yaml")
        assert len(catalog.items) == count
        assert type(catalog.diagnostics.price) is Decimal
    monkeypatch.setattr("sys.argv", ["check", str(ROOT / "codifiers" / "*.yaml")])
    assert main() == 0
    assert capsys.readouterr().out.count("ОК") == 3


def test_auto_catalog_covers_c1_items(core_catalog):
    required_codes = {
        "LABOR_HOUR", "DIAG", "DIAG_SUSPENSION", "OIL_CHANGE", "FILTER_OIL", "FILTER_AIR", "FILTER_CABIN",
        "PAD_FRONT", "PAD_REAR", "DISC_FRONT", "DISC_REAR", "PUMP", "TIMING_KIT", "SHOCK_WORK",
        "BALL_JOINT_WORK", "TIE_ROD_WORK", "ALIGNMENT", "TYRE_FITTING", "PLUG", "BATTERY",
        "OIL_5W30", "OIL_5W40", "OIL_5W30_BOTTLE", "OIL_5W30_CAN", "BRAKE_FLUID_DOT4",
    }
    assert required_codes <= core_catalog.by_code.keys()
    assert all(item.price % 10 == 0 for item in core_catalog.items)


@pytest.mark.parametrize("field,value", [
    ("price", "0.001"), ("price", "-10.00"), ("code", "not a code"), ("vat_code", 13),
    ("payment_subject", "goods"), ("category", "missing"), ("name", "a" * 129), ("diagnostics", False),
])
def test_bad_catalog_items_rejected(core_tmp_path, core_catalog, field, value):
    data = core_catalog.model_dump(mode="json")
    data["items"][0][field] = value
    source = core_tmp_path / "bad.yaml"
    source.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError) as error:
        load_catalog(source)
    assert source.name in str(error.value)


def test_duplicate_code_and_ambiguous_synonym(core_tmp_path, core_catalog):
    data = core_catalog.model_dump(mode="json")
    source = core_tmp_path / "duplicates.yaml"
    for field, value, reason in [
        ("code", data["items"][0]["code"], "уникальны"),
        ("synonyms", ["ПОмПа ТЕЧЕТ!"], "относится"),
    ]:
        invalid = deepcopy(data)
        invalid["items"][1][field] = value
        source.write_text(yaml.safe_dump(invalid, allow_unicode=True), encoding="utf-8")
        with pytest.raises(ValueError, match=reason):
            load_catalog(source)
    assert core_catalog.synonyms["помпа течет"] == "PUMP"


def test_duplicate_yaml_keys_rejected(core_tmp_path):
    source = core_tmp_path / "bad.yaml"
    source.write_text("business: {}\nbusiness: {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Повтор ключа"):
        load_catalog(source)


def test_yaml_numbers_are_read_without_float_rounding(core_tmp_path):
    source = core_tmp_path / "catalog.yaml"
    original = (ROOT / "codifiers" / "auto_service.yaml").read_text(encoding="utf-8")
    data = original.replace('default_limit: "3000.00"', 'default_limit: "0.00"')
    data = data.replace('price: "1800.00"', 'price: 1800.05', 1)
    source.write_text(data, encoding="utf-8")
    catalog = load_catalog(source)
    assert catalog.business.default_limit == 0
    assert catalog.diagnostics.price == Decimal("1800.05")
    source.write_text(data.replace("price: 1800.05", "price: 1800.05000000000001", 1), encoding="utf-8")
    with pytest.raises(ValueError, match="price"):
        load_catalog(source)


def test_exact_estimate_and_folded_receipt(core_catalog):
    lines = estimate(core_catalog, [
        ("OIL_5W30", Decimal("4.5")), ("LABOR_HOUR", Decimal("2")), ("PLUG", Decimal("4")),
    ])
    assert [line.total for line in lines] == [Decimal("3600"), Decimal("4000"), Decimal("3800")]
    assert total_amount(lines) == Decimal("11400.00")
    receipt = receipt_for(lines, {"phone": "79001234567"}, 2)
    oil, hours, plugs = receipt["items"]
    assert oil["description"] == "Масло моторное 5W-30, 4,5 л"
    assert hours["description"] == "Слесарные работы, нормо-час"
    assert [item["quantity"] for item in (oil, hours, plugs)] == [1, 2, 4]
    assert [item["amount"]["value"] for item in (oil, hours, plugs)] == ["3600.00", "2000.00", "950.00"]
    assert all(item["measure"] == "piece" and item["payment_mode"] == "full_payment"
               for item in receipt["items"])
    assert cart_for(receipt)[0]["price"] == oil["amount"]
    check_receipt(receipt, Decimal("11400.00"))
    with pytest.raises(ValueError, match="total"):
        check_receipt(receipt, Decimal("11400.01"))


def test_rounding_happens_per_line(core_catalog):
    item = core_catalog.by_code["OIL_5W30"]
    item.price = Decimal("10.01")
    lines = estimate(core_catalog, [(item.code, Decimal("1.5"))] * 2)
    receipt = receipt_for(lines, {"email": "customer@example.invalid"}, 2)
    assert total_amount(lines) == Decimal("30.04")
    assert [item["amount"]["value"] for item in receipt["items"]] == ["15.02", "15.02"]


@pytest.mark.parametrize("quantity", ["0", "-1", "1.0001", "NaN", "10001"])
def test_estimate_rejects_bad_quantities(core_catalog, quantity):
    with pytest.raises(ValueError, match="количество"):
        estimate(core_catalog, [("OIL_5W30", Decimal(quantity))])


@pytest.mark.parametrize(("unit", "fractional"), [
    ("л", True), ("кг", True), ("м²", True), ("п.м.", True),
    ("шт", False), ("комплект", False), ("н/ч", False), ("рейс", False),
])
def test_fractional_unit_default_and_explicit_override(core_tmp_path, core_catalog, unit, fractional):
    data = core_catalog.model_dump(mode="json")
    item = data["items"][2]
    item["unit"] = unit
    item["note"] = "Цена за единицу"
    item.pop("fractional", None)
    source = core_tmp_path / "catalog.yaml"
    for flag in (None, not fractional):
        if flag is not None:
            item["fractional"] = flag
        source.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        catalog = load_catalog(source)
        loaded = catalog.by_code[item["code"]]
        assert loaded.note == "Цена за единицу"
        assert loaded.fractional is (fractional if flag is None else flag)
        assert loaded.checked_quantity("2.0") == 2
        if loaded.fractional:
            assert loaded.checked_quantity("1.5") == Decimal("1.5")
        else:
            with pytest.raises(ValueError, match="целое количество"):
                loaded.checked_quantity("1.5")


@pytest.mark.parametrize("code", ["PAD_FRONT", "LABOR_HOUR", "PLUG"])
def test_estimate_rejects_fractional_discrete_item(core_catalog, code):
    with pytest.raises(ValueError, match="целое количество"):
        estimate(core_catalog, [(code, Decimal("1.5"))])
