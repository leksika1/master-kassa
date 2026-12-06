from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import DecimalException
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from master_kassa.db.models import AuditLog
from master_kassa.domain.states import OrderStatus
from master_kassa.mcp.types import MCPError
from master_kassa.services.analytics import Analytics, Period, Report
from master_kassa.services.owner_mcp import OwnerMCP

from .owner_scope import OwnerScope

PaymentStatus = Literal["pending", "waiting_for_capture", "succeeded", "canceled"]
ReceiptStatus = Literal["pending", "succeeded", "canceled"]
Outcome = Literal["approved", "declined"]
ObjectId = Annotated[str, Field(min_length=1, max_length=128)]


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Dates(Parameters):
    start: date = Field(description="First day inclusive, YYYY-MM-DD, Moscow time")
    end: date = Field(description="Last day exclusive, YYYY-MM-DD, Moscow time")

    @model_validator(mode="after")
    def validate_period(self):
        if self.start.year < 1900 or not 1 <= (self.end - self.start).days <= 3660:
            raise ValueError("Invalid date range")
        return self


class Orders(Dates):
    status: OrderStatus | None = None


class ExtraWork(Dates):
    status: Outcome


class Consents(Dates):
    outcome: Outcome | None = None


class Unpaid(Parameters):
    older_than_days: int = Field(strict=True, ge=0, le=3650)


class Revenue(Dates):
    purpose: Literal["diagnostics", "extra", "final"] | None = None
    group_by: Literal["category", "master"] | None = None
    category: str | None = Field(default=None, min_length=1, max_length=128)


class Payments(Dates):
    status: PaymentStatus | None = None


class Refunds(Dates):
    status: ReceiptStatus | None = None
    payment_id: ObjectId | None = None


class Receipts(Dates):
    status: ReceiptStatus | None = None
    payment_id: ObjectId | None = None
    refund_id: ObjectId | None = None

    @model_validator(mode="after")
    def validate_filters(self):
        if self.payment_id and self.refund_id:
            raise ValueError("Select one operation type")
        return self


class ById(Parameters):
    object_id: ObjectId = Field(description="YooKassa object ID from the question or an earlier tool result")


@dataclass(frozen=True)
class Tool:
    description: str
    parameters: type[Parameters]
    query: Callable[..., Awaitable[Report]]


class ToolFailure(ValueError):
    pass


class ToolDenied(ToolFailure):
    pass


class ScopeMismatch(ToolFailure):
    pass


class OwnerTools:
    def __init__(self, analytics: Analytics, provider: OwnerMCP, at: datetime):
        self.sessions, self.at = analytics.sessions, at
        self._categories = frozenset(analytics.categories.values()) | {"Без категории"}
        self._tools = {
            "work_orders": Tool("Orders opened in a period, optionally by current status.", Orders, analytics.work_orders),
            "extra_work": Tool("Approved or declined extra-work line items by decision date. "
                               "For extra-work revenue use revenue with purpose extra.", ExtraWork, analytics.extra_work),
            "consents": Tool("Recorded approvals and declines by decision date. Excludes inconclusive replies.",
                             Consents, analytics.consents),
            "unpaid": Tool("Outstanding order obligations strictly older than N days, with link status separately.",
                           Unpaid, analytics.unpaid),
            "refunds_by_reason": Tool("Completed refunds by reason, period of creation.",
                                      Dates, analytics.refunds_by_reason),
            "revenue": Tool("Gross successful payments grouped by provider payment date or reconciliation date. "
                            "Totals, counts, average check and breakdown by category or master. "
                            "For diagnostics set purpose to diagnostics.", Revenue, analytics.revenue),
            "voice_to_payment_link": Tool("Average seconds and sample count from master voice to sent payment link.",
                                          Dates, analytics.voice_to_payment_link),
            "unpaid_reminders": Tool("Client reminders and overdue alerts to masters queued by the payment poller.",
                                     Dates, analytics.unpaid_reminders),
            "get_payments_list": Tool("YooKassa payments by creation date and optional status.", Payments,
                                      provider.get_payments_list),
            "get_payment": Tool("Status and amount of one known YooKassa payment.", ById, provider.get_payment),
            "get_refunds_list": Tool("YooKassa refunds by creation date, status, or linked payment ID.",
                                     Refunds, provider.get_refunds_list),
            "get_refund": Tool("Status and amount of one known YooKassa refund.", ById, provider.get_refund),
            "get_receipts": Tool("YooKassa receipts by creation date. Returns counts of canceled, pending and "
                                 "registered receipts and the combined problem count. Omit status for all counts.",
                                 Receipts, provider.get_receipts),
            "get_invoice": Tool("Status and amount of one known YooKassa invoice.", ById, provider.get_invoice),
        }

    def schema(self) -> list[dict]:
        return [{"type": "function", "function": {
            "name": name, "description": tool.description, "parameters": tool.parameters.model_json_schema(),
        }} for name, tool in self._tools.items()]

    @staticmethod
    def model_data(name: str, data: dict) -> dict:
        if name == "unpaid":
            return {key: value for key, value in data.items() if key != "orders"}
        if name == "refunds_by_reason":
            return {key: value for key, value in data.items() if key != "reasons"}
        if name == "revenue":
            return {"by_time": {
                key: {field: value for field, value in bucket.items() if field != "groups"}
                for key, bucket in data["by_time"].items()
            }}
        return data

    async def _audit(self, name: str, allowed: bool, reason: str) -> None:
        async with self.sessions.begin() as session:
            session.add(AuditLog(tool=name, allowed=allowed, reason=reason))

    async def execute(self, name: str, arguments: str, *, scope: OwnerScope | None = None) -> Report:
        tool = self._tools.get(name)
        if tool is None:
            await self._audit("owner_qa_tool", False, "read_tool_not_allowed")
            raise ToolDenied("Запрещено. Доступны только инструменты чтения из списка.")
        try:
            if len(arguments) > 4000:
                raise ValueError("Arguments too long")
            params = tool.parameters.model_validate_json(arguments)
            if isinstance(params, Revenue) and params.category is not None and params.category not in self._categories:
                raise ValueError("Unknown catalog category")
        except (ValidationError, ValueError):
            await self._audit(name, False, "invalid_analytics_filters")
            raise ToolFailure("Неверные параметры. Проверьте схему инструмента.") from None
        values = params.model_dump()
        if scope is not None and not scope.allows(name, values):
            await self._audit(name, False, "report_scope_mismatch")
            raise ScopeMismatch("Параметры отчёта расходятся с вопросом.")
        if isinstance(params, Dates):
            values["period"] = Period(values.pop("start"), values.pop("end"))
        if isinstance(params, Unpaid):
            values["at"] = self.at
        await self._audit(name, True, "owner_analytics")
        try:
            return await tool.query(**values)
        except (MCPError, ValueError, TypeError, KeyError, DecimalException):
            raise ToolFailure("Данные недоступны для такого запроса.") from None
