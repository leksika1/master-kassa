import logging
from datetime import timedelta

from sqlalchemy import or_, select

from master_kassa.bot.texts import extra_charge_text, money
from master_kassa.db.models import Approval, Notification, PaymentOp, WorkOrder, now
from master_kassa.db.repositories import approval_for_event, notify, snapshot
from master_kassa.domain.states import ConsentType, OperationStatus, OrderStatus, Purpose
from master_kassa.rules.errors import GuardViolation
from master_kassa.rules.extra_limit import RESERVATION_PREFIX
from master_kassa.rules.guard import RulesGuard
from master_kassa.workers.poller import Poller

from .extra_work import DRAFT, NOTICE, audit, items_text, limit_balance, status, tell
from .orders import FlowError

logger = logging.getLogger(__name__)
NOT_SENT_RETRY_DELAY = timedelta(minutes=1)


class ExtraWorkGuard(RulesGuard):
    async def _reserve_charge(self, session, order, command):
        operation, arguments = await super()._reserve_charge(session, order, command)
        if command.purpose == Purpose.EXTRA and command.mode == "link":
            arguments["save_payment_method"] = "optional"
            master = await session.get(Approval, command.master_approval_id)
            reservation = await approval_for_event(
                session, order.id, ConsentType.CLIENT_LIMIT, f"{RESERVATION_PREFIX}{master.details.get('draft_id')}",
            )
            if (reservation is not None and reservation.amount == command.amount
                    and reservation.details.get("master_approval_id") == master.id):
                operation.limit_consent_id = reservation.details.get("limit_consent_id")
        return operation, arguments


class ExtraWorkPoller(Poller):
    def __init__(self, extra, business_id, *, claims=None, **kwargs):
        super().__init__(extra.sessions, extra.guard, business_id, **kwargs)
        self.extra, self.claims = extra, claims

    def _tick_handlers(self):
        handlers = (*super()._tick_handlers(), ("extra_payments", self.recover_extra_payments))
        if self.claims is not None:
            handlers += (("claims", self.claims.recover_investigations),)
        return handlers

    async def recover_extra_payments(self):
        # A recorded completion can survive a restart or a confirmed pre-send failure.
        retry_before = now() - NOT_SENT_RETRY_DELAY
        async with self.sessions() as session:
            drafts = (await session.execute(select(Approval.work_order_id, Approval.id).join(WorkOrder).where(
                WorkOrder.business_id == self.business_id, WorkOrder.status != OrderStatus.CLOSED,
                Approval.type == DRAFT, Approval.details["state"].as_string() == "done",
                ~select(PaymentOp.id).where(
                    PaymentOp.work_order_id == Approval.work_order_id, PaymentOp.purpose == Purpose.EXTRA,
                    PaymentOp.approval_id == Approval.details["consent_id"].as_integer(),
                    or_(PaymentOp.status != OperationStatus.NOT_SENT, PaymentOp.created_at > retry_before),
                ).exists(),
            ))).all()
        for order_id, draft_id in drafts:
            try:
                await self.extra.issue(order_id, draft_id)
            except (GuardViolation, FlowError, ValueError) as exc:
                logger.warning("extra_payment_waiting draft_id=%s type=%s", draft_id, type(exc).__name__)

    async def _payment_failed(self, session, order, client, operation):
        if operation.purpose != Purpose.EXTRA:
            return await super()._payment_failed(session, order, client, operation)
        master = await session.get(Approval, operation.master_approval_id)
        if master is None or "draft_id" not in master.details:
            return await super()._payment_failed(session, order, client, operation)
        draft = await self.extra._get_draft(session, order, master.details["draft_id"])
        if operation.mode == "card":
            await self.extra.card_canceled(session, order, client, draft, operation)
            if draft.details["mode"] == "link" and draft.details["state"] == "done":
                await tell(session, order, client.tg_id, f"canceled-card:{operation.id}",
                           "Списание за допработы отменено. Пришлём ссылку на оплату.")
        elif order.status != OrderStatus.CLOSED and draft.details["consent_id"] == operation.approval_id:
            status(draft, "link_canceled")
            await tell(session, order, client.tg_id, f"canceled-link:{operation.id}",
                       f"Ссылка на оплату допработ ({money(operation.amount)}) больше не действует.",
                       buttons=[("Получить новую ссылку", "x_retry", str(operation.id))])
            audit(session, order, "canceled_link_waiting_for_client")
        await tell(session, order, order.master_tg_id, f"canceled:{operation.id}",
                   f"ЮKassa отменила платёж за допработы на {money(operation.amount)}.")

    async def _payment_succeeded(self, session, order, client, operation, payment):
        await super()._payment_succeeded(session, order, client, operation, payment)
        if operation.purpose == Purpose.EXTRA and operation.mode == "link" and payment:
            await self._save_card(session, client, payment)

    async def _receipt_notices(self, session, order, client, operation, receipt):
        if operation.purpose != Purpose.EXTRA:
            return await super()._receipt_notices(session, order, client, operation, receipt)
        summary_due = operation.mode == "card" and operation.limit_consent_id is not None
        receipt_status = operation.receipt_status or "pending"
        key = f"extra-receipt:{operation.id}"
        if summary_due and receipt_status != "pending":
            pending = await session.scalar(select(Notification.id).where(
                Notification.key == f"{order.id}:{NOTICE}:{key}:pending:0",
            ))
            summary_due = pending is None
        if receipt_status == "succeeded" and not summary_due:
            return await super()._receipt_notices(session, order, client, operation, receipt)
        master = await session.get(Approval, operation.master_approval_id)
        if master is None or "draft_id" not in master.details:
            return await super()._receipt_notices(session, order, client, operation, receipt)
        draft = await self.extra._get_draft(session, order, master.details["draft_id"])
        if summary_due:
            return await self._limit_charge_notice(session, order, client, operation, receipt, draft, receipt_status)
        message = ("Проверяем регистрацию чека." if receipt_status == "pending" else
                   "ЮKassa сообщила об ошибке регистрации чека.")
        rows = await self.extra._rows(session, order, draft)
        await tell(session, order, client.tg_id, f"{key}:{receipt_status}",
                   f"Допработы оплачены. {message}\n{items_text(snapshot(row) for row in rows)}")
        if receipt_status == "canceled":
            await notify(session, order, order.master_tg_id, "receipt_failed", str(operation.id),
                         purpose=operation.purpose, amount=str(operation.amount))

    async def _limit_charge_notice(self, session, order, client, operation, receipt, draft, receipt_status):
        balance = await limit_balance(session, order, client)
        reason = draft.details.get("master_notes", {}).get("reason") or draft.details["finding"]
        rows = await self.extra._rows(session, order, draft)
        text = extra_charge_text(operation.amount, balance.available, receipt_status, reason,
                                 items_text(snapshot(row) for row in rows),
                                 fiscal=(receipt or {}).get("fiscal_document_number"))
        if receipt_status == "succeeded":
            return await super()._receipt_notices(session, order, client, operation, receipt, client_summary=text)
        await tell(session, order, client.tg_id, f"extra-receipt:{operation.id}:{receipt_status}", text)
        if receipt_status == "canceled":
            await notify(session, order, order.master_tg_id, "receipt_failed", str(operation.id),
                         purpose=operation.purpose, amount=str(operation.amount))
