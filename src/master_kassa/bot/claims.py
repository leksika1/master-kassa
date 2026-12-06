import re
from decimal import Decimal

from aiogram import F, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.filters import Command, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from master_kassa.rules.consent import HumanAction
from master_kassa.services.claims import DECISIONS, refund_needs_warranty_decision
from master_kassa.services.orders import FlowError

from .common import action_of, message_action
from .texts import money

PAGE_SIZE = 8
COMPLAINT = re.compile(
    r"\b(?:после\s+ремонта.{0,100}\b(?<!не )(?:стучит|теч[её]т|глохнет|не\s+работает)"
    r"|(?:стучит|теч[её]т|глохнет|не\s+работает)\s+после\s+ремонта"
    r"|(?:снова|опять)\s+(?:стучит|теч[её]т|глохнет|не\s+работает)"
    r"|появил(?:ся|ась)\s+(?:стук|течь)"
    r"|(?:прошу\s+вернуть|верните\s+деньги))\b", re.IGNORECASE,
)


class ClaimInput(StatesGroup):
    complaint = State()
    order = State()
    visit_time = State()


class ClaimAction(CallbackData, prefix="claim"):
    verb: str
    ref: int
    version: int
    value: int = 0


def _button(text, verb, ref, version, value=0):
    callback = ClaimAction(verb=verb, ref=ref, version=version, value=value)
    return InlineKeyboardButton(text=text, callback_data=callback.pack())


def proposal_card(data):
    text = [f"Претензия №{data['claim_id']}"]
    if data.get("client_label"):
        text.append(f"Клиент: {data['client_label']}")
    text.extend([
        f"Обращение: {data['complaint']}",
        f"Предложение: {DECISIONS[data['decision']]}",
        data["owner_text"],
    ])
    if data.get("payment_label"):
        text.append(f"Платёж {data['payment_label']}")
    coverage = data.get("line_warranties")
    rule = data.get("warranty")
    if rule and not coverage:
        text.append(f"Гарантия по основанию предложения ({rule['category']}, {rule['days']} дн.): {rule['conditions']}")
    elif not coverage:
        text.append("Гарантийное основание не определено.")
    if data.get("amount"):
        text.append(f"Сумма возврата: {money(data['amount'])}")
        if data["exceeds_threshold"]:
            text.append("Сумма выше порога из настроек сервиса.")
    if coverage:
        selected = [coverage[str(index)] for index in data["line_indexes"]]
        rules = data.get("warranty_rules", {})
        for category in dict.fromkeys(line["category"] for line in selected):
            terms = rules.get(category)
            if terms:
                text.append(f"Гарантия ({category}, {terms['days']} дн.): {terms['conditions']}")
        text.append("Срок гарантии по выбранным позициям")
        for line in selected:
            covered = line["within_warranty_window"]
            status = "В пределах срока" if covered is True else "Вне срока" if covered is False else "Срок неизвестен"
            category = line["category"] or "категория неизвестна"
            period = f", {line['warranty_days']} дн." if line["warranty_days"] is not None else ""
            if line["warranty_end"]:
                period += f", {line['warranty_start'][:10]} — {line['warranty_end'][:10]}"
            text.append(f"• {line['description']} — {status} ({category}{period})")
    elif data.get("lines"):
        text.extend(f"• {line} — срок неизвестен" for line in data["lines"])
    ref, version = data["claim_id"], data["version"]
    payment_ref = data.get("payment_ref") or 0
    buttons, rows = [], []
    if data["state"] == "proposed":
        if refund_needs_warranty_decision(data):
            text.append("Для возврата по этим позициям требуется отдельное решение владельца.")
            rows.append([_button(f"Возврат по №{payment_ref} с исключением", "exception", ref, version, payment_ref)])
        else:
            label = f"Возврат по №{payment_ref}" if payment_ref else "Подтвердить"
            buttons.append(_button(label, "approve", ref, version, payment_ref))
    if data.get("payment_ref"):
        buttons.append(_button("Изменить", "edit", ref, version))
    buttons.append(_button("Отклонить", "reject", ref, version))
    return "\n".join(text), InlineKeyboardMarkup(inline_keyboard=[
        *rows, buttons, [_button("Выбрать платёж", "payments", ref, version)],
    ])


def _navigation(verb, ref, version, page, count):
    row = []
    if page > 0:
        row.append(_button("←", verb, ref, version, page - 1))
    if (page + 1) * PAGE_SIZE < count:
        row.append(_button("→", verb, ref, version, page + 1))
    return [row] if row else []


def _order_buttons(choices, source, page):
    start = page * PAGE_SIZE
    rows = [[_button(f"№{order} · {asset[:42]}", "order", source, 0, order)]
            for order, asset in choices[start:start + PAGE_SIZE]]
    return InlineKeyboardMarkup(inline_keyboard=rows + _navigation("orders", source, 0, page, len(choices)))


async def _start(message, state, runtime, complaint, *, explicit=False, actor=None, source=None):
    actor = message.from_user.id if actor is None else actor
    source = message.message_id if source is None else source
    choices = await runtime.claims.choices(actor, complaint)
    if not choices:
        if explicit:
            await message.answer("Откройте заказ по ссылке сервиса и отправьте описание проблемы.")
            return
        return UNHANDLED
    await state.update_data(claim_intake=None)
    if len(choices) == 1:
        await _submit(message, runtime, choices[0][0], actor, source, complaint)
        if await state.get_state() in (ClaimInput.complaint.state, ClaimInput.order.state):
            await state.set_state(None)
        return
    await state.set_state(ClaimInput.order)
    await state.update_data(claim_intake={"text": complaint, "message_id": source})
    await message.answer("По какому заказу возникла проблема?",
                         reply_markup=_order_buttons(choices, source, 0))


async def _submit(message, runtime, order_id, actor, source, complaint):
    action = HumanAction(actor, source, f"msg:{source}", complaint)
    claim_id = await runtime.claims.submit(order_id, action)
    await _acknowledge_claim(message, claim_id, order_id)


async def _acknowledge_claim(message, claim_id, order_id):
    await message.answer(f"Претензия №{claim_id} по заказу №{order_id} передана на рассмотрение.")


async def claim_command(message, command, state, runtime):
    if not command.args:
        await state.set_state(ClaimInput.complaint)
        await message.answer("Опишите проблему обычным сообщением. Если знаете номер заказа, укажите его.")
        return
    await _start(message, state, runtime, command.args, explicit=True)


async def _customer_text(message, runtime):
    business = await runtime.orders.business()
    actor = message.from_user.id
    return actor not in business.owner_tg_ids and actor not in business.master_tg_ids


async def client_text(message, state, runtime, extra=None):
    if not message.reply_to_message and COMPLAINT.search(message.text):
        return await _start(message, state, runtime, message.text)
    if extra is not None and await extra.has_awaiting_offer(message.from_user.id):
        await message.answer("Ответьте на актуальную смету допработ или нажмите в ней кнопку «Написать ответ».")
        return
    if not await runtime.orders.has_client_order(message.from_user.id):
        return UNHANDLED
    await state.update_data(claim_confirmation={"text": message.text, "message_id": message.message_id})
    await message.answer("Хотите сообщить о проблеме с заказом? Подтвердите отправку или используйте /claim.",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                             [_button("Отправить претензию", "intake", message.message_id, 0)],
                         ]))


async def confirm_intake(callback, callback_data, state, runtime):
    actor, source = callback.from_user.id, callback_data.ref
    pending = (await state.get_data()).get("claim_confirmation")
    if not pending or pending["message_id"] != source:
        existing = await runtime.claims.existing_submission(actor, f"msg:{source}")
        if existing is None:
            raise FlowError("Запрос устарел. Для претензии отправьте /claim и описание проблемы.")
        await callback.answer()
        return await _acknowledge_claim(callback.message, *existing)
    await callback.answer()
    await _start(callback.message, state, runtime, pending["text"], explicit=True, actor=actor, source=source)
    await state.update_data(claim_confirmation=None)


def visit_button(claim_id, *, master):
    label, verb = ("Предложить время", "suggest_visit") if master else ("Запросить время", "visit")
    return _button(label, verb, claim_id, 0)


async def request_visit(callback, callback_data, runtime):
    await runtime.claims.request_visit(callback_data.ref, callback.from_user.id)
    await callback.answer()
    await callback.message.answer("Мастер получил запрос и предложит время здесь.")


async def suggest_visit(callback, callback_data, state, runtime):
    await runtime.claims.suggest_visit(callback_data.ref, callback.from_user.id)
    await state.set_state(ClaimInput.visit_time)
    await state.update_data(visit_claim_id=callback_data.ref)
    await callback.answer()
    await callback.message.answer("Напишите, когда клиент может приехать на повторный осмотр.")


async def visit_time(message, state, runtime):
    claim_id = (await state.get_data())["visit_claim_id"]
    await runtime.claims.suggest_visit(claim_id, message.from_user.id, message_action(message, message.text))
    await state.set_state(None)
    await state.update_data(visit_claim_id=None)
    await message.answer("Предложение отправлено клиенту.")


async def claim_dialog_text(message, state, runtime):
    await _start(message, state, runtime, message.text, explicit=True)


async def select_order(callback, callback_data, state, runtime):
    pending = (await state.get_data()).get("claim_intake")
    if not pending or pending["message_id"] != callback_data.ref:
        if callback_data.verb == "order":
            existing = await runtime.claims.existing_submission(callback.from_user.id, f"msg:{callback_data.ref}")
            if existing is not None:
                await callback.answer()
                await _acknowledge_claim(callback.message, *existing)
                return
        raise FlowError("Список заказов устарел. Отправьте описание проблемы снова.")
    complaint = pending["text"]
    choices = await runtime.claims.choices(callback.from_user.id, complaint)
    if callback_data.verb == "orders":
        page = callback_data.value
        if not 0 <= page * PAGE_SIZE < len(choices):
            raise FlowError("Страница заказов недоступна.")
        await callback.answer()
        await callback.message.edit_reply_markup(
            reply_markup=_order_buttons(choices, pending["message_id"], page),
        )
        return
    order_id = callback_data.value
    if not any(choice[0] == order_id for choice in choices):
        raise FlowError("Заказ не найден среди ваших заказов.")
    await callback.answer()
    await _submit(callback.message, runtime, order_id, callback.from_user.id, pending["message_id"], complaint)


async def select_order_in_dialog(callback, callback_data, state, runtime):
    await select_order(callback, callback_data, state, runtime)
    if callback_data.verb == "order":
        await state.update_data(claim_intake=None)
        if await state.get_state() == ClaimInput.order.state:
            await state.set_state(None)


def _edit_card(items, selected, ref, version, page):
    start = page * PAGE_SIZE
    rows = []
    for index, item in enumerate(items[start:start + PAGE_SIZE], start=start):
        amount = Decimal(item["amount"]["value"]) * item["quantity"]
        mark = "✓ " if index in selected else "○ "
        rows.append([_button(f"{mark}{index + 1}. {item['description'][:32]} · {money(amount)}",
                             "toggle", ref, version, index)])
    rows.extend(_navigation("lines", ref, version, page, len(items)))
    rows.append([_button("Сохранить выбор", "save", ref, version)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def edit_refund(callback, callback_data, state, runtime):
    ref, version, verb, value = (callback_data.ref, callback_data.version, callback_data.verb,
                                 callback_data.value)
    items, selected = await runtime.claims.editable(ref, callback.from_user.id, version)
    if verb == "edit":
        await state.update_data(claim_editor={"ref": ref, "version": version, "indexes": selected})
        await callback.answer()
        await callback.message.answer("Выберите позиции для возврата целиком.",
                                      reply_markup=_edit_card(items, selected, ref, version, 0))
        return
    editor = (await state.get_data()).get("claim_editor")
    if not editor or (editor["ref"], editor["version"]) != (ref, version):
        raise FlowError("Откройте редактор из актуальной карточки претензии.")
    selected = editor["indexes"]
    if verb == "save":
        await callback.answer()
        await runtime.claims.change(ref, version, action_of(callback, "Изменить состав возврата"), selected)
        await state.update_data(claim_editor=None)
        await callback.message.edit_reply_markup(reply_markup=None)
        return
    page = value
    if verb == "toggle":
        if not 0 <= value < len(items):
            raise FlowError("Позиция не найдена.")
        selected = sorted(set(selected) ^ {value})
        await state.update_data(claim_editor={**editor, "indexes": selected})
        page = value // PAGE_SIZE
    if not 0 <= page * PAGE_SIZE < len(items):
        raise FlowError("Страница позиций недоступна.")
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=_edit_card(items, selected, ref, version, page))


async def decide(callback, callback_data, runtime):
    ref, version = callback_data.ref, callback_data.version
    await callback.answer()
    if callback_data.verb == "reject":
        await runtime.claims.reject(ref, version, action_of(callback, "Отклонить предложение"))
        status = "Предложение отклонено."
    else:
        exception = callback_data.verb == "exception"
        label = "Подтвердить с исключением по сроку гарантии" if exception else "Подтвердить предложение"
        await runtime.claims.approve(ref, version, action_of(callback, label), accept_warranty_exception=exception,
                                     payment_ref=callback_data.value)
        status = "Решение принято."
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(status)


async def select_refund_payment(callback, callback_data, runtime):
    ref, version, verb, value = (callback_data.ref, callback_data.version, callback_data.verb, callback_data.value)
    await callback.answer()
    if verb == "pay":
        await runtime.claims.select_payment(ref, version, action_of(callback, f"Выбрать платёж №{value}"), value)
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer("Платёж выбран. Откройте свежую карточку и выберите позиции.")
        return
    choices = await runtime.claims.payment_choices(ref, callback.from_user.id, version)
    if not choices:
        await callback.message.answer("По этому заказу нет успешных платежей.")
        return
    start = value * PAGE_SIZE
    if not 0 <= start < len(choices):
        raise FlowError("Страница платежей недоступна.")
    rows = [[_button(label, "pay", ref, version, choice)] for choice, label in choices[start:start + PAGE_SIZE]]
    await callback.message.answer("Выберите платёж для возврата:", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=rows + _navigation("payments", ref, version, value, len(choices)),
    ))


async def claim_text_available(message, state, runtime, other_dialog_active=None):
    if await state.get_state() is not None:
        return False
    return other_dialog_active is None or not await other_dialog_active(message, state, runtime)


def register_claims(dp, *, other_dialog_active=None):
    async def standalone_text(message, state, runtime):
        return await claim_text_available(message, state, runtime, other_dialog_active)

    router = Router(name="claims")
    plain_text = F.text & ~F.text.startswith("/")
    router.message.register(claim_command, Command("claim"))
    router.message.register(claim_dialog_text, StateFilter(ClaimInput.complaint, ClaimInput.order), plain_text)
    router.message.register(visit_time, ClaimInput.visit_time, plain_text)
    router.message.register(client_text, plain_text, standalone_text, _customer_text)
    router.callback_query.register(confirm_intake, ClaimAction.filter(F.verb == "intake"))
    router.callback_query.register(request_visit, ClaimAction.filter(F.verb == "visit"))
    router.callback_query.register(suggest_visit, ClaimAction.filter(F.verb == "suggest_visit"))
    router.callback_query.register(select_order_in_dialog, ClaimAction.filter(F.verb.in_({"order", "orders"})))
    router.callback_query.register(edit_refund, ClaimAction.filter(F.verb.in_({"edit", "toggle", "lines", "save"})))
    router.callback_query.register(select_refund_payment, ClaimAction.filter(F.verb.in_({"payments", "pay"})))
    router.callback_query.register(decide, ClaimAction.filter(F.verb.in_({"approve", "exception", "reject"})))
    dp.include_router(router)
