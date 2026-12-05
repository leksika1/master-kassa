import asyncio
import logging
import re
from datetime import timedelta
from decimal import DecimalException

from sqlalchemy import or_, select

from master_kassa.db.models import (
    AuditLog, Business, Client, PaymentOp, RefundOp, SavedPaymentMethod, WorkOrder, now, utc,
)
from master_kassa.db.repositories import locked_order, notify
from master_kassa.domain.money import parse_amount
from master_kassa.domain.states import OperationStatus, OrderStatus, Purpose
from master_kassa.mcp.arguments import matches_operation
from master_kassa.mcp.responses import invoice_payment_id, money_object, object_id
from master_kassa.mcp.types import MCPError
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.billing import card_key, schedule_link
from master_kassa.services.orders import FlowError

logger = logging.getLogger(__name__)
TERMINAL_RECEIPTS = ("succeeded", "canceled")


class Poller:
    def __init__(self, sessions, guard: RulesGuard, business_id: int,
                 *, interval: float = 5, reminder_hours: float = 24):
        self.sessions, self.guard, self.business_id = sessions, guard, business_id
        self.interval = interval
        self.reminder_after = timedelta(hours=reminder_hours)

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as exc:
                logger.error("poll_iteration_failed type=%s", type(exc).__name__)
            await asyncio.sleep(self.interval)

    async def tick(self) -> None:
        async with self.sessions() as session:
            payments = list(await session.scalars(select(PaymentOp).join(
                WorkOrder, WorkOrder.id == PaymentOp.work_order_id
            ).where(
                WorkOrder.business_id == self.business_id,
                or_(
                    PaymentOp.status == OperationStatus.PENDING,
                    PaymentOp.status == OperationStatus.RESERVED,
                    PaymentOp.status == OperationStatus.UNKNOWN,
                    PaymentOp.status == OperationStatus.SUCCEEDED,
                ),
                or_(PaymentOp.reconciled_at.is_(None), PaymentOp.receipt_status.is_(None),
                    PaymentOp.receipt_status.not_in(TERMINAL_RECEIPTS)),
            ).order_by(PaymentOp.id)))
            refunds = list(await session.scalars(select(RefundOp).join(
                WorkOrder, WorkOrder.id == RefundOp.work_order_id
            ).where(
                WorkOrder.business_id == self.business_id,
                RefundOp.status.in_((OperationStatus.PENDING, OperationStatus.SUCCEEDED)),
                or_(RefundOp.receipt_status.is_(None), RefundOp.receipt_status.not_in(TERMINAL_RECEIPTS)),
            ).order_by(RefundOp.id)))
        for model, operations, handler in ((PaymentOp, payments, self._payment), (RefundOp, refunds, self._refund)):
            for operation in operations:
                try:
                    await handler(operation)
                except (MCPError, ValueError, DecimalException, KeyError, TypeError) as exc:
                    logger.warning("poll_result_unavailable model=%s id=%s type=%s",
                                   model.__name__, operation.id, type(exc).__name__)

    def _verify(self, data, object_id, amount):
        money_object(data)
        if data.get("id") != object_id or parse_amount(data["amount"]) != amount:
            raise MCPError("Unexpected operation identity or amount")
        return self.guard.status_of(data)

    async def _payment(self, operation, *, recovered=None):
        if operation.status in (OperationStatus.UNKNOWN, OperationStatus.RESERVED):
            await self._unresolved(operation)
            return
        args = {"order_id": operation.work_order_id}
        payment_id = operation.payment_id
        payment = {}
        checkout = {}
        if operation.invoice_id:
            invoice = recovered or await self.guard.get_invoice(operation.invoice_id, **args)
            status = self._verify(invoice, operation.invoice_id, operation.amount)
            checkout = invoice
            invoice_payment = invoice_payment_id(invoice)
            if invoice_payment:
                if payment_id and payment_id != invoice_payment:
                    raise MCPError("Invoice payment changed")
                payment_id = invoice_payment
            if not payment_id and status == OperationStatus.SUCCEEDED:
                raise MCPError("Invoice is missing its payment")
        else:
            status = OperationStatus.PENDING
        if payment_id:
            payment = (recovered if recovered and not operation.invoice_id
                       else await self.guard.get_payment(payment_id, **args))
            payment_status = self._verify(payment, payment_id, operation.amount)
            if not operation.invoice_id:
                checkout = payment
            if operation.invoice_id and payment_status == OperationStatus.CANCELED:
                # The same invoice may still be payable after an attempt is canceled.
                if status == OperationStatus.SUCCEEDED:
                    raise MCPError("Successful invoice has a canceled payment")
                payment_id = operation.payment_id
            else:
                status = payment_status
        receipt = None
        if status == OperationStatus.SUCCEEDED:
            try:
                receipt = await self._receipt(operation.work_order_id, payment_id=payment_id)
            except MCPError:
                logger.warning("receipt_unavailable operation_id=%s", operation.id)
        await self._apply_payment(operation, status, payment_id, payment, receipt, checkout=checkout)

    async def _receipt(self, order_id, **filters):
        seen = set()
        matching = []
        receipt_type = "refund" if "refund_id" in filters else "payment"
        while True:
            page = await self.guard.get_receipts(order_id=order_id, limit=100, **filters)
            matching.extend(row for row in page["items"]
                            if row.get("type") == receipt_type
                            and all(row.get(key) == value for key, value in filters.items() if key != "cursor"))
            cursor = page.get("next_cursor")
            if not cursor:
                break
            if cursor in seen:
                raise MCPError("Repeated receipt cursor")
            seen.add(cursor)
            filters["cursor"] = cursor
        for status in ("succeeded", "pending", "canceled"):
            match = next((row for row in matching if row.get("status") == status), None)
            if match is not None:
                return match
        return None

    async def _apply_payment(self, observed, status, payment_id, payment, receipt, *, checkout=None):
        async with self.sessions.begin() as session:
            order = await locked_order(session, observed.work_order_id)
            operation = await session.get(PaymentOp, observed.id)
            if operation.status == OperationStatus.CANCELED or (
                operation.status == OperationStatus.SUCCEEDED and status != OperationStatus.SUCCEEDED
            ):
                return
            if operation.receipt_status in TERMINAL_RECEIPTS:
                return
            client = await session.get(Client, order.client_id)
            if payment_id and status == OperationStatus.SUCCEEDED:
                if (operation.payment_id and operation.payment_id != payment_id) or (
                    operation.invoice_id and await session.scalar(select(PaymentOp.id).where(
                        PaymentOp.payment_id == payment_id, PaymentOp.id != operation.id,
                    ))
                ):
                    raise MCPError("The provider payment belongs to a different operation")
                operation.payment_id = payment_id
            operation.status = status
            if status == OperationStatus.CANCELED:
                await self._payment_failed(session, order, client, operation)
            elif status == OperationStatus.PENDING:
                url = self.guard.checkout_url(checkout or {})
                if url and not self.guard.checkout_url(operation.result or {}):
                    field = "url" if operation.invoice_id else "confirmation_url"
                    operation.result = {**(operation.result or {}), field: url}
                await schedule_link(session, order, client, operation)
                await self._remind(session, order, client, operation)
            elif status == OperationStatus.SUCCEEDED:
                if operation.reconciled_at is None:
                    operation.reconciled_at = now()
                    if operation.purpose == Purpose.DIAGNOSTICS and order.status == OrderStatus.ACCEPTED:
                        await self._save_card(session, client, payment)
                        order.status = OrderStatus.DIAGNOSTICS_PAID
                    elif operation.purpose == Purpose.FINAL and order.status == OrderStatus.DONE:
                        order.status = OrderStatus.PAID
                if receipt:
                    operation.receipt_status = receipt["status"]
                await self._receipt_notices(session, order, client, operation, receipt)

    @staticmethod
    async def _save_card(session, client, payment) -> None:
        info = payment.get("payment_method")
        info = info if isinstance(info, dict) else {}
        method_id = payment.get("payment_method_id") or (info.get("id") if info.get("saved") is True else None)
        if not isinstance(method_id, str) or not 1 <= len(method_id) <= 128 or info.get("saved") is False:
            return
        card = info.get("card")
        last4 = (card.get("last4") if isinstance(card, dict) else None) or payment.get("card_last4")
        title = info.get("title") or payment.get("payment_method_title")
        if not (isinstance(last4, str) and re.fullmatch(r"[0-9]{4}", last4)):
            masked = re.search(r"[*•]+\s*([0-9]{4})\b", title or "") if isinstance(title, str) else None
            last4 = masked[1] if masked else None
        method = await session.scalar(select(SavedPaymentMethod).where(SavedPaymentMethod.client_id == client.id))
        if method is None:
            method = SavedPaymentMethod(client_id=client.id)
            session.add(method)
        method.payment_method_id = method_id
        method.last4 = last4
        method.title = f"Карта *{last4}" if last4 else "Сохранённый способ оплаты"

    @staticmethod
    async def _receipt_notices(session, order, client, operation, receipt):
        key = str(operation.id)
        details = {"purpose": operation.purpose, "amount": str(operation.amount)}
        if operation.receipt_status == "succeeded":
            await notify(session, order, order.master_tg_id, "paid_master", key, **details)
            items = [
                {"description": item["description"], "quantity": item["quantity"], "price": item["amount"]["value"]}
                for item in operation.receipt["items"]
            ]
            await notify(session, order, client.tg_id, "paid_client", key, **details,
                         fiscal=receipt.get("fiscal_document_number"), items=items)
        elif operation.receipt_status == "canceled":
            await notify(session, order, order.master_tg_id, "receipt_failed", key, **details)
            await notify(session, order, client.tg_id, "receipt_failed_client", key, **details)

    async def _remind(self, session, order, client, operation):
        at = now()
        if at - utc(operation.created_at) >= 3 * self.reminder_after:
            await notify(session, order, order.master_tg_id, "overdue", str(operation.id), purpose=operation.purpose)
        elif at - utc(operation.reminded_at or operation.created_at) >= self.reminder_after:
            url = self.guard.checkout_url(operation.result or {})
            if url:
                await notify(session, order, client.tg_id, "reminder",
                             f"{operation.id}:{at.isoformat()}", url=url, operation_id=operation.id,
                             purpose=operation.purpose)
                operation.reminded_at = at

    @staticmethod
    async def _payment_failed(session, order, client, operation):
        key = str(operation.id)
        method = await session.scalar(select(SavedPaymentMethod).where(SavedPaymentMethod.client_id == client.id))
        await notify(session, order, order.master_tg_id, "payment_failed_master", key, purpose=operation.purpose)
        await notify(session, order, client.tg_id, "payment_failed_client", key,
                     operation_id=operation.id, purpose=operation.purpose, mode=operation.mode,
                     amount=str(operation.amount), last4=method.last4 if method else None,
                     card=card_key(method) if method else None)

    async def _unresolved(self, observed):
        if observed.status == OperationStatus.RESERVED and now() - utc(observed.created_at) < timedelta(minutes=10):
            return
        try:
            recovered = await self._find_operation(observed)
        except (MCPError, ValueError, DecimalException, KeyError, TypeError):
            recovered = None
        if recovered is not None:
            operation = await self._attach_result(observed, recovered)
            if operation is not None:
                await self._payment(operation, recovered=recovered)
            return
        async with self.sessions.begin() as session:
            order = await locked_order(session, observed.work_order_id)
            operation = await session.get(PaymentOp, observed.id, with_for_update=True)
            if operation.status in (OperationStatus.UNKNOWN, OperationStatus.RESERVED):
                operation.status = OperationStatus.UNKNOWN
                await notify(session, order, order.master_tg_id, "provider_unknown", str(operation.id),
                             purpose=operation.purpose, operation_key=operation.idempotency_key)
                business = await session.get(Business, order.business_id)
                for actor in business.owner_tg_ids:
                    await notify(session, order, actor, "owner_reconciliation", f"{operation.id}:{actor}",
                                 operation_id=operation.id, operation_key=operation.idempotency_key,
                                 purpose=operation.purpose, mode=operation.mode, amount=str(operation.amount))

    async def _find_operation(self, operation, submitted_id: str | None = None) -> dict | None:
        invoice = operation.mode == "invoice"
        stored_id = operation.invoice_id if invoice else operation.payment_id
        if stored_id is not None and submitted_id not in (None, stored_id):
            raise MCPError("Different provider object already recorded")
        identifier = stored_id or submitted_id
        if identifier is None:
            if invoice:
                return None
            identifier = await self._find_payment_id(operation)
            if identifier is None:
                return None
        object_id(identifier)
        get = self.guard.get_invoice if invoice else self.guard.get_payment
        record = await get(identifier, order_id=operation.work_order_id)
        status = self._verify(record, identifier, operation.amount)
        if stored_id is None and not matches_operation(record, operation.idempotency_key):
            raise MCPError("Provider result lacks the order's operation key")
        if invoice and status == OperationStatus.SUCCEEDED and not invoice_payment_id(record):
            raise MCPError("Invoice is missing its payment")
        if submitted_id is not None and stored_id is None and not invoice and status == OperationStatus.CANCELED:
            if await self._find_payment_id(operation) != identifier:
                raise MCPError("Canceled payment could not be reconciled uniquely")
        return record

    async def _find_payment_id(self, operation) -> str | None:
        filters = {"created_at_gte": (utc(operation.created_at) - timedelta(minutes=5)).isoformat(),
                   "limit": 100}
        seen, matching = set(), set()
        for _ in range(20):
            page = await self.guard.get_payments_list(**filters)
            for row in page["items"]:
                if matches_operation(row, operation.idempotency_key):
                    matching.add(object_id(row.get("id")))
            cursor = page.get("next_cursor")
            if not cursor:
                if len(matching) > 1:
                    raise MCPError("Multiple payments have the same operation key")
                return next(iter(matching), None)
            if cursor in seen:
                raise MCPError("Repeated payment cursor")
            seen.add(cursor)
            filters["next_cursor"] = cursor
        raise MCPError("Payment reconciliation exceeded its search range")

    async def _attach_result(self, observed, record, *, actor: int | None = None):
        invoice = observed.mode == "invoice"
        tool = "create_invoice" if invoice else "create_payment"
        result = self.guard._result(tool, record, observed.amount, None)
        async with self.sessions.begin() as session:
            order = await locked_order(session, observed.work_order_id)
            operation = await session.get(PaymentOp, observed.id, with_for_update=True)
            if operation.status not in (OperationStatus.UNKNOWN, OperationStatus.RESERVED):
                return None
            if actor is not None:
                business = await session.get(Business, order.business_id)
                if order.business_id != self.business_id or actor not in business.owner_tg_ids:
                    raise FlowError("Сверка доступна владельцу этого сервиса.")
            field = PaymentOp.invoice_id if invoice else PaymentOp.payment_id
            identifier = result["id"]
            existing = getattr(operation, field.key)
            if (existing and existing != identifier) or await session.scalar(select(PaymentOp.id).where(
                field == identifier, PaymentOp.id != operation.id,
            )):
                raise MCPError("The provider object belongs to a different operation")
            setattr(operation, field.key, identifier)
            operation.result = result
            operation.status = OperationStatus.PENDING
            operation.reconciled_at = None
            session.add(AuditLog(
                work_order_id=order.id, tool="reconcile_payment", allowed=True,
                reason="provider_match" if actor is None else f"owner_verified:{actor}",
            ))
            return operation

    async def reconcile_for_owner(self, operation_id: int, actor: int, provider_id: str) -> str:
        async with self.sessions() as session:
            business = await session.get(Business, self.business_id)
            if actor not in business.owner_tg_ids:
                raise FlowError("Сверка доступна владельцу этого сервиса.")
            operation = await session.scalar(select(PaymentOp).join(WorkOrder).where(
                PaymentOp.id == operation_id, WorkOrder.business_id == self.business_id,
                PaymentOp.status == OperationStatus.UNKNOWN,
            ))
        if operation is None:
            raise FlowError("Операция для сверки не найдена.")
        try:
            record = await self._find_operation(operation, provider_id)
            attached = await self._attach_result(operation, record, actor=actor)
            if attached is not None:
                await self._payment(attached, recovered=record)
        except (MCPError, ValueError, DecimalException, KeyError, TypeError):
            raise FlowError("ЮKassa не подтвердила сопоставление. Проверьте ID и код операции.") from None
        async with self.sessions() as session:
            return (await session.get(PaymentOp, operation_id)).status

    async def _refund(self, observed):
        result = await self.guard.get_refund(observed.refund_id, order_id=observed.work_order_id)
        status = self._verify(result, observed.refund_id, observed.amount)
        receipt = (await self._receipt(observed.work_order_id, refund_id=observed.refund_id)
                   if status == OperationStatus.SUCCEEDED else None)
        async with self.sessions.begin() as session:
            await locked_order(session, observed.work_order_id)
            operation = await session.get(RefundOp, observed.id)
            if operation.receipt_status not in TERMINAL_RECEIPTS and (
                operation.status != OperationStatus.SUCCEEDED or status == OperationStatus.SUCCEEDED
            ):
                operation.status = status
                if receipt:
                    operation.receipt_status = receipt["status"]
