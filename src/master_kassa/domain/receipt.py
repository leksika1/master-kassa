from decimal import Decimal
from typing import Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .estimate import Line, total_amount
from .money import amount_json, parse_amount


class Contact(TypedDict, total=False):
    email: str
    phone: str


class ReceiptModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class ReceiptCustomer(ReceiptModel):
    email: str | None = Field(default=None, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    phone: str | None = Field(default=None, pattern=r"^[1-9][0-9]{6,14}$")

    @model_validator(mode="after")
    def has_contact(self):
        if not (self.email or self.phone):
            raise ValueError("Missing receipt contact")
        return self


class ReceiptAmount(ReceiptModel):
    value: str = Field(pattern=r"^\d{1,12}\.\d{2}$")
    currency: Literal["RUB"]


class ReceiptItem(ReceiptModel):
    description: str = Field(min_length=1, max_length=128)
    amount: ReceiptAmount
    quantity: int = Field(ge=1)
    measure: Literal["piece"]
    vat_code: int = Field(ge=1, le=12)
    payment_subject: Literal["service", "commodity"]
    payment_mode: Literal["full_payment"]

    @model_validator(mode="after")
    def has_description(self):
        if not self.description.strip():
            raise ValueError("Empty description")
        return self


class Receipt(ReceiptModel):
    customer: ReceiptCustomer
    items: list[ReceiptItem] = Field(min_length=1, max_length=100)
    tax_system_code: int = Field(ge=1, le=6)
    internet: Literal[True]


def check_receipt(data: dict, expected: Decimal) -> None:
    if not isinstance(data, dict) or data.get("internet") is not True:
        raise ValueError("Receipt internet must be true")
    receipt = Receipt.model_validate(data)
    total = sum(parse_amount(item.amount.model_dump()) * item.quantity for item in receipt.items)
    if total != expected:
        raise ValueError("Receipt total does not match amount")


def receipt_for(lines: list[Line], contact: Contact, tax_system_code: int) -> dict:
    items = []
    for line in lines:
        description = line.name
        quantity = int(line.quantity)
        price = line.unit_price
        if line.quantity != quantity:
            volume = format(line.quantity.normalize(), "f").replace(".", ",")
            suffix = f", {volume} {line.unit}"
            description = description[:128 - len(suffix)].rstrip() + suffix
            quantity = 1
            price = line.total
        items.append({
            "description": description, "amount": amount_json(price), "quantity": quantity,
            "measure": "piece", "vat_code": line.vat_code, "payment_subject": line.payment_subject,
            "payment_mode": "full_payment",
        })
    receipt = {"customer": contact, "items": items, "tax_system_code": tax_system_code, "internet": True}
    check_receipt(receipt, total_amount(lines))
    return receipt


def cart_for(receipt: dict) -> list[dict]:
    return [
        {"description": item["description"], "price": item["amount"], "quantity": item["quantity"]}
        for item in receipt["items"]
    ]
