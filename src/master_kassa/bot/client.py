import re
from decimal import Decimal

from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from master_kassa.domain.states import OrderStatus, Purpose
from master_kassa.services.orders import FlowError

from .common import action_of, message_action
from .keyboards import Action, button, keyboard, limit_keyboard
from .texts import ACCEPT_CHECKOUT, LIMIT_INSTRUCTIONS, START_CONSENT, money

router = Router(name="client")


class LimitInput(StatesGroup):
    amount = State()


@router.message(CommandStart())
async def start(message: Message, command: CommandObject, state: FSMContext, runtime):
    await state.clear()
    if not command.args:
        business = await runtime.orders.business()
        actor = message.from_user.id
        if actor in business.master_tg_ids:
            await message.answer("/new — принять заказ\n/orders — активные заказы")
        elif actor in business.owner_tg_ids:
            await message.answer("/owner — кабинет владельца")
        else:
            await message.answer("Откройте ссылку или отсканируйте QR, который выдал мастер.")
        return
    order, amount = await runtime.orders.bind(command.args, message.from_user.id)
    if order.status == OrderStatus.ACCEPTED:
        await message.answer(runtime.orders.catalog.messages.welcome + "\n\n" +
                             START_CONSENT.format(amount=money(amount)),
                             reply_markup=keyboard([button(ACCEPT_CHECKOUT, "join", order.id)]))
    else:
        await message.answer(f"Заказ №{order.id} привязан к вашему Telegram.")


CLIENT_VERBS = {"join", "lim", "limitok", "card", "invoice", "retrylink", "retrycard", "retryinv", "fake"}


@router.callback_query(Action.filter(F.verb.in_(CLIENT_VERBS)))
async def client_action(callback: CallbackQuery, callback_data: Action, state: FSMContext, runtime):
    verb, order_id, argument = callback_data.verb, callback_data.order, callback_data.arg
    actor = callback.from_user.id
    message = callback.message
    async with runtime.orders.sessions.begin() as session:
        await runtime.orders.client_order(session, order_id, actor)
    if verb == "join":
        await runtime.billing.accept_checkout(order_id, action_of(callback, ACCEPT_CHECKOUT))
        await message.answer(LIMIT_INSTRUCTIONS, reply_markup=limit_keyboard(order_id))
    elif verb == "lim" and argument == "custom":
        await state.set_state(LimitInput.amount)
        await state.set_data({"order_id": order_id})
        await message.answer("Введите общий лимит в рублях. Например, 2500 или 2500,50.")
    elif verb == "lim" and argument == "unlimited":
        await message.answer(
            "Разрешить списывать с сохранённой карты за выполненные допработы без ограничения суммы?",
            reply_markup=keyboard([button("Да, без лимита", "limitok", order_id)]),
        )
    elif verb in {"lim", "limitok"}:
        unlimited = verb == "limitok"
        amount = Decimal(0 if unlimited else argument)
        if unlimited:
            text = "Разрешаю оплату выполненных допработ с сохранённой карты без ограничения суммы."
            reply = "Согласие на допработы без ограничения суммы сохранено."
        elif amount:
            text = f"Разрешаю оплату выполненных допработ с сохранённой карты в пределах {money(amount)}."
            reply = f"Лимит {money(amount)} сохранён."
        else:
            text = "Допработы только после отдельного согласования."
            reply = "Для допработ потребуется отдельное согласование."
        await runtime.billing.set_limit(order_id, action_of(callback, text), amount, unlimited=unlimited)
        await state.clear()
        await message.answer(reply)
    elif verb == "fake":
        if runtime.fake is None:
            raise FlowError("Эта кнопка доступна в режиме демонстрации.")
        await runtime.billing.fake_pay(order_id, actor, int(argument), runtime.fake)
        await message.answer("Тестовая оплата выполнена. Проверяем чек.")
    else:
        purpose = Purpose.DIAGNOSTICS if verb == "retrylink" else Purpose.FINAL
        mode = {"card": "card", "invoice": "invoice", "retrycard": "card",
                "retryinv": "invoice", "retrylink": "link"}[verb]
        retry_id, _, card = argument.partition(".") if verb.startswith("retry") else ("", "", argument)
        text = {"card": "Подтверждаю списание с указанной карты",
                "invoice": "Прошу прислать итоговый счёт",
                "link": "Прошу новую ссылку для оплаты диагностики"}[mode]
        await runtime.billing.choose_checkout(
            order_id, action_of(callback, text), purpose, mode, card=card, retry_of=int(retry_id) if retry_id else None,
        )
        await message.answer("Запрос принят.")
    await callback.answer()


@router.message(LimitInput.amount, F.text, ~F.text.startswith("/"))
async def custom_limit(message: Message, state: FSMContext, runtime):
    value = message.text.strip()
    if not re.fullmatch(r"\d{1,12}([.,]\d{1,2})?", value):
        raise FlowError("Введите сумму в рублях, например 2500 или 2500,50.")
    amount = Decimal(value.replace(",", "."))
    text = (f"Разрешаю оплату выполненных допработ с сохранённой карты в пределах {money(amount)}."
            if amount else "Допработы только после отдельного согласования.")
    order_id = (await state.get_data())["order_id"]
    await runtime.billing.set_limit(order_id, message_action(message, text + f" Введено: {value}"), amount)
    await state.clear()
    await message.answer(f"Лимит {money(amount)} сохранён.")
