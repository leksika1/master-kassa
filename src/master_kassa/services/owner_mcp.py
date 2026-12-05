from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import select

from master_kassa.db.models import PaymentOp, RefundOp, WorkOrder, utc
from master_kassa.db.session import Sessions
from master_kassa.domain.money import parse_amount
from master_kassa.mcp.types import MCPError, Page
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.analytics import DETAIL_LIMIT, ZERO, Period, Report, details, label, money

PAGE_LIMIT = 100
MAX_PAGES = 100
STATUS_LABELS = {
    "pending": "ожидает", "waiting_for_capture": "ожидает подтверждения", "succeeded": "успешно",
    "canceled": "отменён", "paid": "оплачен", "unpaid": "не оплачен", "expired": "истёк",
}


async def pages(read: Callable[..., Awaitable[Page]], cursor_key: str, **filters) -> list[dict]:
    found: dict[str, dict] = {}
    seen: set[str] = set()
    cursor = {}
    for _ in range(MAX_PAGES):
        page = await read(limit=PAGE_LIMIT, **filters, **cursor)
        if not isinstance(page.get("items"), list):
            raise MCPError("Missing list items")
        for item in page["items"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                raise MCPError("Invalid list item")
            found.setdefault(item["id"], item)
        value = page.get("next_cursor")
        if value is None or value == "":
            return list(found.values())
        if not isinstance(value, str) or value in seen:
            raise MCPError("Invalid or repeated cursor")
        seen.add(value)
        cursor = {cursor_key: value}
    raise MCPError("Too many result pages")


def date_filters(period: Period) -> dict[str, str]:
    start, end = period.bounds
    return {"created_at_gte": start.isoformat(), "created_at_lte": (end - timedelta(microseconds=1)).isoformat()}


def in_period(row: dict, period: Period) -> bool:
    # Receipts can omit created_at. The provider filters their creation time, not registration time.
    if "created_at" not in row:
        return True
    start, end = period.bounds
    return start <= utc(datetime.fromisoformat(row["created_at"])) < end


def status_of(row: dict) -> str:
    status = row.get("status")
    if status not in STATUS_LABELS:
        raise MCPError("Unknown provider status")
    return status


class OwnerMCP:
    def __init__(self, sessions: Sessions, business_id: int, guard: RulesGuard):
        self.sessions, self.business_id, self.guard = sessions, business_id, guard

    async def _order_ids(self, model, column, object_id: str | None = None) -> dict[str, int]:
        query = select(column, model.work_order_id).join(WorkOrder).where(
            WorkOrder.business_id == self.business_id, column.is_not(None),
        )
        if object_id is not None:
            query = query.where(column == object_id)
        async with self.sessions() as session:
            return dict((await session.execute(query)).all())

    async def get_payments_list(self, period: Period, status: str | None = None) -> Report:
        ids = await self._order_ids(PaymentOp, PaymentOp.payment_id)
        return await self._money_list("Платежи", self.guard.get_payments_list, ids, period, status)

    async def get_refunds_list(
        self, period: Period, status: str | None = None, payment_id: str | None = None,
    ) -> Report:
        ids = await self._order_ids(RefundOp, RefundOp.refund_id)
        if payment_id is not None and not await self._order_ids(PaymentOp, PaymentOp.payment_id, payment_id):
            raise MCPError("Unknown payment")
        filters = {"payment_id": payment_id} if payment_id else {}
        return await self._money_list("Возвраты", self.guard.get_refunds_list, ids, period, status, **filters)

    async def _money_list(self, title, read, ids, period: Period, status: str | None, **filters) -> Report:
        if status:
            filters["status"] = status
        rows = await pages(read, "next_cursor", **date_filters(period), **filters) if ids else []
        found = [self._money_row(row, ids[row["id"]]) for row in rows
                 if row["id"] in ids and in_period(row, period)
                 and all(row.get(key) == value for key, value in filters.items())]
        counts = dict(Counter(row["status"] for row in found))
        total = sum((row["amount_rub"] for row in found), ZERO)
        breakdown = ", ".join(f"{STATUS_LABELS[key]} — {counts[key]}" for key in sorted(counts))
        summary = f"{title} ЮKassa за период {period.label}: {len(found)} на {money(total)}."
        if breakdown:
            summary += f" Статусы: {breakdown}."
        return Report(
            {"count": len(found), "total_rub": total, "by_status": counts, "items": found[:DETAIL_LIMIT]},
            details(summary, [self._money_text(row) for row in found]),
        )

    async def get_payment(self, object_id: str) -> Report:
        return await self._money_object("Платёж", self.guard.get_payment, PaymentOp, PaymentOp.payment_id, object_id)

    async def get_refund(self, object_id: str) -> Report:
        return await self._money_object("Возврат", self.guard.get_refund, RefundOp, RefundOp.refund_id, object_id)

    async def get_invoice(self, object_id: str) -> Report:
        return await self._money_object("Счёт", self.guard.get_invoice, PaymentOp, PaymentOp.invoice_id, object_id)

    async def _money_object(self, title, read, model, column, object_id: str) -> Report:
        ids = await self._order_ids(model, column, object_id)
        if not ids:
            raise MCPError("Unknown operation")
        row = await read(object_id, order_id=ids[object_id])
        if row.get("id") != object_id:
            raise MCPError("Unexpected provider operation")
        item = self._money_row(row, ids[object_id])
        return Report(item, title + " ЮKassa. " + self._money_text(item))

    @staticmethod
    def _money_row(row: dict, order_id: int) -> dict:
        item = {"id": row["id"], "order_id": order_id, "status": status_of(row),
                "amount_rub": parse_amount(row["amount"])}
        if isinstance(row.get("created_at"), str):
            item["created_at"] = row["created_at"]
        if isinstance(row.get("description"), str) and row["description"].strip():
            item["description"] = label(row["description"])
        return item

    @staticmethod
    def _money_text(row: dict) -> str:
        description = f" · {row['description']}" if "description" in row else ""
        return (f"Заказ №{row['order_id']} · {STATUS_LABELS[row['status']]} · {money(row['amount_rub'])}"
                + description)

    async def get_receipts(
        self, period: Period, status: Literal["pending", "succeeded", "canceled"] | None = None,
        payment_id: str | None = None, refund_id: str | None = None,
    ) -> Report:
        if payment_id and refund_id:
            raise ValueError("Select one operation type")
        payments = await self._order_ids(PaymentOp, PaymentOp.payment_id, payment_id)
        refunds = await self._order_ids(RefundOp, RefundOp.refund_id, refund_id)
        if (payment_id and not payments) or (refund_id and not refunds):
            raise MCPError("Unknown operation")
        filters = {key: value for key, value in {
            "status": status, "payment_id": payment_id, "refund_id": refund_id,
        }.items() if value is not None}
        rows = (await pages(self.guard.get_receipts, "cursor", **date_filters(period), **filters)
                if payments or refunds else [])
        found = []
        for row in rows:
            kind = row.get("type")
            order_id = (refunds.get(row.get("refund_id")) if kind == "refund"
                        else payments.get(row.get("payment_id")) if kind == "payment" else None)
            if order_id is not None and in_period(row, period) and all(
                row.get(key) == value for key, value in filters.items()
            ):
                found.append({"order_id": order_id, "type": kind, "status": status_of(row)})
        counts = Counter(row["status"] for row in found)
        canceled, pending, succeeded = (counts[key] for key in ("canceled", "pending", "succeeded"))
        scope = f" · статус «{STATUS_LABELS[status]}»" if status else ""
        return Report(
            {"count": len(found), "canceled": canceled, "pending": pending, "succeeded": succeeded,
             "problem_count": canceled + pending, "receipts": found[:DETAIL_LIMIT]},
            f"Чеки ЮKassa за период {period.label}{scope}. "
            f"Не зарегистрированы или в обработке: {canceled + pending}. "
            f"Отменено: {canceled}, в обработке: {pending}, зарегистрировано: {succeeded}.",
        )
