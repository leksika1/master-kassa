from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import and_, func, or_, select

from master_kassa.db.models import Approval, Client, EstimateLine, PaymentOp, WorkOrder, utc
from master_kassa.db.session import Sessions
from master_kassa.domain.states import LineStatus, OperationStatus, Purpose
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.payment_observation import provider_time

ObligationKey = tuple[int, Purpose, int | None]


@dataclass(frozen=True)
class Debt:
    order_id: int
    client: str
    purpose: Purpose
    amount: Decimal
    link_status: str
    link_expires_at: datetime | None


def checkout_state(attempt: PaymentOp | None, at: datetime) -> tuple[str, datetime | None]:
    if attempt is None:
        return "not_issued", None
    data = attempt.result or {}
    expires = provider_time(data.get("checkout_expires_at")) or provider_time(data.get("expires_at"))
    if data.get("checkout_expired") is True or data.get("status") == "expired" or (expires and expires <= at):
        return "expired", expires
    if attempt.status == OperationStatus.CANCELED:
        return "canceled", expires
    if attempt.status in (OperationStatus.UNKNOWN, OperationStatus.RESERVED):
        return "unverified", expires
    if RulesGuard.checkout_url(data) is not None:
        return "active", expires
    return "unavailable", expires


async def find_unpaid(sessions: Sessions, business_id: int, cutoff: datetime, at: datetime) -> list[Debt]:
    tenant = (WorkOrder.business_id == business_id, Client.business_id == business_id)
    async with sessions() as session:
        completed = (await session.execute(select(
            WorkOrder.id, Client.name, EstimateLine.revision, WorkOrder.diagnostics_done_at,
            WorkOrder.done_at, func.sum(EstimateLine.total),
        ).select_from(WorkOrder).join(Client).join(EstimateLine).where(
            *tenant, EstimateLine.kind == "base", EstimateLine.status == LineStatus.DONE,
            or_(and_(EstimateLine.revision == 0, WorkOrder.diagnostics_done_at.is_not(None)),
                and_(EstimateLine.revision == WorkOrder.revision, EstimateLine.revision > 0,
                     WorkOrder.done_at.is_not(None))),
        ).group_by(WorkOrder.id, Client.name, EstimateLine.revision,
                   WorkOrder.diagnostics_done_at, WorkOrder.done_at))).all()
        extras = (await session.execute(select(Approval, Client.name)
            .join_from(Approval, WorkOrder).join(Client).where(
                *tenant, Approval.type == "extra_completion", Approval.purpose == Purpose.EXTRA,
                Approval.amount.is_not(None),
            ).order_by(Approval.created_at, Approval.id))).all()
        payment_rows = (await session.execute(select(PaymentOp, Client.name)
            .join_from(PaymentOp, WorkOrder).join(Client).where(*tenant, PaymentOp.created_at <= at)
            .order_by(PaymentOp.created_at, PaymentOp.id))).all()

    obligations: dict[ObligationKey, tuple[str, datetime, Decimal]] = {}
    for order_id, name, revision, diagnosed_at, done_at, amount in completed:
        kind, completed_at = (Purpose.DIAGNOSTICS, diagnosed_at) if revision == 0 else (Purpose.FINAL, done_at)
        obligations[(order_id, kind, None)] = (name, utc(completed_at), amount)
    for event, name in extras:
        master_id = event.details.get("master_approval_id")
        if type(master_id) is int:
            obligations.setdefault((event.work_order_id, Purpose.EXTRA, master_id),
                                   (name, utc(event.created_at), event.amount))

    attempts: dict[ObligationKey, list[PaymentOp]] = defaultdict(list)
    for operation, name in payment_rows:
        kind = Purpose(operation.purpose)
        key = (operation.work_order_id, kind, operation.master_approval_id if kind == Purpose.EXTRA else None)
        attempts[key].append(operation)
        # Older records may have an attempt but lack the original completion timestamp.
        obligations.setdefault(key, (name, utc(operation.created_at), operation.amount))

    debts = []
    for (order_id, kind, master_id), (name, due_at, amount) in sorted(obligations.items()):
        history = attempts.get((order_id, kind, master_id), ())
        if due_at >= cutoff or any(attempt.status == OperationStatus.SUCCEEDED for attempt in history):
            continue
        checkout, expires = checkout_state(history[-1] if history else None, at)
        debts.append(Debt(order_id, name, kind, amount, checkout, expires))
    return debts
