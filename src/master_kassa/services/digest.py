import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta
from math import ceil
from time import monotonic

from sqlalchemy import select

from master_kassa.db.models import AuditLog, Business, BusinessParticipant, DigestDelivery, now
from master_kassa.db.repositories import participant_id
from master_kassa.services.analytics import BUSINESS_TIME, Analytics, Period, money

logger = logging.getLogger(__name__)
UNPAID_DAYS = 3
DIGEST_TOOL = "owner_digest"
ATTEMPT = "owner_digest_attempt"
REJECTED = "owner_digest_rejected"
UNKNOWN = "owner_digest_unknown"


class DigestRejected(Exception):
    """The delivery service confirmed that this attempt was not sent."""

    def __init__(self, retry_after: int = 60):
        self.retry_after = max(60, retry_after)


async def daily_digest(analytics: Analytics, at: datetime) -> str:
    today = at.astimezone(BUSINESS_TIME).date()
    period = Period(today - timedelta(days=1), today)
    orders = (await analytics.work_orders(period)).data
    revenue = await analytics.revenue(period)
    refunds = (await analytics.refunds_by_reason(period)).data
    declined = (await analytics.extra_work(period, "declined")).data
    reminders = (await analytics.unpaid_reminders(period)).data
    unpaid = (await analytics.unpaid(UNPAID_DAYS, at)).data
    return "\n".join((
        f"Сводка за {period.label}",
        f"Новых заказов: {orders['count']}.",
        *(value for name, value in revenue.metrics.items() if name.endswith("_total_and_count")),
        f"Возвратов: {refunds['count']} на {money(refunds['total_rub'])}.",
        f"Отклонённых позиций допработ: {declined['count']}.",
        f"Поставлено в очередь напоминаний клиентам: {reminders['client_reminders']}.",
        f"Сейчас не оплачены дольше {UNPAID_DAYS} дн.: {unpaid['count']} на {money(unpaid['total_rub'])}.",
    ))


class DigestSchedule:
    def __init__(self, analytics: Analytics, send: Callable[[int, str], Awaitable[object]], send_at: time):
        self.analytics, self.send, self.send_at = analytics, send, send_at
        self.sessions, self.business_id = analytics.sessions, analytics.business_id

    @staticmethod
    def _due(delivery: DigestDelivery | None, at: datetime) -> bool:
        return delivery is None or (delivery.state == REJECTED and delivery.retry_at <= at.timestamp())

    async def _reserve(self, owner: int, day: date, at: datetime) -> int | None:
        async with self.sessions.begin() as session:
            business = await session.get(Business, self.business_id, with_for_update=True)
            if owner not in business.owner_tg_ids:
                return None
            member = await participant_id(session, self.business_id, owner)
            delivery = await session.get(DigestDelivery, (member, day))
            if not self._due(delivery, at):
                return None
            if delivery is None:
                session.add(DigestDelivery(participant_id=member, day=day, state=ATTEMPT))
            else:
                delivery.state, delivery.retry_at = ATTEMPT, None
            session.add(AuditLog(tool=ATTEMPT, allowed=True, reason=f"participant:{member}"))
            return member

    async def _record(self, member: int, day: date, kind: str, *, retry_at: int | None = None) -> None:
        async with self.sessions.begin() as session:
            delivery = await session.get(DigestDelivery, (member, day), with_for_update=True)
            delivery.state, delivery.retry_at = kind, retry_at
            session.add(AuditLog(tool=kind, allowed=kind == DIGEST_TOOL, reason=f"participant:{member}"))

    async def _send(self, owner: int, day: date, text: str, at: datetime) -> None:
        member = await self._reserve(owner, day, at)
        if member is None:
            return
        started = monotonic()
        try:
            await self.send(owner, text)
        except DigestRejected as exc:
            retry_at = ceil(at.timestamp() + (monotonic() - started) + exc.retry_after)
            await self._record(member, day, REJECTED, retry_at=retry_at)
        except Exception as exc:
            logger.warning("owner_digest_outcome_unknown type=%s", type(exc).__name__)
            await self._record(member, day, UNKNOWN)
        else:
            await self._record(member, day, DIGEST_TOOL)

    async def tick(self, at: datetime) -> None:
        local = at.astimezone(BUSINESS_TIME)
        if local.time() < self.send_at:
            return
        day = local.date()
        async with self.sessions() as session:
            business = await session.get(Business, self.business_id)
            rows = (await session.execute(select(BusinessParticipant.tg_id, DigestDelivery).join(
                DigestDelivery, DigestDelivery.participant_id == BusinessParticipant.id,
            ).where(BusinessParticipant.business_id == self.business_id, DigestDelivery.day == day))).tuples()
            deliveries = {actor: delivery for actor, delivery in rows}
            due = [owner for owner in sorted(set(business.owner_tg_ids)) if self._due(deliveries.get(owner), at)]
        if not due:
            return
        text = await daily_digest(self.analytics, at)
        for owner in due:
            try:
                await self._send(owner, day, text, at)
            except Exception as exc:
                logger.warning("owner_digest_delivery_failed type=%s", type(exc).__name__)

    async def run(self) -> None:
        while True:
            try:
                await self.tick(now())
            except Exception as exc:
                logger.warning("owner_digest_iteration_failed type=%s", type(exc).__name__)
            await asyncio.sleep(60)
