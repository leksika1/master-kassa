import os
import subprocess
import sys
from decimal import Decimal

import pytest

from master_kassa.codifier import load_catalog


HEADER = "code;name;synonyms;type;unit;price;fractional;note\n"
DIAG = "A001;Компьютерная диагностика;читать ошибки|проверить ошибки;услуга;шт;1800;нет;\n"


def import_csv(source, target, *args):
    return subprocess.run(
        [sys.executable, "-m", "master_kassa.codifier.import_csv", str(source), str(target), *args],
        capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=15,
    )


def test_csv_cli_imports_utf8_bom_quoted_notes_and_precise_prices(tmp_path):
    source, target = tmp_path / "input.csv", tmp_path / "output.yaml"
    source.write_text(HEADER + DIAG
                      + 'A002;Масло;масло 5W-30|синтетика;товар;л;800,25;;"Цена за литр; без тары"\n'
                      + "A003;Нормо-час;работа|норма час;услуга;н/ч;2000.10;да;\n", encoding="utf-8-sig")
    result = import_csv(source, target, "--vat-code", "2", "--business-name", "Гараж",
                        "--warranty-text", "Проверяем выявленный дефект.")
    assert result.returncode == 0, result.stderr
    catalog = load_catalog(target)
    assert catalog.business.name == "Гараж"
    assert catalog.diagnostics.code == "A001"
    assert all(item.vat_code == 2 for item in catalog.items)
    assert all(policy.conditions == "Проверяем выявленный дефект." for policy in catalog.warranty.values())
    oil = catalog.by_code["A002"]
    assert (oil.price, oil.fractional, oil.note) == (Decimal("800.25"), True, "Цена за литр; без тары")
    assert oil.payment_subject == "commodity"
    assert oil.synonyms == ["масло 5W-30", "синтетика"]
    assert catalog.by_code["A003"].price == Decimal("2000.10")
    assert catalog.by_code["A003"].fractional is True


def test_csv_cli_default_vat_and_explicit_diagnostic_code(tmp_path):
    source, target = tmp_path / "input.csv", tmp_path / "output.yaml"
    source.write_text(HEADER + DIAG + "DIAG;Выезд мастера;замер;услуга;шт;1200;false;\n", encoding="utf-8")
    result = import_csv(source, target)
    assert result.returncode == 0, result.stderr
    catalog = load_catalog(target)
    assert catalog.diagnostics.code == "DIAG"
    assert catalog.diagnostics.fractional is False
    assert all(item.vat_code == 1 for item in catalog.items)


@pytest.mark.parametrize(("content", "error"), [
    (HEADER + DIAG + DIAG, "уникальны"),
    (HEADER + DIAG + DIAG.replace("A001", "A002"), "относится"),
    (HEADER + DIAG.replace("1800", "17,123"), "price"),
    (HEADER + DIAG.replace(";нет;", ";возможно;"), "fractional"),
    (HEADER + DIAG.replace(";услуга;", ";пакет;"), "type"),
    (HEADER + DIAG.replace(";нет;", ";нет"), "Строка 2"),
    (HEADER + DIAG.replace("Компьютерная диагностика", "Осмотр авто"), "диагностик"),
    (HEADER.replace(";note", ""), "заголовок"),
])
def test_invalid_csv_keeps_existing_output(tmp_path, content, error):
    source, target = tmp_path / "input.csv", tmp_path / "existing.yaml"
    source.write_text(content, encoding="utf-8")
    target.write_text("existing", encoding="utf-8")
    result = import_csv(source, target)
    assert result.returncode != 0
    assert error in result.stderr
    assert target.read_text(encoding="utf-8") == "existing"
