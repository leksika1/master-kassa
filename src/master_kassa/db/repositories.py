from dataclasses import fields

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from master_kassa.domain.estimate import Line
from master_kassa.domain.receipt import Contact

from .models import Approval, Client, EstimateLine, Notification, WorkOrder


async def locked_order(session: AsyncSession, order_id: int) -> WorkOrder | None:
    return await session.get(WorkOrder, order_id, with_for_update=True)


async def order_lines(session: AsyncSession, order_id: int, *conditions) -> list[EstimateLine]:
    return list(await session.scalars(
        select(EstimateLine).where(EstimateLine.work_order_id == order_id, *conditions)
        .order_by(EstimateLine.id)
    ))


def snapshot(row: EstimateLine) -> Line:
    return Line(**{field.name: getattr(row, field.name) for field in fields(Line)})


def contact_of(client: Client) -> Contact:
    return {key: value for key, value in (("email", client.email), ("phone", client.phone)) if value}


async def approval_for_event(session, order_id, consent_type, event_key) -> Approval | None:
    return await session.scalar(select(Approval).where(
        Approval.work_order_id == order_id, Approval.type == consent_type, Approval.event_key == event_key
    ))


async def notify(session, order, recipient: int | None, kind: str, suffix: str, **data) -> None:
    if recipient is None:
        return
    key = f"{order.id}:{kind}:{suffix}"
    if await session.scalar(select(Notification.id).where(Notification.key == key)) is None:
        session.add(Notification(key=key, work_order_id=order.id, recipient=recipient, kind=kind, data=data))
