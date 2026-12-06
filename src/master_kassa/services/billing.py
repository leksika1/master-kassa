from decimal import Decimal
from hashlib import sha256

from sqlalchemy import func, select

from master_kassa.db.models import Approval, Client, ClientLimit, EstimateLine, PaymentOp, SavedPaymentMethod, now
from master_kassa.db.repositories import (
    approval_for_event, contact_of, locked_order, notify, order_lines, queue_order_card, snapshot,
)
from master_kassa.domain.estimate import total_amount
from master_kassa.domain.money import MAX_AMOUNT, rub
from master_kassa.domain.receipt import receipt_for
from master_kassa.domain.states import ConsentType, LineStatus, OperationStatus, OrderStatus, Purpose
from master_kassa.rules.consent import HumanAction, from_action
from master_kassa.rules.errors import GuardViolation
from master_kassa.rules.guard import Charge, NON_CANCELED, RulesGuard

from .orders import FlowError, Orders


async def schedule_link(session, order, client, operation) -> None:
    details = await checkout_details(session, order, operation)
    if details is not None:
        await notify(session, order, client.tg_id, "checkout", str(operation.id), **details)


async def checkout_details(session, order, operation):
    url = RulesGuard.checkout_url(operation.result or {})
    if not url or operation.status != OperationStatus.PENDING:
        return None
    limit = await session.get(ClientLimit, order.id) if operation.purpose == Purpose.DIAGNOSTICS else None
    details = {"url": url, "operation_id": operation.id, "purpose": operation.purpose,
               "amount": str(operation.amount), "limit_version": limit.consent_id if limit else 0}
    if operation.purpose == Purpose.FINAL:
        lines = await order_lines(session, order.id, EstimateLine.approval_id == operation.master_approval_id)
        details["items"] = _final_items(lines)
    return details


def _final_items(lines):
    return [{"name": row.name, "quantity": str(row.quantity), "amount": str(row.total)} for row in lines]


def failed_checkout_details(operation, method):
    return {"operation_id": operation.id, "purpose": operation.purpose, "mode": operation.mode,
            "amount": str(operation.amount), "last4": method.last4 if method else None,
            "card": card_key(method) if method else None}


def card_key(method) -> str:
    return sha256(method.payment_method_id.encode()).hexdigest()[:16]


class LimitOutdated(FlowError):
    pass


def _ensure_limit_editable(order):
    if order.status in {OrderStatus.DONE, OrderStatus.PAID, OrderStatus.CLOSED}:
        raise FlowError("Для этого заказа лимит больше нельзя изменить.")


class Billing:
    def __init__(self, orders: Orders, guard: RulesGuard):
        self.orders, self.guard, self.sessions = orders, guard, orders.sessions

    async def checkout_view(self, session, order, client):
        purpose = {OrderStatus.ACCEPTED: Purpose.DIAGNOSTICS, OrderStatus.DONE: Purpose.FINAL}.get(order.status)
        if purpose is None:
            return None, {}
        operation = await session.scalar(select(PaymentOp).where(
            PaymentOp.work_order_id == order.id, PaymentOp.purpose == purpose,
        ).order_by(PaymentOp.id.desc()).limit(1))
        if operation is not None and operation.status in NON_CANCELED:
            details = await checkout_details(session, order, operation)
            return ("checkout", details) if details else ("checkout_processing", {})
        method = await self._method(session, client.id)
        if operation is not None and operation.status == OperationStatus.CANCELED:
            return "payment_failed_client", failed_checkout_details(operation, method)
        if purpose == Purpose.FINAL:
            lines = await self._base_lines(session, order)
            return "final_offer", await self._final_offer(session, order, lines, method)
        consent = await self._latest_client_consent(session, order, purpose)
        if consent is None or order.diagnostics_done_at is not None:
            line = await self.orders.diagnostic_line(session, order)
            return "diagnostics_offer", {"amount": str(line.total), "welcome": consent is None}
        return "diagnostics_waiting", {}

    @staticmethod
    async def _final_offer(session, order, lines, method):
        totals = await session.execute(select(PaymentOp.purpose, func.sum(PaymentOp.amount)).where(
            PaymentOp.work_order_id == order.id, PaymentOp.status == OperationStatus.SUCCEEDED,
            PaymentOp.purpose.in_((Purpose.DIAGNOSTICS, Purpose.EXTRA)),
        ).group_by(PaymentOp.purpose))
        paid = {purpose: total for purpose, total in totals}
        return {"amount": str(total_amount([snapshot(row) for row in lines])),
                "last4": method.last4 if method else None, "card": card_key(method) if method else None,
                "items": _final_items(lines),
                "diagnostics_paid": str(paid.get(Purpose.DIAGNOSTICS, 0)),
                "extra_paid": str(paid.get(Purpose.EXTRA, 0))}

    async def diagnostics_ready(self, order_id: int, action: HumanAction):
        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, action.actor)
            if order.status != OrderStatus.ACCEPTED:
                raise FlowError("Диагностика уже оплачена.")
            line = await self.orders.diagnostic_line(session, order)
            if line.approval_id is None:
                approval = from_action(order, action, ConsentType.MASTER_ESTIMATE, Purpose.DIAGNOSTICS, line.total)
                session.add(approval)
                await session.flush()
                line.approval_id, line.status = approval.id, LineStatus.DONE
                order.diagnostics_done_at = now()
            consent = await self._latest_client_consent(session, order, Purpose.DIAGNOSTICS)
            if consent is None:
                client = await session.get(Client, order.client_id)
                await notify(session, order, client.tg_id, "diagnostics_offer", "ready", amount=str(line.total))
                return None
            if await self._active(session, order, Purpose.DIAGNOSTICS):
                return None
        return await self._issue(order_id, Purpose.DIAGNOSTICS, consent.id, "link")

    async def accept_checkout(self, order_id: int, action: HumanAction):
        async with self.sessions.begin() as session:
            order, _ = await self.orders.client_order(session, order_id, action.actor)
            if order.status != OrderStatus.ACCEPTED:
                return None
            line = await self.orders.diagnostic_line(session, order)
            consent = await self._latest_client_consent(session, order, Purpose.DIAGNOSTICS)
            if consent is None:
                consent = from_action(order, action, ConsentType.CLIENT_PAYMENT, Purpose.DIAGNOSTICS,
                                      line.total, mode="link")
                invoice_action = HumanAction(action.actor, action.message_id, action.event_key + ":invoice", action.text)
                session.add_all([consent, from_action(
                    order, invoice_action, ConsentType.CLIENT_PAYMENT, Purpose.FINAL,
                    None, mode="invoice", standing=True,
                )])
                await session.flush()
            ready = line.approval_id is not None
        if ready:
            return await self._issue(order_id, Purpose.DIAGNOSTICS, consent.id, "link")
        return None

    async def limit_version(self, order_id: int, actor: int) -> int:
        async with self.sessions.begin() as session:
            order, _ = await self.orders.client_order(session, order_id, actor)
            _ensure_limit_editable(order)
            limit = await session.get(ClientLimit, order.id)
            return limit.consent_id if limit else 0

    async def set_limit(self, order_id: int, action: HumanAction, amount: Decimal, *,
                        expected_version: int | None = None, prompt_id: int | None = None):
        if not amount.is_finite() or not 0 <= amount <= MAX_AMOUNT or amount != rub(amount):
            raise FlowError("Введите неотрицательную сумму с точностью до копеек.")
        async with self.sessions.begin() as session:
            order, _ = await self.orders.client_order(session, order_id, action.actor)
            _ensure_limit_editable(order)
            if await approval_for_event(session, order.id, ConsentType.CLIENT_LIMIT, action.event_key):
                return
            limit = await session.get(ClientLimit, order.id)
            actual_version = limit.consent_id if limit else 0
            if expected_version is not None and actual_version != expected_version:
                raise LimitOutdated("Настройки лимита уже изменились. Используйте новые кнопки.")
            grant = from_action(order, action, ConsentType.CLIENT_LIMIT, Purpose.EXTRA, amount,
                                unlimited=False)
            if prompt_id is not None:
                grant.details = {**grant.details, "prompt_id": prompt_id, "limit_version": expected_version}
            session.add(grant)
            await session.flush()
            if limit is None:
                limit = ClientLimit(work_order_id=order.id)
                session.add(limit)
            limit.amount, limit.consent_id, limit.unlimited = amount, grant.id, False

    async def finish_work(self, order_id: int, action: HumanAction):
        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, action.actor)
            if order.status not in {OrderStatus.IN_PROGRESS, OrderStatus.DONE}:
                raise FlowError("Сначала подтвердите смету и начните работы.")
            lines = await self._base_lines(session, order)
            if not lines:
                raise FlowError("У заказа нет подтверждённой сметы.")
            if order.status == OrderStatus.IN_PROGRESS:
                order.status, order.done_at = OrderStatus.DONE, now()
                for row in lines:
                    row.status = LineStatus.DONE
                await queue_order_card(session, order.id, None, existing_only=True)
            if await self._active(session, order, Purpose.FINAL):
                return None
            client = await session.get(Client, order.client_id)
            method = await self._method(session, client.id)
            consent = await self._latest_client_consent(session, order, Purpose.FINAL, standing=True)
            if method is not None or consent is None:
                await notify(session, order, client.tg_id, "final_offer", "initial",
                             **await self._final_offer(session, order, lines, method))
                return None
        return await self._issue(order_id, Purpose.FINAL, consent.id, "invoice")

    async def choose_checkout(self, order_id, action, purpose, mode, *, card=None, retry_of=None):
        async with self.sessions.begin() as session:
            order, client = await self.orders.client_order(session, order_id, action.actor)
            existing = await approval_for_event(session, order.id, ConsentType.CLIENT_PAYMENT, action.event_key)
            if existing is not None:
                if existing.purpose != purpose or existing.details["mode"] != mode:
                    raise FlowError("Подтверждение относится к другой операции.")
                approval = existing
            else:
                if mode not in {"card", "link", "invoice"}:
                    raise FlowError("Неизвестный способ оплаты.")
                if purpose == Purpose.DIAGNOSTICS and mode == "link" and order.status == OrderStatus.ACCEPTED:
                    expected = [await self.orders.diagnostic_line(session, order)]
                elif purpose == Purpose.FINAL and order.status == OrderStatus.DONE:
                    expected = await self._base_lines(session, order)
                else:
                    raise FlowError("Эта оплата сейчас недоступна.")
                if not expected or expected[0].approval_id is None:
                    raise FlowError("Мастер ещё не отметил работы выполненными.")
                if retry_of is not None:
                    previous = await session.get(PaymentOp, retry_of)
                    if (previous is None or previous.work_order_id != order.id or previous.purpose != purpose
                            or previous.status != OperationStatus.CANCELED):
                        raise FlowError("Предыдущий платёж ещё не отменён.")
                elif purpose == Purpose.DIAGNOSTICS:
                    raise FlowError("Повтор оплаты доступен после отмены предыдущего платежа.")
                if await self._active(session, order, purpose):
                    raise GuardViolation("active")
                method_id = None
                if mode == "card":
                    method = await self._method(session, client.id)
                    if method is None or card_key(method) != card:
                        raise FlowError("Карта изменилась. Выберите оплату по ссылке.")
                    method_id = method.payment_method_id
                approval = from_action(
                    order, action, ConsentType.CLIENT_PAYMENT, purpose,
                    total_amount([snapshot(row) for row in expected]), mode=mode,
                    master_approval_id=expected[0].approval_id, payment_method_id=method_id,
                )
                session.add(approval)
                await session.flush()
        return await self._issue(order_id, purpose, approval.id, mode)

    async def fake_pay(self, order_id: int, actor: int, operation_id: int, provider) -> None:
        async with self.sessions.begin() as session:
            order, _ = await self.orders.client_order(session, order_id, actor)
            operation = await session.get(PaymentOp, operation_id)
            if operation is None or operation.work_order_id != order.id or not operation.result:
                raise FlowError("Платёжная ссылка недоступна.")
            external_id = operation.invoice_id or operation.payment_id
        try:
            provider.pay(external_id)
        except (KeyError, ValueError):
            raise FlowError("Платёжная ссылка больше не действует.") from None

    async def _issue(self, order_id, purpose, consent_id, mode):
        async with self.sessions.begin() as session:
            order = await locked_order(session, order_id)
            client = await session.get(Client, order.client_id)
            rows = ([await self.orders.diagnostic_line(session, order)] if purpose == Purpose.DIAGNOSTICS
                    else await self._base_lines(session, order))
            lines = [snapshot(row) for row in rows]
            master_id = rows[0].approval_id
            command = Charge(order_id, purpose, consent_id, master_id, total_amount(lines),
                             receipt_for(lines, contact_of(client), order.tax_system_code), mode)
        result = (await self.guard.create_invoice(command) if mode == "invoice"
                  else await self.guard.create_payment(command))
        async with self.sessions.begin() as session:
            order = await locked_order(session, order_id)
            operation = await session.scalar(select(PaymentOp).where(
                PaymentOp.work_order_id == order_id, PaymentOp.purpose == purpose,
                PaymentOp.approval_id == consent_id,
            ))
            parse_status = self.guard.invoice_status_of if mode == "invoice" else self.guard.payment_status_of
            if parse_status(result) == OperationStatus.PENDING:
                await schedule_link(session, order, client, operation)
        return result

    @staticmethod
    async def _active(session, order, purpose):
        return await session.scalar(select(PaymentOp.id).where(
            PaymentOp.work_order_id == order.id, PaymentOp.purpose == purpose,
            PaymentOp.status.in_(NON_CANCELED),
        ).limit(1))

    @staticmethod
    async def _base_lines(session, order):
        return await order_lines(session, order.id, EstimateLine.revision == order.revision,
                                 EstimateLine.revision > 0, EstimateLine.kind == "base",
                                 EstimateLine.status.in_((LineStatus.APPROVED, LineStatus.DONE)))

    @staticmethod
    async def _method(session, client_id):
        return await session.scalar(select(SavedPaymentMethod).where(SavedPaymentMethod.client_id == client_id))

    @staticmethod
    async def _latest_client_consent(session, order, purpose, standing=False):
        approvals = await session.scalars(select(Approval).where(
            Approval.work_order_id == order.id, Approval.type == ConsentType.CLIENT_PAYMENT,
            Approval.purpose == purpose,
        ).order_by(Approval.id.desc()))
        return next((approval for approval in approvals
                     if not standing or approval.details.get("standing") is True), None)

    # TODO(phase-2): derive one limit-backed approval per completed extra estimate.
    # TODO(phase-3): build a whole-line refund draft and record owner confirmation.
