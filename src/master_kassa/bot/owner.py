from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy import func, select

from master_kassa.db.models import WorkOrder
from master_kassa.domain.states import OrderStatus
from master_kassa.services.orders import FlowError

router = Router(name="owner")


@router.message(Command("owner"))
async def owner_dashboard(message: Message, runtime):
    business = await runtime.orders.business()
    if message.from_user.id not in business.owner_tg_ids:
        raise FlowError("Команда доступна владельцу.")
    async with runtime.orders.sessions() as session:
        active = await session.scalar(select(func.count(WorkOrder.id)).where(
            WorkOrder.business_id == business.id, WorkOrder.status != OrderStatus.CLOSED
        ))
    await message.answer(f"{business.name}\nАктивных заказов: {active}")


# TODO(phase-3): owner approval for refunds and warranty decisions.
# TODO(phase-4): route business questions to tenant-scoped read tools.
