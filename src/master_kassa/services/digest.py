import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta

from sqlalchemy import select

from master_kassa.db.models import AuditLog, Business, now
from master_kassa.services.analytics import BUSINESS_TIME, Analytics, Period, money

logger = logging.getLogger(__name__)
UNPAID_DAYS = 3
DIGEST_TOOL = "owner_digest"


async def daily_digest(analytics: Analytics, at: datetime) -> str:
    today = at.astimezone(BUSINESS_TIME).date()
    period = Period(today - timedelta(days=1), today)
    orders = (await analytics.work_orders(period)).data
    revenue = (await analytics.revenue(period)).data
    refunds = (await analytics.refunds_by_reason(period)).data
    declined = (await analytics.extra_work(period, "declined")).data
    reminders = (await analytics.unpaid_reminders(period)).data
    unpaid = (await analytics.unpaid(UNPAID_DAYS, at)).data
    return "\n".join((
        f"Сводка за {period.label}",
        f"Новых заказов: {orders['count']}.",
        f"Оплат: {revenue['count']} на {money(revenue['total_rub'])}.",
        f"Возвратов: {refunds['count']} на {money(refunds['total_rub'])}.",
        f"Отклонённых позиций допработ: {declined['count']}.",
        f"Поставлено в очередь напоминаний клиентам: {reminders['client_reminders']}.",
        f"Сейчас не оплачены дольше {UNPAID_DAYS} дн.: {unpaid['count']} на {money(unpaid['total_rub'])}.",
    ))


class DigestSchedule:
    def __init__(self, analytics: Analytics, send: Callable[[int, str], Awaitable[object]], send_at: time):
        self.analytics, self.send, self.send_at = analytics, send, send_at
        self.sessions, self.business_id = analytics.sessions, analytics.business_id

    def _key(self, owner: int, day: date) -> str:
        return f"{self.business_id}:{owner}:{day.isoformat()}"

    @staticmethod
    def _delivered():
        return select(AuditLog.reason).where(AuditLog.tool == DIGEST_TOOL, AuditLog.allowed.is_(True))

    async def tick(self, at: datetime) -> None:
        local = at.astimezone(BUSINESS_TIME)
        if local.time() < self.send_at:
            return
        day = local.date()
        async with self.sessions() as session:
            business = await session.get(Business, self.business_id)
            owners = {self._key(owner, day): owner for owner in business.owner_tg_ids}
            sent = set(await session.scalars(self._delivered().where(AuditLog.reason.in_(owners))))
        due = owners.keys() - sent
        if not due:
            return
        text = await daily_digest(self.analytics, at)
        for key in sorted(due):
            try:
                # The business lock serializes schedulers and a successful send survives a restart.
                async with self.sessions.begin() as session:
                    business = await session.get(Business, self.business_id, with_for_update=True)
                    recipient = owners[key]
                    if recipient not in business.owner_tg_ids:
                        continue
                    if await session.scalar(self._delivered().where(AuditLog.reason == key).limit(1)) is None:
                        await self.send(recipient, text)
                        session.add(AuditLog(tool=DIGEST_TOOL, allowed=True, reason=key))
            except Exception as exc:
                logger.warning("owner_digest_delivery_failed type=%s", type(exc).__name__)

    async def run(self) -> None:
        while True:
            try:
                await self.tick(now())
            except Exception as exc:
                logger.warning("owner_digest_iteration_failed type=%s", type(exc).__name__)
            await asyncio.sleep(60)
