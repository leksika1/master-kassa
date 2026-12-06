from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO

import qrcode
from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from master_kassa.db.models import Client
from master_kassa.domain.estimate import total_amount
from master_kassa.domain.states import OrderStatus
from master_kassa.llm.parser import EstimateParseError
from master_kassa.services.extra_work import ExtraWork
from master_kassa.services.orders import FlowError, decode_contact

from .common import action_of, send_long
from .keyboards import Action, button, keyboard
from .texts import MANUAL_ESTIMATE, money, moneyless
from .voice import transcribe_voice

LABELS = {
    OrderStatus.ACCEPTED: "принят",
    OrderStatus.DIAGNOSTICS_PAID: "диагностика оплачена",
    OrderStatus.ESTIMATE_CONFIRMED: "смета подтверждена",
    OrderStatus.IN_PROGRESS: "в работе",
    OrderStatus.DONE: "работы завершены",
    OrderStatus.PAID: "оплачен",
}


class Intake(StatesGroup):
    name = State()
    contact = State()
    asset = State()


class EstimateInput(StatesGroup):
    transcript = State()
    manual = State()


async def create_order(message: Message, state: FSMContext, runtime):
    business = await runtime.orders.business()
    if message.from_user.id not in business.master_tg_ids:
        raise FlowError("Команда доступна мастеру.")
    await state.clear()
    await state.set_state(Intake.name)
    await message.answer("Как зовут клиента?")


async def intake_name(message: Message, state: FSMContext):
    if not 1 <= len(message.text.strip()) <= 128:
        raise FlowError("Введите имя клиента, до 128 символов.")
    await state.update_data(name=message.text.strip())
    await state.set_state(Intake.contact)
    await message.answer("Укажите телефон с кодом страны или email для чека.")


async def intake_contact(message: Message, state: FSMContext, runtime):
    decode_contact(message.text)
    await state.update_data(contact=message.text.strip())
    await state.set_state(Intake.asset)
    await message.answer(runtime.orders.catalog.messages.object_prompt)


async def intake_asset(message: Message, state: FSMContext, bot: Bot, runtime):
    profile = await bot.me()
    order = await runtime.orders.create(message.from_user.id, asset=message.text, **await state.get_data())
    await state.clear()
    link = f"https://t.me/{profile.username}?start={order.order_token}"
    buffer = BytesIO()
    qrcode.make(link).save(buffer, format="PNG")
    await message.answer_photo(
        BufferedInputFile(buffer.getvalue(), filename="order-qr.png"),
        caption=f"Заказ №{order.id}. Передайте клиенту QR или ссылку\n{link}",
        reply_markup=keyboard([button("Диагностика готова", "diag", order.id)]),
    )


async def active_orders(message: Message, runtime):
    rows = [[button(f"№{row.id} · {LABELS[row.status]}", "open", row.id)]
            for row in await runtime.orders.master_orders(message.from_user.id)]
    if not rows:
        await message.answer("Активных заказов нет.")
    else:
        await message.answer("Выберите заказ.", reply_markup=keyboard(*rows))


MASTER_VERBS = {"open", "diag", "draft", "edit", "confirm", "begin", "done", "close"}


async def master_action(callback: CallbackQuery, callback_data: Action, state: FSMContext, runtime, bot: Bot):
    verb, order_id = callback_data.verb, callback_data.order
    actor = callback.from_user.id
    async with runtime.orders.sessions.begin() as session:
        order = await runtime.orders.master_order(session, order_id, actor)
        if verb == "open":
            client = await session.get(Client, order.client_id)
            checkout, _ = await runtime.billing.checkout_view(session, order, client)
            declined = await ExtraWork.declined_payments(session, order)
    message = callback.message
    if verb == "open":
        buttons = {
            OrderStatus.ACCEPTED: ("Диагностика готова", "diag"),
            OrderStatus.DIAGNOSTICS_PAID: ("Подготовить смету", "draft"),
            OrderStatus.ESTIMATE_CONFIRMED: ("Начать работы", "begin"),
            OrderStatus.IN_PROGRESS: ("Работы готовы", "done"),
            OrderStatus.PAID: ("Закрыть заказ", "close"),
        }
        option = buttons.get(order.status)
        rows = [[button(*option, order.id)]] if option else []
        if order.status == OrderStatus.DIAGNOSTICS_PAID:
            rows.append([manual_button(order.id)])
        if order.status == OrderStatus.IN_PROGRESS:
            rows.append([button("Предложить допработы", "x_new", order.id)])
        for draft in declined:
            rows.append([button(f"Запросить оплату снова · {money(draft.amount)}", "x_reoffer", order.id,
                                f"{draft.id}.{draft.details['offer_version']}")])
        text = f"Заказ №{order.id} · {LABELS.get(order.status, 'закрыт')}"
        hint = {
            "checkout": "Клиенту доступна ссылка на оплату.",
            "checkout_processing": "Проверяем статус оплаты.",
            "final_offer": "Клиент может выбрать способ оплаты в заказе.",
            "payment_failed_client": "Оплата отменена. Клиент может запросить новую ссылку в заказе.",
        }.get(checkout)
        if hint:
            text += "\n" + hint
            if checkout != "checkout_processing":
                profile = await bot.me()
                text += f"\nСсылка на заказ для клиента\nhttps://t.me/{profile.username}?start={order.order_token}"
        await message.answer(text, reply_markup=keyboard(*rows) if rows else None)
    elif verb == "diag":
        result = await runtime.billing.diagnostics_ready(order_id, action_of(callback, "Диагностика готова"))
        await message.answer(
            "Оплата диагностики запрошена." if result else
            "Диагностика отмечена. Ссылку получит клиент, который открыл заказ и согласился получать ссылки."
        )
    elif verb in {"draft", "edit"}:
        if order.status != OrderStatus.DIAGNOSTICS_PAID:
            raise FlowError("Эту смету уже нельзя изменить.")
        await state.clear()
        await state.update_data(order_id=order.id, version=order.revision)
        if verb == "draft":
            await state.set_state(EstimateInput.transcript)
            await message.answer("Пришлите список работ голосом или текстом.",
                                 reply_markup=keyboard([manual_button(order.id)]))
        else:
            await state.set_state(EstimateInput.manual)
            items = [item for item in runtime.orders.catalog.items if not item.diagnostics]
            catalog = "\n".join(f"{item.code} · {item.name} ({item.unit})" for item in items)
            await send_long(message, MANUAL_ESTIMATE.format(example=items[0].code) + "\n\n" + catalog)
    elif verb == "confirm":
        await runtime.orders.confirm(order_id, int(callback_data.arg), action_of(callback, "Подтвердить смету"))
        if await state.get_state() in (EstimateInput.transcript.state, EstimateInput.manual.state):
            if (await state.get_data()).get("order_id") == order_id:
                await state.clear()
        await message.answer("Смета подтверждена.", reply_markup=keyboard([button("Начать работы", "begin", order_id)]))
    elif verb == "begin":
        await runtime.orders.begin_work(order_id, actor)
        await message.answer("Работы начаты.", reply_markup=keyboard(
            [button("Предложить допработы", "x_new", order_id)], [button("Работы готовы", "done", order_id)],
        ))
    elif verb == "done":
        await runtime.billing.finish_work(order_id, action_of(callback, "Работы готовы"))
        await message.answer("Работы завершены. Клиенту предложена оплата.")
    elif verb == "close":
        await runtime.orders.close(order_id, actor)
        await message.answer("Заказ закрыт.")
    await callback.answer()


async def show_draft(message: Message, order_id: int, revision: int, lines, unmatched):
    parts = [f"Смета по заказу №{order_id}"]
    parts.extend(f"{row.name} · {moneyless(row.quantity)} {row.unit} · {money(row.total)}" for row in lines)
    parts.append(f"Итого {money(total_amount(lines))}")
    if unmatched:
        parts.append("Уточните позиции\n" + "\n".join(unmatched))
    options = [button("Изменить", "edit", order_id)]
    if lines and not unmatched:
        options.insert(0, button("Подтвердить", "confirm", order_id, str(revision)))
    await send_long(message, "\n".join(parts), reply_markup=keyboard(options))


def manual_button(order_id):
    return button("Ввести вручную", "edit", order_id)


async def show_transcript_draft(message, runtime, order_id, transcript, started=None):
    try:
        result = await runtime.orders.propose_transcript(order_id, message.from_user.id, transcript, started)
    except EstimateParseError as exc:
        await message.answer(str(exc), reply_markup=keyboard([manual_button(order_id)]))
        return
    await show_draft(message, order_id, *result)


async def text_estimate(message: Message, state: FSMContext, runtime):
    order_id = (await state.get_data())["order_id"]
    with runtime.orders.expensive.admit(message.from_user.id):
        await show_transcript_draft(message, runtime, order_id, message.text)


async def voice_estimate(message: Message, bot: Bot, state: FSMContext, runtime):
    started = datetime.now(UTC)
    order_id = (await state.get_data())["order_id"]
    actor = message.from_user.id
    async with runtime.orders.sessions.begin() as session:
        await runtime.orders.master_order(session, order_id, actor)
    with runtime.orders.expensive.admit(actor):
        transcript = await transcribe_voice(bot, message.voice, runtime.stt)
        await show_transcript_draft(message, runtime, order_id, transcript, started)


async def manual_estimate(message: Message, state: FSMContext, runtime):
    data = await state.get_data()
    items = []
    try:
        for line in message.text.strip().splitlines():
            code, quantity = line.strip().split()
            items.append((code.upper(), Decimal(quantity.replace(",", "."))))
    except (ValueError, InvalidOperation):
        raise FlowError("Введите в каждой строке код позиции и количество через пробел.") from None
    result = await runtime.orders.propose(
        data["order_id"], message.from_user.id, items, expected_revision=data["version"],
    )
    await state.clear()
    await show_draft(message, data["order_id"], *result)


def build_router():
    router = Router(name="master")
    plain_text = F.text & ~F.text.startswith("/")
    router.message.register(create_order, Command("new"))
    router.message.register(intake_name, Intake.name, plain_text)
    router.message.register(intake_contact, Intake.contact, plain_text)
    router.message.register(intake_asset, Intake.asset, plain_text)
    router.message.register(active_orders, Command("orders"))
    router.callback_query.register(master_action, Action.filter(F.verb.in_(MASTER_VERBS)))
    router.message.register(text_estimate, EstimateInput.transcript, plain_text)
    router.message.register(voice_estimate, EstimateInput.transcript, F.voice)
    router.message.register(manual_estimate, EstimateInput.manual, plain_text)
    return router


router = build_router()
