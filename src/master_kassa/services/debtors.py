from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import String, cast, func, select
from sqlalchemy.orm import aliased

from master_kassa.db.models import Approval, Asset, Business, Client, Notification, PaymentOp, WorkOrder, now, utc
from master_kassa.db.repositories import approval_for_event, locked_order
from master_kassa.domain.money import parse_amount
from master_kassa.domain.states import ConsentType, OperationStatus, OrderStatus, Purpose
from master_kassa.mcp.responses import invoice_payment_id
from master_kassa.mcp.types import MCPError
from master_kassa.rules.consent import HumanAction, from_action, recorded
from master_kassa.rules.errors import GuardViolation
from master_kassa.rules.guard import Charge, RulesGuard
from master_kassa.services.orders import FlowError
from master_kassa.services.payment_observation import checkout_metadata, provider_time

PREVIEW_TYPE = "owner_debtor_preview"
REMINDER_KIND = "owner_debtor_reminder"
QUIET_KIND = "debtor_quiet"
COOLDOWN = timedelta(hours=24)
APPROVED_ORDERS = (OrderStatus.ESTIMATE_CONFIRMED, OrderStatus.IN_PROGRESS, OrderStatus.DONE)


@dataclass(frozen=True)
class DebtPayment:
    operation: PaymentOp
    due_at: datetime

    @property
    def identity(self) -> str:
        row = self.operation
        return f"{row.purpose}:{row.master_approval_id}:{row.amount:.2f}"


@dataclass(frozen=True)
class Debtor:
    order_id: int
    client_id: int
    recipient: int
    client: str
    asset: str
    payments: list[DebtPayment]

    @property
    def amount(self) -> Decimal:
        return sum((payment.operation.amount for payment in self.payments), Decimal(0))

    def overdue(self, at: datetime) -> int:
        return max(0, (at - min(payment.due_at for payment in self.payments)).days)


@dataclass(frozen=True)
class Preview:
    id: int
    debtors: list[Debtor]
    at: datetime


@dataclass(frozen=True)
class PaymentRoute:
    operation: PaymentOp
    url: str | None = None
    retry: str | None = None


@dataclass(frozen=True)
class Reminder:
    debtor: Debtor
    routes: list[PaymentRoute]

    @property
    def recipient(self) -> int:
        return self.debtor.recipient


@dataclass(frozen=True)
class ReminderResult:
    sent: int
    failed: int


class ReminderSendError(Exception):
    pass


class RecipientUnavailable(ReminderSendError):
    pass


class Debtors:
    def __init__(self, sessions, business_id: int, guard: RulesGuard):
        self.sessions, self.business_id, self.guard = sessions, business_id, guard

    async def _require_owner(self, session, actor: int) -> None:
        business = await session.get(Business, self.business_id)
        if business is None or actor not in business.owner_tg_ids:
            raise FlowError("Команда доступна владельцу.")

    async def _candidates(self, session, at: datetime, order_id: int | None = None,
                          *, for_delivery: bool = False) -> list[Debtor]:
        quiet_order = aliased(WorkOrder)
        quiet = select(Notification.id).join(quiet_order, quiet_order.id == Notification.work_order_id).where(
            quiet_order.business_id == self.business_id,
            Notification.recipient == Client.tg_id, Notification.kind == QUIET_KIND,
        ).exists()
        checkout_sent = select(Notification.delivered_at).where(
            Notification.key == cast(WorkOrder.id, String) + ":checkout:" + cast(PaymentOp.id, String),
            Notification.recipient == Client.tg_id, Notification.delivered_at <= at,
        ).scalar_subquery()
        statement = (select(WorkOrder, Client, Asset.description, PaymentOp, checkout_sent)
                     .join(Client, Client.id == WorkOrder.client_id)
                     .join(Asset, (Asset.id == WorkOrder.asset_id) & (Asset.client_id == Client.id))
                     .join(PaymentOp, PaymentOp.work_order_id == WorkOrder.id)
                     .where(WorkOrder.business_id == self.business_id, Client.business_id == self.business_id,
                            WorkOrder.status != OrderStatus.CLOSED, Client.tg_id > 0,
                            PaymentOp.created_at <= at, ~quiet)
                     .order_by(WorkOrder.id, PaymentOp.created_at, PaymentOp.id))
        if order_id is not None:
            statement = statement.where(WorkOrder.id == order_id)
        if for_delivery:
            recent = select(Notification.id).where(
                Notification.work_order_id == WorkOrder.id, Notification.kind == REMINDER_KIND,
                func.coalesce(Notification.delivered_at, Notification.created_at) > at - COOLDOWN,
            ).exists()
            statement = statement.where(~recent)

        debtors = {}
        attempts = defaultdict(list)
        for order, client, asset, operation, sent_at in (await session.execute(statement)).all():
            purpose = operation.purpose
            if purpose == Purpose.DIAGNOSTICS and not (
                order.diagnostics_done_at and order.status == OrderStatus.ACCEPTED
            ):
                continue
            if purpose == Purpose.FINAL and order.status not in APPROVED_ORDERS:
                continue
            if purpose not in (Purpose.DIAGNOSTICS, Purpose.FINAL, Purpose.EXTRA):
                continue
            debtors.setdefault(order.id, Debtor(order.id, client.id, client.tg_id, client.name, asset, []))
            master = operation.master_approval_id if purpose == Purpose.EXTRA else None
            attempts[order.id, purpose, master].append((operation, sent_at))

        for (order_id, purpose, _), history in attempts.items():
            if any(row.status == OperationStatus.SUCCEEDED for row, _ in history):
                continue
            latest, _ = history[-1]
            sent_dates = [utc(sent_at) for row, sent_at in history
                          if sent_at is not None and self.guard.checkout_url(row.result or {})]
            if sent_dates or purpose == Purpose.FINAL and latest.status == OperationStatus.PENDING:
                due_at = min(sent_dates, default=utc(history[0][0].created_at))
                debtors[order_id].payments.append(DebtPayment(latest, due_at))
        return [debtor for debtor in debtors.values() if debtor.payments]

    async def count(self) -> int:
        async with self.sessions() as session:
            return len(await self._candidates(session, now()))

    async def preview(self, action: HumanAction) -> Preview | None:
        at = now()
        async with self.sessions.begin() as session:
            await self._require_owner(session, action.actor)
            debtors = await self._candidates(session, at)
            if not debtors:
                return None
            anchor = await session.get(WorkOrder, debtors[0].order_id)
            batch = from_action(
                anchor, replace(action, event_key=uuid4().hex), PREVIEW_TYPE, Purpose.FINAL, None,
                orders={str(debtor.order_id): [debtor.client_id, debtor.recipient,
                                              [payment.identity for payment in debtor.payments]]
                        for debtor in debtors},
            )
            session.add(batch)
            await session.flush()
            return Preview(batch.id, debtors, at)

    async def _consume(self, actor: int, preview_id: int, state: str) -> dict | None:
        async with self.sessions.begin() as session:
            await self._require_owner(session, actor)
            if not 0 < preview_id < 2**31:
                return None
            batch = await session.scalar(
                select(Approval).join(WorkOrder).where(
                    Approval.id == preview_id, Approval.type == PREVIEW_TYPE, Approval.actor_tg_id == actor,
                    WorkOrder.business_id == self.business_id,
                ).with_for_update(of=Approval)
            )
            if batch is None or batch.details.get("state") is not None:
                return None
            batch.details = {**batch.details, "state": state}
            return batch.details["orders"]

    async def cancel(self, actor: int, preview_id: int) -> bool:
        return await self._consume(actor, preview_id, "canceled") is not None

    async def confirm(self, actor: int, preview_id: int, send: Callable[[Reminder], Awaitable[None]],
                      *, refresh: Callable[[PaymentOp], Awaitable[None]] | None = None) -> ReminderResult | None:
        orders = await self._consume(actor, preview_id, "confirmed")
        if orders is None:
            return None
        sent = failed = 0
        for order_id, snapshot in orders.items():
            try:
                sent += await self._send_order(actor, preview_id, int(order_id), snapshot, send, refresh)
            except (GuardViolation, MCPError, ReminderSendError):
                failed += 1
        return ReminderResult(sent, failed)

    @staticmethod
    def _matching(candidates: list[Debtor], snapshot: list) -> Debtor | None:
        client_id, recipient, payments = snapshot
        for debtor in candidates:
            if (debtor.client_id, debtor.recipient) != (client_id, recipient):
                continue
            matched = [payment for payment in debtor.payments if payment.identity in payments]
            if matched:
                return replace(debtor, payments=matched)
        return None

    async def _send_order(self, actor, preview_id, order_id, snapshot, send, refresh) -> bool:
        async with self.sessions() as session:
            debtor = self._matching(await self._candidates(session, now(), order_id, for_delivery=True), snapshot)
        if debtor is None:
            return False
        routes = []
        for payment in debtor.payments:
            route = await self._route(payment.operation, debtor.recipient, refresh)
            if route:
                routes.append(route)
        if not routes:
            return False

        async with self.sessions.begin() as session:
            await self._require_owner(session, actor)
            await locked_order(session, order_id)
            debtor = self._matching(await self._candidates(session, now(), order_id, for_delivery=True), snapshot)
            if debtor is None:
                return False
            latest = {payment.operation.id: payment.operation.status for payment in debtor.payments}
            routes = [route for route in routes if latest.get(route.operation.id) == route.operation.status]
            if not routes:
                return False
            attempt = Notification(
                key=f"{order_id}:{REMINDER_KIND}:{preview_id}", work_order_id=order_id,
                recipient=debtor.recipient, recipient_role="client", kind=REMINDER_KIND,
                # The owner callback sends synchronously so it can report Telegram's outcome.
                delivery_uncertain_at=now(), data={"preview_id": preview_id},
            )
            session.add(attempt)
            await session.flush()
        try:
            await send(Reminder(debtor, routes))
        except RecipientUnavailable:
            async with self.sessions.begin() as session:
                session.add(Notification(
                    key=f"{order_id}:{QUIET_KIND}:{preview_id}", work_order_id=order_id,
                    recipient=debtor.recipient, recipient_role="client", kind=QUIET_KIND, delivered_at=now(),
                ))
            raise
        else:
            async with self.sessions.begin() as session:
                current = await session.get(Notification, attempt.id)
                current.delivered_at, current.delivery_uncertain_at, current.delivered_parts = now(), None, 1
        return True

    async def _route(self, operation: PaymentOp, recipient: int, refresh) -> PaymentRoute | None:
        if operation.status == OperationStatus.PENDING:
            status, url = await self._observe(operation)
            if status == OperationStatus.SUCCEEDED:
                return None
            if status == OperationStatus.PENDING and url:
                return PaymentRoute(operation, url=url)
            if status == OperationStatus.CANCELED and refresh is not None:
                await refresh(operation)
                async with self.sessions() as session:
                    operation = await session.get(PaymentOp, operation.id)
        if operation.status != OperationStatus.CANCELED:
            raise ReminderSendError()
        renewed = await self._reissue_invoice(operation, recipient)
        if renewed is not None:
            status, url = await self._observe(renewed)
            if status == OperationStatus.SUCCEEDED:
                return None
            if status == OperationStatus.PENDING and url:
                return PaymentRoute(renewed, url=url)
            raise ReminderSendError()

        if operation.purpose == Purpose.EXTRA and operation.mode == "link":
            return PaymentRoute(operation, retry="x_retry")
        if operation.purpose == Purpose.DIAGNOSTICS:
            return PaymentRoute(operation, retry="retrylink")
        if operation.purpose == Purpose.FINAL:
            return PaymentRoute(operation, retry="retryinv")
        raise ReminderSendError()

    async def _observe(self, operation: PaymentOp) -> tuple[OperationStatus, str | None]:
        order_id = operation.work_order_id
        if operation.invoice_id:
            reference = operation.invoice_id
            observed = await self.guard.get_invoice(reference, order_id=order_id)
            status = self.guard.invoice_status_of(observed)
            payment_id = invoice_payment_id(observed)
            if payment_id:
                if operation.payment_id and operation.payment_id != payment_id:
                    raise MCPError("Invoice payment changed")
                payment = await self.guard.get_payment(payment_id, order_id=order_id)
                self._check_observation(payment, payment_id, operation.amount)
                if self.guard.payment_status_of(payment) == OperationStatus.SUCCEEDED:
                    status = OperationStatus.SUCCEEDED
                elif payment["status"] == "waiting_for_capture":
                    raise ReminderSendError()
        elif operation.payment_id:
            reference = operation.payment_id
            observed = await self.guard.get_payment(reference, order_id=order_id)
            status = self.guard.payment_status_of(observed)
            if observed["status"] == "waiting_for_capture":
                raise ReminderSendError()
        else:
            raise ReminderSendError()
        self._check_observation(observed, reference, operation.amount)
        metadata = {**(operation.result or {}), **checkout_metadata(observed, invoice=bool(operation.invoice_id))}
        expires = provider_time(metadata.get("checkout_expires_at")) or provider_time(metadata.get("expires_at"))
        if metadata.get("checkout_expired") or (expires is not None and expires <= now()):
            return status, None
        return status, self.guard.checkout_url(observed) or self.guard.checkout_url(metadata)

    @staticmethod
    def _check_observation(observed, reference, amount):
        try:
            matches = observed["id"] == reference and parse_amount(observed["amount"]) == amount
        except (KeyError, ValueError, TypeError):
            matches = False
        if not matches:
            raise MCPError("Unexpected operation identity or amount")

    async def _reissue_invoice(self, previous: PaymentOp, recipient: int) -> PaymentOp | None:
        if previous.purpose != Purpose.FINAL or previous.mode != "invoice":
            return None
        async with self.sessions.begin() as session:
            order = await locked_order(session, previous.work_order_id)
            client = await session.get(Client, order.client_id)
            grant = await session.get(Approval, previous.approval_id)
            if not (
                order.business_id == self.business_id and order.status == OrderStatus.DONE
                and client.tg_id == recipient and recorded(grant, order, now()) and grant.actor_tg_id == recipient
                and grant.type == ConsentType.CLIENT_PAYMENT and grant.purpose == Purpose.FINAL
                and grant.details.get("mode") == "invoice" and grant.details.get("standing") is True
                and grant.amount is None
            ):
                return None
            key = f"owner-debtor-invoice:{previous.id}"
            approval = await approval_for_event(session, order.id, ConsentType.CLIENT_PAYMENT, key)
            if approval is None:
                # Keep the evidence and validity of the customer's standing invoice permission.
                approval = Approval(
                    work_order_id=order.id, type=grant.type, purpose=grant.purpose, amount=grant.amount,
                    actor_tg_id=grant.actor_tg_id, tg_message_id=grant.tg_message_id, raw_text=grant.raw_text,
                    event_key=key, created_at=grant.created_at, valid_until=grant.valid_until,
                    details={**grant.details, "classification": "derived",
                             "derived_from": grant.details.get("derived_from", grant.id), "retry_of": previous.id},
                )
                session.add(approval)
                await session.flush()
            charge = Charge(order.id, Purpose.FINAL, approval.id, previous.master_approval_id,
                            previous.amount, previous.receipt, "invoice")
        await self.guard.create_invoice(charge)
        async with self.sessions() as session:
            return await session.scalar(select(PaymentOp).where(
                PaymentOp.work_order_id == charge.order_id, PaymentOp.purpose == charge.purpose,
                PaymentOp.approval_id == charge.approval_id,
            ))
