import asyncio
import logging
import re
from datetime import datetime, timedelta
from decimal import DecimalException

from sqlalchemy import or_, select

from master_kassa.bot.texts import money
from master_kassa.config import SERVICE_TIME
from master_kassa.db.models import (
    Approval, AuditLog, Business, Client, PaymentOp, RefundOp, SavedPaymentMethod, WorkOrder, now, utc,
)
from master_kassa.db.repositories import locked_order, notify, participant_id
from master_kassa.domain.money import parse_amount
from master_kassa.domain.states import OperationStatus, OrderStatus, Purpose
from master_kassa.mcp.arguments import matches_operation
from master_kassa.mcp.responses import invoice_payment_id, money_object, object_id, valid_receipt
from master_kassa.mcp.types import MCPError
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.billing import failed_checkout_details, schedule_link
from master_kassa.services.claims import Claims
from master_kassa.services.extra_work import (
    CONSENT_HANDOFF, CONSENT_REMINDER, DRAFT, ExtraWork, consent_evening_cutoff, status, tell,
)
from master_kassa.services.orders import FlowError
from master_kassa.services.payment_observation import checkout_metadata, record_payment_observation

logger = logging.getLogger(__name__)
TERMINAL_RECEIPTS = ("succeeded", "canceled")
REFUND_NO_RECEIPT = "not_applicable"
REFUND_CLOCK_SKEW = timedelta(minutes=2)
REFUND_MATCH_WINDOW = timedelta(minutes=10)
RESERVATION_TIMEOUT = timedelta(minutes=10)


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
        for name, handler in self._tick_handlers():
            try:
                await handler()
            except Exception as exc:
                logger.error("poll_handler_failed handler=%s type=%s", name, type(exc).__name__)

    def _tick_handlers(self):
        return (
            ("consent_reminders", self._poll_consent_reminders),
            ("payments", self._poll_payments),
            ("refunds", self._poll_refunds),
        )

    async def _poll_consent_reminders(self):
        async with self.sessions() as session:
            drafts = (await session.execute(select(Approval.work_order_id, Approval.id).join(WorkOrder).where(
                WorkOrder.business_id == self.business_id, WorkOrder.status != OrderStatus.CLOSED,
                WorkOrder.closed_at.is_(None), Approval.type == DRAFT, Approval.consent_reminder_at <= now(),
            ).order_by(Approval.consent_reminder_at, Approval.id))).all()
        for order_id, draft_id in drafts:
            try:
                while await self._queue_consent_reminder(order_id, draft_id):
                    pass
            except Exception as exc:
                logger.warning("consent_reminder_unavailable draft_id=%s type=%s", draft_id, type(exc).__name__)

    def _consent_reminder_times(self, draft):
        settings = self.guard.consent_settings
        started = datetime.fromisoformat(draft.details["consent_requested_at"])
        first, second = (started + timedelta(minutes=minutes) for minutes in settings.consent_reminder_minutes)
        evening = utc(datetime.combine(started.astimezone(SERVICE_TIME).date(), settings.consent_evening_time,
                                       SERVICE_TIME))
        times = {"first": first, "second": second}
        if second <= consent_evening_cutoff(started) and second < evening:
            times["evening"] = evening
        sent = draft.details.get("consent_evening_sent_at")
        deadline = started + timedelta(hours=3)
        times["handoff"] = min(deadline, datetime.fromisoformat(sent)) if sent else deadline
        return times

    async def _queue_consent_reminder(self, order_id, draft_id):
        async with self.sessions.begin() as session:
            order = await locked_order(session, order_id)
            draft = await session.get(Approval, draft_id)
            if (order.status == OrderStatus.CLOSED or order.closed_at is not None
                    or draft.details["state"] != "awaiting" or draft.details.get("consent_answered")
                    or draft.consent_reminder_at is None or utc(draft.consent_reminder_at) > now()):
                return False
            queued = draft.details.get("consent_reminders", [])
            times = {slot: at for slot, at in self._consent_reminder_times(draft).items() if slot not in queued}
            slot = min(times, key=times.get, default=None)
            if slot is None or times[slot] > now():
                draft.consent_reminder_at = times.get(slot)
                return False
            target = f"{draft.id}.{draft.details['offer_version']}"
            if slot == "handoff":
                await tell(session, order, order.master_tg_id, f"{CONSENT_HANDOFF}:{target}",
                           "Клиент не ответил: позвоните ему.", role="master", consent_offer=target,
                           consent_slot=slot)
            else:
                client = await session.get(Client, order.client_id)
                await tell(session, order, client.tg_id, f"{CONSENT_REMINDER}:{target}:{slot}",
                           f"Если будет удобно, посмотрите смету допработ на {money(draft.amount)}. "
                           "Можно ответить на это сообщение или выбрать кнопку.",
                           role="client", buttons=ExtraWork.offer_buttons(target), offer=target,
                           consent_offer=target, consent_slot=slot)
            status(draft, "awaiting", consent_reminders=[*queued, slot])
            draft.consent_reminder_at = min((at for other, at in times.items() if other != slot), default=None)
            return True

    async def _poll_payments(self):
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
        await self._poll_operations(PaymentOp, payments, self._payment)

    async def _poll_refunds(self):
        async with self.sessions() as session:
            refunds = list(await session.scalars(select(RefundOp).join(
                WorkOrder, WorkOrder.id == RefundOp.work_order_id
            ).where(
                WorkOrder.business_id == self.business_id,
                or_(
                    (RefundOp.status == OperationStatus.RESERVED) & (RefundOp.created_at <= now() - RESERVATION_TIMEOUT),
                    (RefundOp.status == OperationStatus.UNKNOWN) & RefundOp.refund_id.is_(None),
                    RefundOp.refund_id.is_not(None) & or_(
                        RefundOp.status == OperationStatus.PENDING,
                        (RefundOp.status == OperationStatus.SUCCEEDED) & or_(
                            RefundOp.receipt_status.is_(None), RefundOp.receipt_status.not_in(TERMINAL_RECEIPTS),
                        ),
                        (RefundOp.status == OperationStatus.CANCELED) & or_(
                            RefundOp.receipt_status.is_(None),
                            (RefundOp.receipt_status == REFUND_NO_RECEIPT)
                            & RefundOp.result["claim_cancellation_handled"].as_boolean().is_not(True),
                        ),
                    ),
                ),
            ).order_by(RefundOp.id)))
        await self._poll_operations(RefundOp, refunds, self._refund)

    @staticmethod
    async def _poll_operations(model, operations, handler):
        for operation in operations:
            try:
                await handler(operation)
            except Exception as exc:
                logger.warning("poll_result_unavailable model=%s id=%s type=%s",
                               model.__name__, operation.id, type(exc).__name__)

    def _verify(self, data, object_id, amount, *, invoice=False):
        money_object(data)
        if data.get("id") != object_id or parse_amount(data["amount"]) != amount:
            raise MCPError("Unexpected operation identity or amount")
        parse_status = self.guard.invoice_status_of if invoice else self.guard.payment_status_of
        return parse_status(data)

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
            status = self._verify(invoice, operation.invoice_id, operation.amount, invoice=True)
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
            if operation.purpose == Purpose.DIAGNOSTICS and operation.reconciled_at is None:
                await self._apply_payment(operation, status, payment_id, payment, None, checkout=checkout)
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
                            if row.get("type") == receipt_type and valid_receipt(row)
                            and all(key not in row or row[key] == value
                                    for key, value in filters.items() if key != "cursor"))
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
            metadata = checkout_metadata(checkout or payment, invoice=bool(operation.invoice_id))
            record_payment_observation(operation, status, {**payment, **metadata})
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
                    await self._payment_succeeded(session, order, client, operation, payment)
                    operation.reconciled_at = now()
                if receipt:
                    operation.receipt_status = receipt["status"]
                await self._receipt_notices(session, order, client, operation, receipt)

    async def _payment_succeeded(self, session, order, client, operation, payment):
        if operation.purpose == Purpose.DIAGNOSTICS and order.status == OrderStatus.ACCEPTED:
            await self._save_card(session, client, payment)
            order.status = OrderStatus.DIAGNOSTICS_PAID
            await notify(session, order, client.tg_id, "diagnostics_paid_client", str(operation.id),
                         amount=str(operation.amount))
            await notify(session, order, order.master_tg_id, "diagnostics_paid_master", str(operation.id),
                         amount=str(operation.amount))
        elif operation.purpose == Purpose.FINAL and order.status == OrderStatus.DONE:
            order.status = OrderStatus.PAID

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
    async def _receipt_notices(session, order, client, operation, receipt, *, client_summary=None):
        key = str(operation.id)
        details = {"purpose": operation.purpose, "amount": str(operation.amount)}
        if operation.receipt_status == "succeeded":
            await notify(session, order, order.master_tg_id, "paid_master", key, **details)
            items = [
                {"description": item["description"], "quantity": item["quantity"], "price": item["amount"]["value"]}
                for item in operation.receipt["items"]
            ]
            client_details = {"summary": client_summary} if client_summary is not None else {}
            await notify(session, order, client.tg_id, "paid_client", key, **details, **client_details,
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
                     **failed_checkout_details(operation, method))

    async def _unresolved(self, observed):
        if observed.status == OperationStatus.RESERVED and now() - utc(observed.created_at) < RESERVATION_TIMEOUT:
            return
        try:
            recovered = await self._find_operation(observed)
            operation = await self._attach_result(observed, recovered) if recovered is not None else None
        except (MCPError, ValueError, DecimalException, KeyError, TypeError):
            recovered = None
        if recovered is not None:
            if operation is not None:
                await self._payment(operation, recovered=recovered)
            return
        async with self.sessions.begin() as session:
            order = await locked_order(session, observed.work_order_id)
            operation = await session.get(PaymentOp, observed.id, with_for_update=True)
            if (operation.idempotency_key == observed.idempotency_key
                    and operation.status in (OperationStatus.UNKNOWN, OperationStatus.RESERVED)):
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
        identifier = submitted_id or operation.candidate_provider_id or stored_id
        if identifier is None:
            if invoice:
                return None
            identifier = await self._find_payment_id(operation)
            if identifier is None:
                return None
        object_id(identifier)
        get = self.guard.get_invoice if invoice else self.guard.get_payment
        record = await get(identifier, order_id=operation.work_order_id)
        status = self._verify(record, identifier, operation.amount, invoice=invoice)
        if not matches_operation(record, operation.idempotency_key):
            raise MCPError("Provider result lacks the order's operation key")
        if invoice and status == OperationStatus.SUCCEEDED and not invoice_payment_id(record):
            raise MCPError("Invoice is missing its payment")
        if not invoice and status == OperationStatus.CANCELED:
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
            if (operation.idempotency_key != observed.idempotency_key
                    or operation.status not in (OperationStatus.UNKNOWN, OperationStatus.RESERVED)):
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
            operation.candidate_provider_id = None
            operation.result = result
            operation.status = OperationStatus.PENDING
            operation.reconciled_at = None
            reason = "provider_match"
            if actor is not None:
                member = await participant_id(session, order.business_id, actor)
                reason = f"owner_verified:participant:{member}"
            session.add(AuditLog(
                work_order_id=order.id, tool="reconcile_payment", allowed=True,
                reason=reason,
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
        if observed.status == OperationStatus.CANCELED and observed.receipt_status == REFUND_NO_RECEIPT:
            # The old poller recorded confirmed cancellations without reopening the claim.
            async with self.sessions.begin() as session:
                order = await locked_order(session, observed.work_order_id)
                operation = await session.get(RefundOp, observed.id)
                await self._refund_notices(session, order, operation, OperationStatus.CANCELED, None)
            return
        if observed.status in (OperationStatus.UNKNOWN, OperationStatus.RESERVED):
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
        async with self.sessions.begin() as session:
            await locked_order(session, observed.work_order_id)
            operation = await session.get(RefundOp, observed.id, with_for_update=True)
            if operation.idempotency_key != observed.idempotency_key or operation.refund_id is not None:
                return None
            if operation.status == OperationStatus.RESERVED:
                if now() - utc(operation.created_at) < RESERVATION_TIMEOUT:
                    return None
                operation.status = OperationStatus.UNKNOWN
            elif operation.status != OperationStatus.UNKNOWN:
                return None
            payment = await session.get(PaymentOp, observed.payment_op_id)
            approval = await session.get(Approval, observed.approval_id)
        description = self._refund_description(approval.details)
        found = await self._find_refund(observed, payment.payment_id, description)
        async with self.sessions.begin() as session:
            order = await locked_order(session, observed.work_order_id)
            operation = await session.get(RefundOp, observed.id, with_for_update=True)
            if (operation.idempotency_key != observed.idempotency_key
                    or operation.status != OperationStatus.UNKNOWN or operation.refund_id is not None):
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
        if status == OperationStatus.CANCELED and (operation.result or {}).get("claim_cancellation_handled"):
            return
        approval = await session.get(Approval, operation.approval_id)
        business = await session.get(Business, order.business_id)
        client = await session.get(Client, order.client_id)
        claim_id = approval.details.get("claim_id")
        claim = await session.get(Approval, claim_id) if claim_id is not None else None
        recipients = set(business.owner_tg_ids)
        client_recipient = claim.actor_tg_id if claim else client.tg_id
        recipients.add(client_recipient)
        for recipient in recipients:
            role = "client" if recipient == client_recipient else "owner"
            await notify(session, order, recipient, "refund_status", f"{operation.id}:{status}:{recipient}",
                         role=role, claim_id=claim_id, amount=str(operation.amount), status=status)
            if finalized_receipt:
                await notify(session, order, recipient, "refund_receipt", f"{operation.id}:{recipient}",
                             role=role, claim_id=claim_id, status=finalized_receipt["status"],
                             fiscal=finalized_receipt.get("fiscal_document_number"))
        if status == OperationStatus.CANCELED:
            await Claims.reopen_canceled_refund(session, order, business, claim, approval)
            operation.result = {**(operation.result or {}), "claim_cancellation_handled": True}
