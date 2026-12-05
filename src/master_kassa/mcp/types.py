from typing import Literal, Protocol, TypedDict


ReadTool = Literal["get_payment", "get_payments_list", "get_invoice", "get_refund",
                   "get_refunds_list", "get_receipts"]
WriteTool = Literal["create_payment", "create_invoice", "create_refund"]
READ_TOOLS = frozenset(("get_payment", "get_payments_list", "get_invoice", "get_refund",
                        "get_refunds_list", "get_receipts"))


class Amount(TypedDict):
    value: str
    currency: Literal["RUB"]


class MoneyResult(TypedDict, total=False):
    id: str
    amount: Amount
    status: str
    url: str
    confirmation_url: str
    confirmation: dict
    payment_details: dict
    payment_method_id: str
    payment_method: dict | str
    payment_id: str
    card_last4: str
    payment_method_title: str


class ReceiptResult(TypedDict, total=False):
    id: str
    type: str
    status: str
    payment_id: str
    refund_id: str
    fiscal_document_number: str


class DateFilters(TypedDict, total=False):
    created_at_gte: str
    created_at_lte: str
    status: str
    limit: int


class PaymentFilters(DateFilters, total=False):
    payment_method: str
    next_cursor: str


class RefundFilters(DateFilters, total=False):
    payment_id: str
    next_cursor: str


class Page(TypedDict, total=False):
    items: list[dict]
    next_cursor: str


class MCPError(RuntimeError):
    """The provider did not return a usable response."""


class MCPNotSent(MCPError):
    """The money-moving tool was never invoked."""


class MCPTransport(Protocol):
    async def request(self, tool: ReadTool | WriteTool, arguments: dict) -> dict: ...
