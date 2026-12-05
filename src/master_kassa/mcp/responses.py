from .types import MCPError


def object_id(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or any(c.isspace() for c in value):
        raise MCPError("Invalid MCP object ID")
    return value


def money_object(data: object) -> dict:
    if not isinstance(data, dict):
        raise MCPError("Invalid MCP money response")
    object_id(data.get("id"))
    if not isinstance(data.get("status"), str) or not isinstance(data.get("amount"), dict):
        raise MCPError("Invalid MCP money response")
    return data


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
