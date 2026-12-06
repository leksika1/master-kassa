import re
from decimal import Decimal

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ForceReply, Message

from master_kassa.db.models import PaymentOp
from master_kassa.domain.states import OrderStatus, Purpose
from master_kassa.services.billing import LimitOutdated
from master_kassa.services.orders import FlowError

from .common import action_of, message_action
from .keyboards import Action
from .notifications import render_notice
from .order_card import LOCKED_LIMIT_STATES, card_callback_is_current
from .owner import OWNER_ACTIONS
from .texts import ACCEPT_CHECKOUT, money

LIMIT_AMOUNT = re.compile(r"\d{1,12}([.,]\d{1,2})?")


async def start(message: Message, command: CommandObject, state: FSMContext, runtime):
    prompts = (await state.get_data()).get("limit_prompts")
    await state.set_state(None)
    await state.set_data({"limit_prompts": prompts} if prompts else {})
    if not command.args:
        return await help_message(message, runtime)
    actor = message.from_user.id
    order, _ = await runtime.orders.bind(command.args, actor)
    if order.status != OrderStatus.DONE:
        await runtime.delivery.refresh_card(order.id, actor, force=True)
        return
    async with runtime.orders.sessions.begin() as session:
        order, client = await runtime.orders.client_order(session, order.id, actor)
        kind, data = await runtime.billing.checkout_view(session, order, client)
    if kind is not None:
        text, markup = render_notice(order.id, kind, data, runtime.fake is not None)
        await message.answer(text, reply_markup=markup)
    else:
        await runtime.delivery.refresh_card(order.id, actor, force=True)


async def help_message(message: Message, runtime):
    business = await runtime.orders.business()
    actor = message.from_user.id
    actions = []
    if actor in business.master_tg_ids:
        actions.append("/new — принять заказ\n/orders — активные заказы\n/extra — предложить допработы")
    if actor in business.owner_tg_ids:
        actions.append("/owner — кабинет владельца\n" + OWNER_ACTIONS)
    if await runtime.orders.has_client_order(actor):
        actions.append("/claim — сообщить о проблеме с заказом\nСсылка или QR от мастера открывают заказ.")
    if not actions:
        actions.append("Откройте ссылку или отсканируйте QR, который выдал мастер.")
    await message.answer("\n\n".join(actions))


CLIENT_VERBS = {"join", "lim", "limitok", "card", "invoice", "retrylink", "retrycard", "retryinv", "fake"}
CARD_VERBS = {"join", "lim", "limitok", "retrylink"}
UNLIMITED_UNAVAILABLE = "Вариант «Без лимита» больше недоступен. Выберите лимит."


def retired_limit(verb, argument):
    return verb in {"lim", "limitok"} and (argument == "unlimited" or argument.partition(".")[2] == "unlimited")


async def client_action(callback: CallbackQuery, callback_data: Action, state: FSMContext, runtime, bot: Bot):
    verb, order_id, argument = callback_data.verb, callback_data.order, callback_data.arg
    actor = callback.from_user.id
    message = callback.message
    async with runtime.orders.sessions.begin() as session:
        order, _ = await runtime.orders.client_order(session, order_id, actor)
        operation = await session.get(PaymentOp, int(argument)) if verb == "fake" else None
        on_card = verb in CARD_VERBS or (operation is not None and operation.purpose == Purpose.DIAGNOSTICS)
        current = on_card and await card_callback_is_current(session, order_id, message, bot.id)
        # A debtor reminder carries its own retry button outside the live card.
        reminder_retry = verb == "retrylink" and on_card and not current
        stale = on_card and not current and not reminder_retry
    if stale:
        text = UNLIMITED_UNAVAILABLE if retired_limit(verb, argument) else (
            "Карточка устарела. Используйте актуальную карточку заказа."
        )
        await callback.answer(text)
        await runtime.delivery.refresh_card(order_id, actor, force=True)
        return
    if verb in {"lim", "limitok"} and order.status in LOCKED_LIMIT_STATES:
        await callback.answer("Для этого заказа лимит больше нельзя изменить.")
        await runtime.delivery.refresh_card(order_id, actor, force=True)
        return
    toast = None
    if verb == "join":
        await runtime.billing.accept_checkout(order_id, action_of(callback, ACCEPT_CHECKOUT))
        await runtime.delivery.refresh_card(order_id, actor)
    elif verb in {"lim", "limitok"}:
        toast = await change_limit(callback, state, runtime, verb, order_id, argument)
    elif verb == "fake":
        if runtime.fake is None:
            raise FlowError("Эта кнопка доступна в режиме демонстрации.")
        await runtime.billing.fake_pay(order_id, actor, int(argument), runtime.fake)
        if on_card:
            toast = "Тестовая оплата выполнена. Проверяем чек."
        else:
            await message.answer("Тестовая оплата выполнена. Проверяем чек.")
    else:
        purpose = Purpose.DIAGNOSTICS if verb == "retrylink" else Purpose.FINAL
        mode = {"card": "card", "invoice": "invoice", "retrycard": "card",
                "retryinv": "invoice", "retrylink": "link"}[verb]
        retry_id, _, card = argument.partition(".") if verb.startswith("retry") else ("", "", argument)
        text = {"card": "Подтверждаю списание сохранённым способом оплаты",
                "invoice": "Прошу прислать итоговый счёт",
                "link": "Прошу новую ссылку для оплаты диагностики"}[mode]
        await runtime.billing.choose_checkout(
            order_id, action_of(callback, text), purpose, mode, card=card, retry_of=int(retry_id) if retry_id else None,
        )
        if on_card:
            await runtime.delivery.refresh_card(order_id, actor)
        if not on_card or reminder_retry:
            await message.answer("Запрос принят.")
    await callback.answer(toast)


async def change_limit(callback, state, runtime, verb, order_id, argument):
    message, actor = callback.message, callback.from_user.id
    version, separator, value = argument.partition(".")
    if retired_limit(verb, argument):
        await runtime.delivery.refresh_card(order_id, actor, force=True)
        return UNLIMITED_UNAVAILABLE
    if not separator or not version.isascii() or not version.isdigit():
        await runtime.delivery.refresh_card(order_id, actor, force=True)
        return "Эти кнопки устарели. Выберите лимит заново."
    expected_version = int(version)
    if verb == "lim" and value == "custom":
        if await runtime.billing.limit_version(order_id, actor) != expected_version:
            await runtime.delivery.refresh_card(order_id, actor, force=True)
            return "Эти кнопки устарели. Выберите лимит заново."
        else:
            prompt = await message.answer("Ответьте на это сообщение: введите лимит в рублях, например 2500 или 2500,50.",
                                          reply_markup=ForceReply())
            prompts = (await state.get_data()).get("limit_prompts", {})
            prompts[str(prompt.message_id)] = {"order_id": order_id, "version": expected_version}
            await state.update_data(limit_prompts=prompts)
        return
    if verb != "lim" or value not in {"0", "1000", "3000", "5000"}:
        raise FlowError("Выберите лимит с помощью кнопок.")
    amount = Decimal(value)
    if amount:
        text = f"Разрешаю оплату выполненных допработ с сохранённой карты в пределах {money(amount)}."
    else:
        text = "Допработы только после отдельного согласования."
    try:
        await runtime.billing.set_limit(order_id, action_of(callback, text), amount, expected_version=expected_version)
    except LimitOutdated as exc:
        await runtime.delivery.refresh_card(order_id, actor, force=True)
        return f"Кнопки устарели. {exc}"
    prompts = (await state.get_data()).get("limit_prompts", {})
    remaining = {key: binding for key, binding in prompts.items() if binding["order_id"] != order_id}
    await state.update_data(limit_prompts=remaining)
    await runtime.delivery.refresh_card(order_id, actor)


async def limit_reply_target(message: Message, state: FSMContext):
    prompts = (await state.get_data()).get("limit_prompts", {})
    binding = prompts.get(str(message.reply_to_message.message_id))
    return {"limit_binding": binding} if binding else False


async def unaddressed_limit_amount(message: Message, state: FSMContext):
    return bool(LIMIT_AMOUNT.fullmatch(message.text.strip()) and (await state.get_data()).get("limit_prompts"))


async def remind_limit_reply(message: Message):
    await message.answer("Ответьте на сообщение бота с запросом суммы лимита для нужного заказа.")


async def custom_limit(message: Message, state: FSMContext, runtime, limit_binding):
    prompt_id = message.reply_to_message.message_id
    value = message.text.strip()
    if not LIMIT_AMOUNT.fullmatch(value):
        raise FlowError("Введите сумму в рублях, например 2500 или 2500,50.")
    amount = Decimal(value.replace(",", "."))
    text = (f"Разрешаю оплату выполненных допработ с сохранённой карты в пределах {money(amount)}."
            if amount else "Допработы только после отдельного согласования.")
    order_id = limit_binding["order_id"]
    try:
        await runtime.billing.set_limit(
            order_id, message_action(message, text + f" Введено: {value}"), amount,
            expected_version=limit_binding["version"], prompt_id=prompt_id,
        )
    except LimitOutdated as exc:
        await message.answer(str(exc))
    remaining = (await state.get_data()).get("limit_prompts", {})
    remaining.pop(str(prompt_id), None)
    await state.update_data(limit_prompts=remaining)
    await runtime.delivery.refresh_card(order_id, message.from_user.id)


def build_router():
    router = Router(name="client")
    router.message.register(start, CommandStart())
    router.message.register(help_message, Command("help"))
    router.callback_query.register(client_action, Action.filter(F.verb.in_(CLIENT_VERBS)))
    router.message.register(custom_limit, F.reply_to_message, F.text, ~F.text.startswith("/"), limit_reply_target)
    router.message.register(remind_limit_reply, StateFilter(None), ~F.reply_to_message, F.text, unaddressed_limit_amount)
    return router


router = build_router()
