from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, Message

from master_kassa.domain.estimate import total_amount
from master_kassa.domain.states import OrderStatus
from master_kassa.llm.extra_work import ExplanationWriter, ReplyClassifier
from master_kassa.services.extra_work import ExtraWork, items_text
from master_kassa.services.orders import FlowError

from .common import action_of, message_action, send_long
from .keyboards import Action, button, keyboard
from .notifications import render as extra_renderer
from .texts import money
from .voice import transcribe_voice


def register_extra_work(dispatcher, billing, chat):
    extra = ExtraWork(billing, ReplyClassifier(chat), ExplanationWriter(chat))
    dispatcher["extra"] = extra
    dispatcher.include_router(build_router())
    return extra


class ExtraInput(StatesGroup):
    finding = State()
    answer = State()
    client_reply = State()


async def start_finding(message, state, runtime, order_id, actor):
    async with runtime.orders.sessions.begin() as session:
        order = await runtime.orders.master_order(session, order_id, actor)
        if order.status != OrderStatus.IN_PROGRESS:
            raise FlowError("Допработы можно предложить после начала ремонта.")
    await state.set_state(ExtraInput.finding)
    await state.set_data({"order_id": order_id})
    await message.answer(
        "Опишите голосом или текстом, что нашли и какие работы и детали нужны. "
        "В тексте можно добавить отдельные строки «Причина: …», «Срок: …» и «Если отложить: …»."
    )


async def choose_order(message: Message, command: CommandObject, state: FSMContext, runtime):
    actor = message.from_user.id
    if command.args and command.args.isdecimal() and len(command.args) <= 10:
        return await start_finding(message, state, runtime, int(command.args), actor)
    rows = [[button(f"Заказ №{order.id}", "x_new", order.id)]
            for order in await runtime.orders.master_orders(actor) if order.status == OrderStatus.IN_PROGRESS]
    if rows:
        await message.answer("Выберите заказ для допработ.", reply_markup=keyboard(*rows))
    else:
        await message.answer("У вас нет заказов на этапе ремонта.")


async def show_proposal(message, state, extra, action):
    order_id = (await state.get_data())["order_id"]
    draft_id, lines, unmatched = await extra.propose(order_id, action)
    if draft_id is None:
        text = "Уточните работы и количества и пришлите полный список ещё раз."
        if unmatched:
            text += "\n" + "\n".join(unmatched)
        return await send_long(message, text)
    await state.clear()
    await send_long(message, f"Допработы по заказу №{order_id}\n{items_text(lines)}\n"
                    f"Итого {money(total_amount(lines))}",
                    reply_markup=keyboard(
                        [button("Подтвердить смету", "x_confirm", order_id, str(draft_id))],
                        [button("Описать заново", "x_new", order_id)],
                    ))


async def finding_text(message: Message, state: FSMContext, extra):
    with extra.orders.expensive.admit(message.from_user.id):
        await show_proposal(message, state, extra, message_action(message, message.text))


async def finding_voice(message: Message, state: FSMContext, bot: Bot, runtime, extra):
    actor = message.from_user.id
    order_id = (await state.get_data())["order_id"]
    async with runtime.orders.sessions.begin() as session:
        await runtime.orders.master_order(session, order_id, actor)
    with runtime.orders.expensive.admit(actor):
        transcript = await transcribe_voice(bot, message.voice, runtime.stt)
        await show_proposal(message, state, extra, message_action(message, transcript))


async def new_extra(callback: CallbackQuery, callback_data: Action, state: FSMContext, runtime):
    await start_finding(callback.message, state, runtime, callback_data.order, callback.from_user.id)
    await callback.answer()


async def change_extra(callback: CallbackQuery, callback_data: Action, extra):
    order_id = callback_data.order
    target = int(callback_data.arg)
    if callback_data.verb == "x_confirm":
        outcome = await extra.confirm(order_id, target, action_of(callback, "Подтвердить смету допработ"))
        prompt = {"approved": "Допработы согласованы. Можно приступать.",
                  "awaiting": "Запрос на согласование отправлен клиенту."}.get(outcome, "Смета уже обработана.")
    elif callback_data.verb == "x_done":
        result = await extra.complete(order_id, target, action_of(callback, "Допработы выполнены"))
        prompt = "Допработы отмечены выполненными. " + (
            "Проверяем результат оплаты." if result else "Запросили согласие на оплату по ссылке."
        )
    else:
        await extra.retry_link(order_id, target, action_of(callback, "Получить новую ссылку на оплату допработ"))
        prompt = "Запрос новой ссылки принят."
    await callback.answer()
    await callback.message.answer(prompt)


async def reoffer_payment(callback: CallbackQuery, callback_data: Action, extra):
    draft_id, version = map(int, callback_data.arg.split("."))
    await extra.reoffer_payment(callback_data.order, draft_id, version,
                                action_of(callback, "Запросить оплату выполненных допработ снова"))
    await callback.answer()
    await callback.message.answer("Запрос отправлен клиенту.")


async def client_reply(callback: CallbackQuery, callback_data: Action, state: FSMContext, extra):
    order = callback_data.order
    draft_id, version = map(int, callback_data.arg.split("."))
    verb = callback_data.verb
    if verb == "x_reply":
        await extra.check_reply(order, draft_id, version, callback.from_user.id)
        sent = await callback.message.answer(
            "Напишите, согласны ли вы с этой сметой или какие позиции изменить. Можно задать вопрос мастеру.",
            reply_markup=ForceReply(),
        )
        await state.set_state(ExtraInput.client_reply)
        await state.update_data(extra_reply={"order": order, "draft": draft_id, "version": version,
                                             "message_id": sent.message_id})
    else:
        answer = "Согласен" if verb == "x_yes" else "Отказаться"
        outcome = await extra.reply(order, draft_id, version, action_of(callback, answer),
                                    choice="yes" if verb == "x_yes" else "no")
        prompt = (await state.get_data()).get("extra_reply")
        if prompt and (prompt["order"], prompt["draft"], prompt["version"]) == (order, draft_id, version):
            await finish_client_reply(state)
        await callback.message.answer(REPLIES[outcome])
    await callback.answer()


REPLIES = {
    "yes": "Согласие сохранено.",
    "no": "Отказ сохранён. Мастер получит уведомление.",
    "partial": "Передали мастеру новый состав работ. Попросим подтвердить обновлённую смету.",
    "question": "Вопрос отправлен мастеру.",
    "repeated": "Ваш ответ уже обработан.",
    "reoffered": "Сохранённая карта изменилась. Отправим новый запрос на оплату по ссылке.",
}


async def confirm_subset(callback: CallbackQuery, callback_data: Action, extra):
    outcome = await extra.confirm_selection(
        callback_data.order, int(callback_data.arg), action_of(callback, "Подтвердить состав"),
    )
    await callback.message.answer(REPLIES[outcome])
    await callback.answer()


async def client_reply_target(message: Message, state: FSMContext, extra, bot: Bot):
    actor = message.from_user.id
    replied_to = message.reply_to_message
    explicit = (await state.get_data()).get("extra_reply")
    if explicit and replied_to.message_id == explicit["message_id"]:
        target = explicit["order"], explicit["draft"], explicit["version"]
    else:
        target = await extra.find_reply(actor, reply_to=replied_to.message_id)
        if target is None and replied_to.from_user and replied_to.from_user.id == bot.id and replied_to.reply_markup:
            # Telegram may include the original buttons even when the send response was lost.
            for row in replied_to.reply_markup.inline_keyboard:
                reply_button = next((button for button in row
                                     if (button.callback_data or "").startswith("mk:x_reply:")), None)
                if reply_button:
                    action = Action.unpack(reply_button.callback_data)
                    target = await extra.find_reply(actor, uncertain_offer=(action.order, action.arg))
                    break
    return {"extra_target": target} if target else False


async def finish_client_reply(state):
    if await state.get_state() == ExtraInput.client_reply.state:
        await state.set_state(None)
    await state.update_data(extra_reply=None)


async def client_text(message: Message, extra, extra_target, state: FSMContext | None = None):
    result = await extra.reply(
        *extra_target, message_action(message, message.text), reply_to=message.reply_to_message.message_id,
    )
    if state is not None:
        await finish_client_reply(state)
    if result in REPLIES:
        await message.answer(REPLIES[result])


async def reply_to_offer(message: Message):
    await message.answer("Ответьте на сообщение с актуальной сметой допработ.")


async def ask_master(callback: CallbackQuery, callback_data: Action, state: FSMContext, extra):
    question_id = int(callback_data.arg)
    await extra.check_question(callback_data.order, question_id, callback.from_user.id)
    await callback.answer()
    sent = await callback.message.answer("Напишите ответ клиенту в ответ на это сообщение.", reply_markup=ForceReply())
    await state.set_data({"order_id": callback_data.order, "question_id": question_id,
                          "prompt_id": sent.message_id})
    await state.set_state(ExtraInput.answer)


async def master_answer(message: Message, state: FSMContext, extra):
    data = await state.get_data()
    if not message.reply_to_message or message.reply_to_message.message_id != data.get("prompt_id"):
        await message.answer("Ответьте на сообщение бота с просьбой написать ответ клиенту.")
        return
    sent = await extra.answer(data["order_id"], data["question_id"], message_action(message, message.text))
    await state.clear()
    await message.answer("Ответ отправлен клиенту." if sent else "На этот вопрос уже ответили.")


def build_router():
    router = Router(name="extra_work")
    plain_text = F.text & ~F.text.startswith("/")
    router.message.register(choose_order, Command("extra"))
    router.message.register(finding_text, ExtraInput.finding, plain_text)
    router.message.register(finding_voice, ExtraInput.finding, F.voice)
    router.message.register(client_text, StateFilter(None, ExtraInput.client_reply),
                            F.reply_to_message, plain_text, client_reply_target)
    router.message.register(reply_to_offer, ExtraInput.client_reply, plain_text)
    router.message.register(master_answer, ExtraInput.answer, plain_text)
    router.callback_query.register(new_extra, Action.filter(F.verb == "x_new"))
    router.callback_query.register(change_extra, Action.filter(F.verb.in_({"x_confirm", "x_done", "x_retry"})))
    router.callback_query.register(reoffer_payment, Action.filter(F.verb == "x_reoffer"))
    router.callback_query.register(client_reply, Action.filter(F.verb.in_({"x_yes", "x_no", "x_reply"})))
    router.callback_query.register(confirm_subset, Action.filter(F.verb == "x_subset"))
    router.callback_query.register(ask_master, Action.filter(F.verb == "x_answer"))
    return router


router = build_router()
