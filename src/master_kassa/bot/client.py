import re
from decimal import Decimal

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ForceReply, Message

from master_kassa.domain.states import OrderStatus, Purpose
from master_kassa.services.billing import LimitOutdated
from master_kassa.services.orders import FlowError

from .common import action_of, message_action
from .keyboards import Action, button, keyboard, limit_keyboard
from .notifications import render_notice
from .owner import OWNER_ACTIONS
from .texts import ACCEPT_CHECKOUT, LIMIT_INSTRUCTIONS, START_CONSENT, money

LIMIT_AMOUNT = re.compile(r"\d{1,12}([.,]\d{1,2})?")


async def start(message: Message, command: CommandObject, state: FSMContext, runtime):
    prompts = (await state.get_data()).get("limit_prompts")
    await state.set_state(None)
    await state.set_data({"limit_prompts": prompts} if prompts else {})
    if not command.args:
        return await help_message(message, runtime)
    order, amount = await runtime.orders.bind(command.args, message.from_user.id)
    async with runtime.orders.sessions.begin() as session:
        order, client = await runtime.orders.client_order(session, order.id, message.from_user.id)
        kind, data = await runtime.billing.checkout_view(session, order, client)
    if kind == "diagnostics_offer" and data["welcome"]:
        await message.answer(runtime.orders.catalog.messages.welcome + "\n\n" +
                             START_CONSENT.format(amount=money(amount)),
                             reply_markup=keyboard([button(ACCEPT_CHECKOUT, "join", order.id)]))
    elif kind == "diagnostics_waiting":
        await show_limit(message, runtime, order.id, message.from_user.id, "Ссылку пришлём, когда диагностика будет готова.")
    elif kind is not None:
        text, markup = render_notice(order.id, kind, data, runtime.fake is not None)
        await message.answer(text, reply_markup=markup)
    else:
        await message.answer(f"Заказ №{order.id} привязан к вашему Telegram.")
        if order.status in {OrderStatus.DIAGNOSTICS_PAID, OrderStatus.ESTIMATE_CONFIRMED, OrderStatus.IN_PROGRESS}:
            await show_limit(message, runtime, order.id, message.from_user.id)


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


async def show_limit(message, runtime, order_id, actor, text=LIMIT_INSTRUCTIONS):
    version = await runtime.billing.limit_version(order_id, actor)
    await message.answer(text, reply_markup=limit_keyboard(order_id, version))


CLIENT_VERBS = {"join", "lim", "limitok", "card", "invoice", "retrylink", "retrycard", "retryinv", "fake"}


async def client_action(callback: CallbackQuery, callback_data: Action, state: FSMContext, runtime):
    verb, order_id, argument = callback_data.verb, callback_data.order, callback_data.arg
    actor = callback.from_user.id
    message = callback.message
    async with runtime.orders.sessions.begin() as session:
        await runtime.orders.client_order(session, order_id, actor)
    if verb == "join":
        await runtime.billing.accept_checkout(order_id, action_of(callback, ACCEPT_CHECKOUT))
        await show_limit(message, runtime, order_id, actor)
    elif verb in {"lim", "limitok"}:
        await change_limit(callback, state, runtime, verb, order_id, argument)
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
        text = {"card": "Подтверждаю списание сохранённым способом оплаты",
                "invoice": "Прошу прислать итоговый счёт",
                "link": "Прошу новую ссылку для оплаты диагностики"}[mode]
        await runtime.billing.choose_checkout(
            order_id, action_of(callback, text), purpose, mode, card=card, retry_of=int(retry_id) if retry_id else None,
        )
        await message.answer("Запрос принят.")
    await callback.answer()


async def change_limit(callback, state, runtime, verb, order_id, argument):
    message, actor = callback.message, callback.from_user.id
    version, separator, value = argument.partition(".")
    if not separator or not version.isascii() or not version.isdigit():
        await show_limit(message, runtime, order_id, actor, "Эти кнопки устарели. Выберите лимит заново.")
        return
    expected_version = int(version)
    if verb == "lim" and value in {"custom", "unlimited"}:
        if await runtime.billing.limit_version(order_id, actor) != expected_version:
            await show_limit(message, runtime, order_id, actor, "Эти кнопки устарели. Выберите лимит заново.")
        elif value == "custom":
            prompt = await message.answer("Ответьте на это сообщение: введите лимит в рублях, например 2500 или 2500,50.",
                                          reply_markup=ForceReply())
            prompts = (await state.get_data()).get("limit_prompts", {})
            prompts[str(prompt.message_id)] = {"order_id": order_id, "version": expected_version}
            await state.update_data(limit_prompts=prompts)
        else:
            await message.answer(
                "Разрешить списывать с сохранённой карты за выполненные допработы без ограничения суммы?",
                reply_markup=keyboard([button("Да, без лимита", "limitok", order_id, f"{version}.unlimited")]),
            )
        return
    unlimited = verb == "limitok" and value == "unlimited"
    if not unlimited and (verb != "lim" or value not in {"0", "1000", "3000", "5000"}):
        raise FlowError("Выберите лимит с помощью кнопок.")
    amount = Decimal(0 if unlimited else value)
    if unlimited:
        text = "Разрешаю оплату выполненных допработ с сохранённой карты без ограничения суммы."
        reply = "Согласие на допработы без ограничения суммы сохранено."
    elif amount:
        text = f"Разрешаю оплату выполненных допработ с сохранённой карты в пределах {money(amount)}."
        reply = f"Лимит {money(amount)} сохранён."
    else:
        text = "Допработы только после отдельного согласования."
        reply = "Для допработ потребуется отдельное согласование."
    try:
        await runtime.billing.set_limit(order_id, action_of(callback, text), amount, unlimited=unlimited,
                                        expected_version=expected_version)
    except LimitOutdated as exc:
        await show_limit(message, runtime, order_id, actor, str(exc))
        return
    prompts = (await state.get_data()).get("limit_prompts", {})
    remaining = {key: binding for key, binding in prompts.items() if binding["order_id"] != order_id}
    await state.update_data(limit_prompts=remaining)
    await show_limit(message, runtime, order_id, actor, reply)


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
    reply = f"Лимит {money(amount)} сохранён."
    try:
        await runtime.billing.set_limit(
            order_id, message_action(message, text + f" Введено: {value}"), amount,
            expected_version=limit_binding["version"], prompt_id=prompt_id,
        )
    except LimitOutdated as exc:
        reply = str(exc)
    remaining = (await state.get_data()).get("limit_prompts", {})
    remaining.pop(str(prompt_id), None)
    await state.update_data(limit_prompts=remaining)
    await show_limit(message, runtime, order_id, message.from_user.id, reply)


def build_router():
    router = Router(name="client")
    router.message.register(start, CommandStart())
    router.message.register(help_message, Command("help"))
    router.callback_query.register(client_action, Action.filter(F.verb.in_(CLIENT_VERBS)))
    router.message.register(custom_limit, F.reply_to_message, F.text, ~F.text.startswith("/"), limit_reply_target)
    router.message.register(remind_limit_reply, StateFilter(None), ~F.reply_to_message, F.text, unaddressed_limit_amount)
    return router


router = build_router()
