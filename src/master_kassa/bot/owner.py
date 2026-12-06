from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from sqlalchemy import func, select

from master_kassa.db.models import WorkOrder
from master_kassa.domain.states import OperationStatus, OrderStatus
from master_kassa.rules.consent import HumanAction
from master_kassa.services.orders import FlowError

OWNER_ACTIONS = "/unpaid — неоплаченные заказы\n/digest — сводка за сегодня\nЗадайте вопрос о заказах обычным сообщением."


async def owner_dashboard(message: Message, runtime):
    business = await runtime.orders.business()
    if message.from_user.id not in business.owner_tg_ids:
        raise FlowError("Команда доступна владельцу.")
    async with runtime.orders.sessions() as session:
        active = await session.scalar(select(func.count(WorkOrder.id)).where(
            WorkOrder.business_id == business.id, WorkOrder.status != OrderStatus.CLOSED
        ))
    await message.answer(f"{business.name}\nАктивных заказов: {active}\n\n{OWNER_ACTIONS}")


async def reconcile_checkout(message: Message, command: CommandObject, runtime):
    business = await runtime.orders.business()
    if message.from_user.id not in business.owner_tg_ids:
        raise FlowError("Сверка доступна владельцу этого сервиса.")
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[0].isascii() or not parts[0].isdigit() or len(parts[0]) > 10:
        raise FlowError("Укажите номер операции из уведомления и ID из ЮKassa после команды /reconcile.")
    status = await runtime.poller.reconcile_for_owner(int(parts[0]), message.from_user.id, parts[1])
    text = {
        OperationStatus.SUCCEEDED: "Оплата подтверждена ЮKassa.",
        OperationStatus.CANCELED: "ЮKassa подтвердила отмену. Клиент может выбрать повторную оплату.",
        OperationStatus.PENDING: "Операция сопоставлена. Ожидаем окончательный статус от ЮKassa.",
    }.get(status, "Исход операции ещё не подтверждён.")
    await message.answer(text)


async def reconcile_refund(message: Message, command: CommandObject, runtime):
    business = await runtime.orders.business()
    if message.from_user.id not in business.owner_tg_ids:
        raise FlowError("Сверка доступна владельцу этого сервиса.")
    parts = (command.args or "").split()
    numbers = [parts[0], *parts[2].split(",")] if len(parts) == 3 else []
    if (not 2 <= len(numbers) <= 101 or len(parts[1]) > 128
            or any(not number.isascii() or not number.isdigit() or len(number) > 9 for number in numbers)):
        raise FlowError("Формат: /reconcile_refund номер_платежа ID_возврата 1,2")
    action = HumanAction(message.from_user.id, message.message_id, str(message.message_id), message.text)
    await runtime.billing.guard.reconcile_external_refund(
        business.id, int(numbers[0]), parts[1], [int(number) - 1 for number in numbers[1:]], action,
    )
    await message.answer("Позиции внешнего возврата записаны. Можно вернуться к претензии.")


def build_router():
    router = Router(name="owner")
    router.message.register(owner_dashboard, Command("owner"))
    router.message.register(reconcile_checkout, Command("reconcile"))
    router.message.register(reconcile_refund, Command("reconcile_refund"))
    return router


router = build_router()


# TODO(phase-4): route business questions to tenant-scoped read tools.
