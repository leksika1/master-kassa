import asyncio
import logging
import re
from datetime import datetime, timedelta
from decimal import DecimalException

from sqlalchemy import or_, select

from master_kassa.db.models import Approval, Business, Client, PaymentOp, RefundOp, SavedPaymentMethod, WorkOrder, now, utc
from master_kassa.db.repositories import locked_order, notify
from master_kassa.domain.money import parse_amount
from master_kassa.domain.states import OperationStatus, OrderStatus, Purpose
from master_kassa.mcp.types import MCPError
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.billing import card_key, schedule_link

logger = logging.getLogger(__name__)
TERMINAL_RECEIPTS = ("succeeded", "canceled")
REFUND_NO_RECEIPT = "not_applicable"
REFUND_CLOCK_SKEW = timedelta(minutes=2)
REFUND_MATCH_WINDOW = timedelta(minutes=10)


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
                or_(
                    (RefundOp.status == OperationStatus.UNKNOWN) & RefundOp.refund_id.is_(None),
                    RefundOp.refund_id.is_not(None) & or_(
                        RefundOp.status == OperationStatus.PENDING,
                        (RefundOp.status == OperationStatus.SUCCEEDED) & or_(
                            RefundOp.receipt_status.is_(None), RefundOp.receipt_status.not_in(TERMINAL_RECEIPTS),
                        ),
                        (RefundOp.status == OperationStatus.CANCELED) & RefundOp.receipt_status.is_(None),
                    ),
                ),
            ).order_by(RefundOp.id)))
        for model, operations, handler in ((PaymentOp, payments, self._payment), (RefundOp, refunds, self._refund)):
            for operation in operations:
                try:
                    await handler(operation)
                except (MCPError, ValueError, DecimalException, KeyError, TypeError) as exc:
                    logger.warning("poll_result_unavailable model=%s id=%s type=%s",
                                   model.__name__, operation.id, type(exc).__name__)

    def _verify(self, data, object_id, amount):
        if data.get("id") != object_id or parse_amount(data["amount"]) != amount:
            raise MCPError("Unexpected operation identity or amount")
        return self.guard.status_of(data)

    async def _payment(self, operation):
        if operation.status in (OperationStatus.UNKNOWN, OperationStatus.RESERVED):
            await self._unresolved(operation)
            return
        args = {"order_id": operation.work_order_id}
        payment_id = operation.payment_id
        payment = {}
        if operation.invoice_id:
            invoice = await self.guard.get_invoice(operation.invoice_id, **args)
            status = self._verify(invoice, operation.invoice_id, operation.amount)
            details = invoice.get("payment_details") or {}
            invoice_payment = details.get("id")
            if invoice_payment:
                if payment_id and payment_id != invoice_payment:
                    raise MCPError("Invoice payment changed")
                payment_id = invoice_payment
            if not payment_id and status == OperationStatus.SUCCEEDED:
                raise MCPError("Invoice is missing its payment")
        else:
            status = OperationStatus.PENDING
        if payment_id:
            payment = await self.guard.get_payment(payment_id, **args)
            payment_status = self._verify(payment, payment_id, operation.amount)
            if operation.invoice_id and payment_status == OperationStatus.CANCELED:
                # The same invoice may still be payable after an attempt is canceled.
                payment_id = operation.payment_id
            else:
                status = payment_status
        receipt = None
        if status == OperationStatus.SUCCEEDED:
            try:
                receipt = await self._receipt(operation.work_order_id, payment_id=payment_id)
            except MCPError:
                logger.warning("receipt_unavailable operation_id=%s", operation.id)
        await self._apply_payment(operation, status, payment_id, payment, receipt)

    async def _receipt(self, order_id, **filters):
        seen = set()
        matching = []
        while True:
            page = await self.guard.get_receipts(order_id=order_id, limit=100, **filters)
            matching.extend(row for row in page["items"]
                            if all(row.get(key) == value for key, value in filters.items() if key != "cursor"))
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

    async def _apply_payment(self, observed, status, payment_id, payment, receipt):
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
            operation.status = status
            if payment_id and status == OperationStatus.SUCCEEDED:
                operation.payment_id = payment_id
            if status == OperationStatus.CANCELED:
                await self._payment_failed(session, order, client, operation)
            elif status == OperationStatus.PENDING:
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
        async with self.sessions.begin() as session:
            order = await locked_order(session, observed.work_order_id)
            operation = await session.get(PaymentOp, observed.id, with_for_update=True)
            if operation.status in (OperationStatus.UNKNOWN, OperationStatus.RESERVED):
                operation.status = OperationStatus.UNKNOWN
                operation.reconciled_at = now()
                await notify(session, order, order.master_tg_id, "provider_unknown", str(operation.id),
                             purpose=operation.purpose, operation_key=operation.idempotency_key)

    async def _refund(self, observed):
        if observed.status == OperationStatus.UNKNOWN:
            observed = await self._reconcile_unknown_refund(observed)
            if observed is None:
                return
        result = await self.guard.get_refund(observed.refund_id, order_id=observed.work_order_id)
        status = self.guard.refund_status_of(result)
        if result.get("id") != observed.refund_id or parse_amount(result["amount"]) != observed.amount:
            raise MCPError("Unexpected refund identity or amount")
        try:
            receipt = await self._receipt(observed.work_order_id, refund_id=observed.refund_id)
        except (MCPError, KeyError, TypeError, ValueError):
            receipt = None
            logger.warning("refund_receipt_unavailable operation_id=%s", observed.id)
        async with self.sessions.begin() as session:
            order = await locked_order(session, observed.work_order_id)
            operation = await session.get(RefundOp, observed.id)
            payment = await session.get(PaymentOp, operation.payment_op_id)
            if result.get("payment_id") != payment.payment_id:
                raise MCPError("Unexpected refund payment")
            if operation.status in {OperationStatus.SUCCEEDED, OperationStatus.CANCELED} and operation.status != status:
                return
            operation.status = status
            operation.result = {**(operation.result or {}), "status": status}
            if status == OperationStatus.PENDING:
                return
            receipt_finalized = False
            if status == OperationStatus.CANCELED:
                operation.receipt_status = REFUND_NO_RECEIPT
            elif receipt and operation.receipt_status not in TERMINAL_RECEIPTS:
                operation.receipt_status = receipt["status"]
                receipt_finalized = receipt["status"] in TERMINAL_RECEIPTS
            await self._refund_notices(session, order, operation, status, receipt if receipt_finalized else None)

    async def _reconcile_unknown_refund(self, observed):
        async with self.sessions() as session:
            payment = await session.get(PaymentOp, observed.payment_op_id)
            approval = await session.get(Approval, observed.approval_id)
        description = self._refund_description(approval.details)
        found = await self._find_refund(observed, payment.payment_id, description)
        async with self.sessions.begin() as session:
            order = await locked_order(session, observed.work_order_id)
            operation = await session.get(RefundOp, observed.id, with_for_update=True)
            if operation.status != OperationStatus.UNKNOWN or operation.refund_id is not None:
                return None
            if found:
                match, sent_at = found
                linked = await session.scalar(select(RefundOp.id).where(RefundOp.refund_id == match["id"]))
                ambiguous = not approval.details.get("refund_description_sent") and await self._legacy_refund_conflict(
                    session, operation, description, sent_at,
                )
                if linked is None and not ambiguous:
                    operation.refund_id = match["id"]
                    operation.result = match
                    operation.status = self.guard.refund_status_of(match)
                    self.guard._audit(session, "refund_reconcile", order.id, True, "provider_refund_matched")
                    return operation
            business = await session.get(Business, order.business_id)
            for owner in set(business.owner_tg_ids):
                await notify(session, order, owner, "refund_manual", f"{operation.id}:{owner}",
                             claim_id=approval.details.get("claim_id"), amount=str(operation.amount),
                             operation_key=operation.idempotency_key)
            return None

    @staticmethod
    def _refund_description(details):
        return details.get("refund_description_sent") or details.get("description", "Возврат по заказу")[:250]

    async def _legacy_refund_conflict(self, session, operation, description, sent_at):
        peers = await session.execute(select(RefundOp.created_at, Approval.details).join(
            Approval, Approval.id == RefundOp.approval_id,
        ).where(
            RefundOp.id != operation.id, RefundOp.payment_op_id == operation.payment_op_id,
            RefundOp.amount == operation.amount, RefundOp.refund_id.is_(None),
            RefundOp.status.in_((OperationStatus.RESERVED, OperationStatus.UNKNOWN)),
        ))
        return any(self._refund_description(details) == description
                   and utc(created_at) - REFUND_CLOCK_SKEW <= sent_at <= utc(created_at) + REFUND_MATCH_WINDOW
                   for created_at, details in peers)

    async def _find_refund(self, operation, payment_id, description):
        if not payment_id:
            return None
        created = utc(operation.created_at)
        filters = {
            "payment_id": payment_id, "limit": 100,
            "created_at_gte": (created - REFUND_CLOCK_SKEW).isoformat(),
            "created_at_lte": (created + REFUND_MATCH_WINDOW).isoformat(),
        }
        matches = {}
        cursors = set()
        for _ in range(20):
            page = await self.guard.get_refunds_list(order_id=operation.work_order_id, **filters)
            for row in page["items"]:
                if row.get("payment_id") != payment_id or row.get("description") != description:
                    continue
                try:
                    if parse_amount(row["amount"]) != operation.amount:
                        continue
                    sent_at = datetime.fromisoformat(row["created_at"])
                    if sent_at.tzinfo is None:
                        return None
                    if not created - REFUND_CLOCK_SKEW <= sent_at <= created + REFUND_MATCH_WINDOW:
                        continue
                    result = self.guard._result("create_refund", row, operation.amount, None)
                except (MCPError, KeyError, ValueError, TypeError, DecimalException):
                    return None
                matches[result["id"]] = (result, sent_at)
                if len(matches) > 1:
                    return None
            cursor = page.get("next_cursor")
            if cursor is None:
                return next(iter(matches.values()), None)
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                return None
            cursors.add(cursor)
            filters["next_cursor"] = cursor
        return None

    @staticmethod
    async def _refund_notices(session, order, operation, status, finalized_receipt):
        approval = await session.get(Approval, operation.approval_id)
        business = await session.get(Business, order.business_id)
        client = await session.get(Client, order.client_id)
        claim_id = approval.details.get("claim_id")
        claim = await session.get(Approval, claim_id) if claim_id is not None else None
        recipients = set(business.owner_tg_ids)
        client_recipient = claim.actor_tg_id if claim else client.tg_id
        recipients.add(client_recipient)
        for recipient in recipients:
            await notify(session, order, recipient, "refund_status", f"{operation.id}:{status}:{recipient}",
                         claim_id=claim_id, amount=str(operation.amount), status=status,
                         message=claim.details.get("client_text") if claim and recipient == client_recipient else None)
            if finalized_receipt:
                await notify(session, order, recipient, "refund_receipt", f"{operation.id}:{recipient}",
                             claim_id=claim_id, status=finalized_receipt["status"],
                             fiscal=finalized_receipt.get("fiscal_document_number"))
