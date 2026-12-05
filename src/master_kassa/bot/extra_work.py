from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, Message

from master_kassa.domain.estimate import total_amount
from master_kassa.domain.states import OrderStatus
from master_kassa.llm.extra_work import ExplanationWriter, ReplyClassifier
from master_kassa.services.extra_work import ExtraWork, NOTICE, items_text
from master_kassa.services.orders import FlowError

from .common import action_of, message_action, send_long
from .keyboards import Action, button, keyboard
from .notifications import render
from .texts import money

router = Router(name="extra_work")


def register_extra_work(dispatcher, billing, chat):
    extra = ExtraWork(billing, ReplyClassifier(chat), ExplanationWriter(chat))
    dispatcher["extra"] = extra
    dispatcher.include_router(router)
    return extra


class ExtraInput(StatesGroup):
    finding = State()
    answer = State()


def extra_renderer(notification, fake):
    if notification.kind != NOTICE:
        return render(notification, fake)
    order_id = notification.work_order_id
    data = notification.data
    buttons = [[button(label, verb, order_id, arg)] for label, verb, arg in data["buttons"]]
    return f"Заказ №{order_id}. {data['text']}", keyboard(*buttons) if buttons else None


async def start_finding(message, state, runtime, order_id, actor):
    async with runtime.orders.sessions.begin() as session:
        order = await runtime.orders.master_order(session, order_id, actor)
        if order.status != OrderStatus.IN_PROGRESS:
            raise FlowError("Допработы можно предложить после начала ремонта.")
    await state.set_state(ExtraInput.finding)
    await state.set_data({"order_id": order_id})
    await message.answer("Опишите голосом или текстом, что нашли и какие работы и детали нужны.")


@router.message(Command("extra"))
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


@router.message(ExtraInput.finding, F.text, ~F.text.startswith("/"))
async def finding_text(message: Message, state: FSMContext, extra):
    await show_proposal(message, state, extra, message_action(message, message.text))


@router.message(ExtraInput.finding, F.voice)
async def finding_voice(message: Message, state: FSMContext, bot: Bot, runtime, extra):
    if message.voice.duration > 240 or (message.voice.file_size or 0) > 19_000_000:
        raise FlowError("Пришлите запись до 4 минут или опишите работы текстом.")
    with TemporaryDirectory(prefix="master-kassa-extra-") as directory:
        path = Path(directory) / "finding.ogg"
        await bot.download(message.voice, destination=path)
        transcript = await runtime.stt.transcribe(path)
    await show_proposal(message, state, extra, message_action(message, transcript))


@router.callback_query(Action.filter(F.verb == "x_new"))
async def new_extra(callback: CallbackQuery, callback_data: Action, state: FSMContext, runtime):
    await start_finding(callback.message, state, runtime, callback_data.order, callback.from_user.id)
    await callback.answer()


@router.callback_query(Action.filter(F.verb.in_({"x_confirm", "x_done", "x_retry"})))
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


@router.callback_query(Action.filter(F.verb.in_({"x_yes", "x_no", "x_reply"})))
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
        await state.update_data(extra_reply={"order": order, "draft": draft_id, "version": version,
                                             "message_id": sent.message_id})
    else:
        answer = "Согласен" if verb == "x_yes" else "Отказаться"
        outcome = await extra.reply(order, draft_id, version, action_of(callback, answer),
                                    choice="yes" if verb == "x_yes" else "no")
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


async def client_reply_target(message: Message, state: FSMContext, extra):
    actor = message.from_user.id
    replied_to = message.reply_to_message.message_id
    explicit = (await state.get_data()).get("extra_reply")
    if explicit and replied_to == explicit["message_id"]:
        target = explicit["order"], explicit["draft"], explicit["version"]
    else:
        target = await extra.find_reply(actor, reply_to=replied_to)
    return {"extra_target": target} if target else False


@router.message(StateFilter(None), F.reply_to_message, F.text, ~F.text.startswith("/"), client_reply_target)
async def client_text(message: Message, extra, extra_target):
    result = await extra.reply(
        *extra_target, message_action(message, message.text), reply_to=message.reply_to_message.message_id,
    )
    if result in REPLIES:
        await message.answer(REPLIES[result])


@router.callback_query(Action.filter(F.verb == "x_answer"))
async def ask_master(callback: CallbackQuery, callback_data: Action, state: FSMContext, extra):
    question_id = int(callback_data.arg)
    await extra.check_question(callback_data.order, question_id, callback.from_user.id)
    await state.set_state(ExtraInput.answer)
    await state.set_data({"order_id": callback_data.order, "question_id": question_id})
    await callback.answer()
    await callback.message.answer("Напишите ответ клиенту.")


@router.message(ExtraInput.answer, F.text, ~F.text.startswith("/"))
async def master_answer(message: Message, state: FSMContext, extra):
    data = await state.get_data()
    await extra.answer(data["order_id"], data["question_id"], message_action(message, message.text))
    await state.clear()
    await message.answer("Ответ отправлен клиенту.")
