from dataclasses import fields

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from master_kassa.domain.estimate import Line
from master_kassa.domain.receipt import Contact

from .models import Approval, BusinessParticipant, Client, EstimateLine, Notification, WorkOrder, now

ORDER_CARD = "order_card"
DIAGNOSTICS_LINK = "diagnostics_link"

OWNER_NOTICES = {"claim_proposal", "owner_reconciliation", "refund_manual", "external_refund_review"}
MASTER_NOTICES = {"paid_master", "diagnostics_paid_master", "receipt_failed", "payment_failed_master",
                  "provider_unknown", "overdue", "claim_redo_master", "claim_visit_request"}
CLIENT_NOTICES = {"checkout", "reminder", "diagnostics_offer", "final_offer", "paid_client",
                  "receipt_failed_client", "payment_failed_client", "claim_resolution", "diagnostics_paid_client",
                  "claim_visit_time", ORDER_CARD, DIAGNOSTICS_LINK}
REFUND_NOTICES = {"refund_status", "refund_receipt"}
EXTRA_MASTER_NOTICES = {"decline", "question", "partial", "ready", "review", "canceled"}
EXTRA_CLIENT_NOTICES = {"limit", "offer", "subset", "clarify", "answer", "canceled-card", "canceled-link", "extra-receipt"}


def notice_role(kind: str, suffix: str) -> str | None:
    extra = suffix.partition(":")[0] if kind == "extra_work" else None
    if kind in OWNER_NOTICES:
        return "owner"
    if kind in MASTER_NOTICES or extra in EXTRA_MASTER_NOTICES:
        return "master"
    if kind in CLIENT_NOTICES or extra in EXTRA_CLIENT_NOTICES:
        return "client"
    return None


async def locked_order(session: AsyncSession, order_id: int) -> WorkOrder | None:
    return await session.get(WorkOrder, order_id, with_for_update=True)


async def participant_id(session: AsyncSession, business_id: int, tg_id: int) -> int:
    statement = select(BusinessParticipant.id).where(
        BusinessParticipant.business_id == business_id, BusinessParticipant.tg_id == tg_id,
    )
    existing = await session.scalar(statement)
    if existing is not None:
        return existing
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    await session.execute(insert(BusinessParticipant).values(business_id=business_id, tg_id=tg_id)
                          .on_conflict_do_nothing(index_elements=["business_id", "tg_id"]))
    return (await session.execute(statement)).scalar_one()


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


def order_card_key(order_id):
    return f"{order_id}:{ORDER_CARD}:live"


async def get_order_card(session, order_id):
    return await session.scalar(select(Notification).where(Notification.key == order_card_key(order_id))
                                .with_for_update())


async def queue_order_card(session, order_id, recipient, *, force=False, existing_only=False):
    card = await get_order_card(session, order_id)
    if card is None:
        if existing_only:
            return
        key = order_card_key(order_id)
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        await session.execute(insert(Notification).values(
            key=key, work_order_id=order_id, recipient=recipient, recipient_role="client", kind=ORDER_CARD,
            data={"revision": 1},
        ).on_conflict_do_nothing(index_elements=[Notification.key]))
        return
    card.data = {**card.data, "revision": card.data["revision"] + 1, "force": force or card.data.get("force", False)}
    if card.delivered_at is not None:
        card.next_attempt_at = now()
    card.delivered_at = None


async def notify(session, order, recipient: int | None, kind: str, suffix: str, *, role=None, **data) -> None:
    if recipient is None:
        return
    role = role or notice_role(kind, suffix)
    if role not in {"owner", "master", "client"}:
        raise ValueError("Notification requires a recipient role")
    key = f"{order.id}:{kind}:{suffix}"
    if await session.scalar(select(Notification.id).where(Notification.key == key)) is None:
        session.add(Notification(key=key, work_order_id=order.id, recipient=recipient, recipient_role=role,
                                 kind=kind, data=data))
