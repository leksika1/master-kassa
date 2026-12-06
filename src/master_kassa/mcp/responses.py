import re
from datetime import datetime
from decimal import DecimalException
from math import isfinite

from master_kassa.domain.money import parse_amount

from .types import MCPError


def object_id(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or any(c.isspace() for c in value):
        raise MCPError("Invalid MCP object ID")
    return value


def timestamp(value: object) -> datetime:
    if not isinstance(value, str) or len(value) <= 10:
        raise MCPError("Invalid MCP timestamp")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise MCPError("Invalid MCP timestamp") from None


def money_object(data: object) -> dict:
    if not isinstance(data, dict):
        raise MCPError("Invalid MCP money response")
    object_id(data.get("id"))
    if not isinstance(data.get("status"), str) or not isinstance(data.get("amount"), dict):
        raise MCPError("Invalid MCP money response")
    return data


def refund_object(data: object) -> dict:
    row = money_object(data)
    object_id(row.get("payment_id"))
    if row["status"] not in {"pending", "succeeded", "canceled"}:
        raise MCPError("Invalid MCP refund status")
    try:
        parse_amount(row["amount"])
    except (ValueError, DecimalException):
        raise MCPError("Invalid MCP refund amount") from None
    return row


def refund_page(data: object) -> dict:
    page = page_object(data)
    if page.get("next_cursor") == "":
        raise MCPError("Invalid MCP refund cursor")
    for item in page["items"]:
        refund_object(item)
    return page


def invoice_payment_id(invoice: dict) -> str | None:
    details = invoice.get("payment_details")
    if details is None:
        return None
    if not isinstance(details, dict):
        raise MCPError("Invalid MCP invoice payment details")
    return object_id(details["id"]) if "id" in details else None


def page_object(data: object) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise MCPError("Invalid MCP list")
    if any(not isinstance(item, dict) for item in data["items"]):
        raise MCPError("Invalid MCP item")
    cursor = data.get("next_cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise MCPError("Invalid MCP cursor")
    return data


def valid_receipt(row: dict) -> bool:
    try:
        object_id(row.get("id"))
    except MCPError:
        return False
    items = row.get("items")
    return (
        row.get("type") in ("payment", "refund")
        and row.get("status") in ("pending", "succeeded", "canceled")
        and isinstance(items, list) and bool(items) and all(_valid_receipt_item(item) for item in items)
    )


def _valid_receipt_item(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    description, amount = item.get("description"), item.get("amount")
    quantity, vat = item.get("quantity"), item.get("vat_code")
    return (
        isinstance(description, str) and bool(description.strip()) and len(description) <= 128
        and isinstance(amount, dict) and isinstance(amount.get("value"), str)
        and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", amount["value"]) is not None
        and isinstance(amount.get("currency"), str) and re.fullmatch(r"[A-Z]{3}", amount["currency"]) is not None
        and type(quantity) in (float, int) and quantity > 0
        and (type(quantity) is int or isfinite(quantity))
        and type(vat) is int and 1 <= vat <= 12
    )
