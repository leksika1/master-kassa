from sqlalchemy import func, select, union_all

from master_kassa.db.models import Approval, PaymentOp
from master_kassa.domain.states import ConsentType, Purpose

RESERVATION_PREFIX = "extra-limit:"


async def limit_used(session, order_id, payment_statuses, *, exclude_master_id=None):
    # Each limit-backed estimate gets a durable reservation before the master starts work.
    # Group it with payment attempts for the same estimate, including legacy payments.
    reservations = select(
        Approval.details["master_approval_id"].as_integer().label("master_id"), Approval.amount.label("amount"),
    ).where(
        Approval.work_order_id == order_id, Approval.purpose == Purpose.EXTRA,
        Approval.type == ConsentType.CLIENT_LIMIT, Approval.event_key.startswith(RESERVATION_PREFIX),
        Approval.details["limit_consent_id"].as_integer().is_not(None),
    )
    payments = select(PaymentOp.master_approval_id, PaymentOp.amount).where(
        PaymentOp.work_order_id == order_id, PaymentOp.purpose == Purpose.EXTRA,
        PaymentOp.limit_consent_id.is_not(None), PaymentOp.status.in_(payment_statuses),
    )
    entries = union_all(reservations, payments).subquery()
    commitments = select(func.max(entries.c.amount).label("amount")).group_by(entries.c.master_id)
    if exclude_master_id is not None:
        commitments = commitments.where(entries.c.master_id != exclude_master_id)
    commitments = commitments.subquery()
    return await session.scalar(select(func.coalesce(func.sum(commitments.c.amount), 0)))
