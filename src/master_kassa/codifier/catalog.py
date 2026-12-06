import re
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from master_kassa.domain.money import MAX_AMOUNT, Price, Quantity


def normalize(text: str) -> str:
    return " ".join(re.findall(r"[\w]+", text.casefold().replace("ё", "е")))


ShortText = Annotated[str, Field(min_length=1, max_length=128)]
Limit = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
QUANTITY = TypeAdapter(Quantity)
FRACTIONAL_UNITS = {"л", "кг", "м²", "п.м."}


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class BusinessInfo(ConfigModel):
    name: ShortText
    niche: ShortText
    tax_system_code: int = Field(strict=True, ge=1, le=6)
    default_limit: Limit
    owner_refund_threshold: Limit


class Item(ConfigModel):
    code: str = Field(pattern=r"^[A-Z0-9_]{1,32}$")
    name: ShortText
    synonyms: list[ShortText] = Field(min_length=1)
    unit: str = Field(min_length=1, max_length=16)
    fractional: bool = Field(
        default_factory=lambda fields: fields["unit"].casefold() in FRACTIONAL_UNITS,
        strict=True,
    )
    min_quantity: Quantity = Decimal("0.001")
    max_quantity: Quantity = Decimal("10000")
    price: Price
    vat_code: int = Field(strict=True, ge=1, le=12)
    payment_subject: Literal["service", "commodity"]
    category: ShortText
    diagnostics: bool = False
    note: str | None = None

    @model_validator(mode="after")
    def validate_bounds(self) -> "Item":
        if self.min_quantity > self.max_quantity:
            raise ValueError(f"{self.code}: min_quantity больше max_quantity")
        if self.diagnostics and not self.min_quantity <= 1 <= self.max_quantity:
            raise ValueError(f"{self.code}: диапазон диагностики должен включать количество 1")
        return self

    def checked_quantity(self, value: object) -> Decimal:
        try:
            quantity = QUANTITY.validate_python(value)
        except ValueError:
            quantity = None
        if quantity is None or not self.min_quantity <= quantity <= self.max_quantity:
            raise ValueError(
                f"Недопустимое количество для «{self.code}». "
                f"Введите от {self.min_quantity} до {self.max_quantity} {self.unit}."
            )
        if not self.fractional and quantity != quantity.to_integral_value():
            raise ValueError(f"Для «{self.code}» введите целое количество.")
        return quantity


class Warranty(ConfigModel):
    days: int = Field(strict=True, ge=0, le=3650)
    conditions: str = Field(min_length=1, max_length=2000)
    refund_calculation: Literal["whole_item"]


class Messages(ConfigModel):
    welcome: str = Field(min_length=1, max_length=500)
    object_prompt: str = Field(min_length=1, max_length=500)


class Catalog(ConfigModel):
    business: BusinessInfo
    items: list[Item] = Field(min_length=1)
    warranty: dict[str, Warranty]
    messages: Messages

    @property
    def by_code(self) -> dict[str, Item]:
        return {item.code: item for item in self.items}

    @property
    def diagnostics(self) -> Item:
        return next(item for item in self.items if item.diagnostics)

    @property
    def synonyms(self) -> dict[str, str]:
        return {
            normalize(phrase): item.code
            for item in self.items
            for phrase in [item.name, *item.synonyms]
        }

    @model_validator(mode="after")
    def validate_catalog(self) -> "Catalog":
        if len(self.by_code) != len(self.items):
            raise ValueError("Коды позиций должны быть уникальны")
        if sum(item.diagnostics for item in self.items) != 1:
            raise ValueError("Отметьте ровно одну позицию diagnostics: true")
        if self.diagnostics.payment_subject != "service":
            raise ValueError("Диагностика должна быть услугой")
        index: dict[str, str] = {}
        for item in self.items:
            if item.price > MAX_AMOUNT:
                raise ValueError(f"{item.code}: цена вне допустимого диапазона")
            if item.category not in self.warranty:
                raise ValueError(f"{item.code}: отсутствует гарантия категории {item.category}")
            for phrase in [item.name, *item.synonyms]:
                term = normalize(phrase)
                if not term:
                    raise ValueError(f"{item.code}: синоним должен содержать буквы или цифры")
                if index.setdefault(term, item.code) != item.code:
                    raise ValueError(f'Фраза «{phrase}» относится к {index[term]} и {item.code}')
        return self


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ValueError(f"Ключ должен быть текстом, строка {key_node.start_mark.line + 1}")
            if key in keys:
                raise ValueError(f"Повтор ключа «{key}», строка {key_node.start_mark.line + 1}")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def decimal_scalar(loader: UniqueLoader, node) -> Decimal:
    value = loader.construct_scalar(node).replace("_", "")
    try:
        return Decimal(value)
    except ArithmeticError:
        raise ValueError(f"Недопустимое число «{value}», строка {node.start_mark.line + 1}") from None


UniqueLoader.add_constructor("tag:yaml.org,2002:float", decimal_scalar)


def load_catalog(path: Path | str) -> Catalog:
    try:
        with Path(path).open(encoding="utf-8-sig") as source:
            return Catalog.model_validate(yaml.load(source, Loader=UniqueLoader))
    except (OSError, ValueError, yaml.YAMLError, ValidationError) as exc:
        raise ValueError(f"{path}: {exc}") from None
