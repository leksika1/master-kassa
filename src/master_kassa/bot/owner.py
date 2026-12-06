from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from sqlalchemy import func, select

from master_kassa.bot.common import action_of, message_action, send_long
from master_kassa.bot.keyboards import DebtorAction, debtor_confirmation, debtor_payment_buttons
from master_kassa.bot.texts import (
    DEBTOR_REMINDER, DEBTORS_CANCELED, DEBTORS_EMPTY, DEBTORS_OWNER, DEBTORS_PREVIEW, DEBTORS_ROW,
    DEBTORS_TOTAL, money,
)
from master_kassa.db.models import WorkOrder
from master_kassa.domain.states import OperationStatus, OrderStatus
from master_kassa.rules.consent import HumanAction
from master_kassa.services.debtors import RecipientUnavailable, Reminder, ReminderSendError
from master_kassa.services.orders import FlowError

OWNER_ACTIONS = ("/unpaid — неоплаченные заказы\n/debtors — напоминания должникам\n"
                 "/digest — сводка за сегодня\nЗадайте вопрос о заказах обычным сообщением.")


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


async def show_debtors(message: Message, owner_qa, action: HumanAction):
    preview = await owner_qa.debtors.preview(action)
    if preview is None:
        await message.answer(DEBTORS_EMPTY)
        return
    rows = [DEBTORS_ROW.format(client=" ".join(debtor.client.split()), order=debtor.order_id,
                               amount=money(debtor.amount), days=debtor.overdue(preview.at))
            for debtor in preview.debtors]
    await send_long(message, "\n".join((DEBTORS_PREVIEW, "", *rows)),
                    reply_markup=debtor_confirmation(preview.id))


async def debtors_command(message: Message, owner_qa):
    await show_debtors(message, owner_qa, message_action(message, "/debtors"))


async def send_debtor_reminder(bot: Bot, reminder: Reminder):
    debtor, routes = reminder.debtor, reminder.routes
    asset = " ".join(debtor.asset.split())
    if len(asset) > 96:
        asset = asset[:95] + "…"
    amount = money(sum(route.operation.amount for route in routes))
    link = routes[0].url if len(routes) == 1 else None
    if link:
        text = DEBTOR_REMINDER.format(asset=asset, amount=amount, payment=f"Ссылка: {link}")
        if len(text) <= 400:
            markup = None
        else:
            link = None
    if not link:
        text = DEBTOR_REMINDER.format(asset=asset, amount=amount, payment="Кнопки оплаты под сообщением.")
        markup = debtor_payment_buttons(debtor.order_id, routes)
    try:
        await bot.send_message(debtor.recipient, text, reply_markup=markup)
    except TelegramForbiddenError:
        raise RecipientUnavailable() from None
    except TelegramAPIError:
        raise ReminderSendError() from None


async def debtor_action(callback: CallbackQuery, callback_data: DebtorAction, bot: Bot, runtime, owner_qa):
    actor = callback.from_user.id
    if not await owner_qa.allowed(actor):
        await callback.answer(DEBTORS_OWNER, show_alert=True)
        return
    await callback.answer()
    if callback_data.verb == "open":
        await show_debtors(callback.message, owner_qa, action_of(callback, "Открыть напоминания должникам"))
    elif callback_data.verb == "cancel":
        if await owner_qa.debtors.cancel(actor, callback_data.preview):
            await callback.message.answer(DEBTORS_CANCELED)
    else:
        async def send(reminder: Reminder):
            await send_debtor_reminder(bot, reminder)

        refresh = runtime.poller._payment if runtime.poller is not None else None
        result = await owner_qa.debtors.confirm(actor, callback_data.preview, send, refresh=refresh)
        if result is not None:
            await callback.message.answer(DEBTORS_TOTAL.format(sent=result.sent, failed=result.failed))


def build_router():
    router = Router(name="owner")
    router.message.register(owner_dashboard, Command("owner"))
    router.message.register(reconcile_checkout, Command("reconcile"))
    router.message.register(reconcile_refund, Command("reconcile_refund"))
    router.message.register(debtors_command, Command("debtors"))
    router.callback_query.register(debtor_action, DebtorAction.filter(F.verb.in_({"open", "cancel", "confirm"})))
    return router


router = build_router()


# TODO(phase-4): route business questions to tenant-scoped read tools.
