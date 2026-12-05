from decimal import Decimal

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from master_kassa.rules.consent import HumanAction
from master_kassa.services.claims import DECISIONS
from master_kassa.services.orders import FlowError

from .common import action_of
from .texts import money

router = Router(name="claims")
PAGE_SIZE = 8


class ClaimAction(CallbackData, prefix="claim"):
    verb: str
    ref: int
    version: int
    value: int = 0


def _button(text, verb, ref, version, value=0):
    callback = ClaimAction(verb=verb, ref=ref, version=version, value=value)
    return InlineKeyboardButton(text=text, callback_data=callback.pack())


def proposal_card(data):
    text = [
        f"Претензия №{data['claim_id']}",
        f"Клиент: {data['complaint']}",
        f"Предложение: {DECISIONS[data['decision']]}",
        data["owner_text"],
    ]
    rule = data.get("warranty")
    if rule:
        text.append(f"Гарантия ({rule['category']}, {rule['days']} дн.): {rule['conditions']}")
    else:
        text.append("Гарантийное основание не определено.")
    if data.get("amount"):
        text.append(f"Сумма возврата: {money(data['amount'])}")
        if data["exceeds_threshold"]:
            text.append("Сумма выше порога из настроек сервиса.")
        lines = data["lines"]
        text.extend(f"• {line}" for line in lines[:8])
        if len(lines) > 8:
            text.append(f"Ещё {len(lines) - 8} поз. Список доступен по кнопке «Изменить».")
    ref, version = data["claim_id"], data["version"]
    buttons = []
    if data["state"] == "proposed":
        buttons.append(_button("Подтвердить", "approve", ref, version))
    if data.get("payment_ref"):
        buttons.append(_button("Изменить", "edit", ref, version))
    buttons.append(_button("Отклонить", "reject", ref, version))
    return "\n".join(text), InlineKeyboardMarkup(inline_keyboard=[buttons])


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


async def _start(message, state, runtime, complaint, *, explicit=False):
    choices = await runtime.claims.choices(message.from_user.id, complaint)
    if not choices:
        if explicit:
            await message.answer("Откройте заказ по ссылке сервиса и отправьте описание проблемы.")
        return
    await state.update_data(claim_intake=None)
    if len(choices) == 1:
        await _submit(message, runtime, choices[0][0], message.from_user.id, message.message_id, complaint)
        return
    await state.update_data(claim_intake={"text": complaint, "message_id": message.message_id})
    await message.answer("По какому заказу возникла проблема?",
                         reply_markup=_order_buttons(choices, message.message_id, 0))


async def _submit(message, runtime, order_id, actor, source, complaint):
    action = HumanAction(actor, source, f"msg:{source}", complaint)
    claim_id = await runtime.claims.submit(order_id, action)
    await message.answer(f"Претензия №{claim_id} по заказу №{order_id} передана на рассмотрение.")


@router.message(Command("claim"))
async def claim_command(message, command, state, runtime):
    if not command.args:
        await message.answer("Опишите проблему обычным сообщением. Если знаете номер заказа, укажите его.")
        return
    await _start(message, state, runtime, command.args, explicit=True)


async def _customer_text(message, runtime):
    business = await runtime.orders.business()
    actor = message.from_user.id
    return actor not in business.owner_tg_ids and actor not in business.master_tg_ids


@router.message(F.text, ~F.text.startswith("/"), _customer_text)
async def client_text(message, state, runtime):
    await _start(message, state, runtime, message.text)


@router.callback_query(ClaimAction.filter(F.verb.in_({"order", "orders"})))
async def select_order(callback, callback_data, state, runtime):
    pending = (await state.get_data()).get("claim_intake")
    if not pending or pending["message_id"] != callback_data.ref:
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


@router.callback_query(ClaimAction.filter(F.verb.in_({"edit", "toggle", "lines", "save"})))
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


@router.callback_query(ClaimAction.filter(F.verb.in_({"approve", "reject"})))
async def decide(callback, callback_data, runtime):
    ref, version = callback_data.ref, callback_data.version
    await callback.answer()
    if callback_data.verb == "reject":
        await runtime.claims.reject(ref, version, action_of(callback, "Отклонить предложение"))
        status = "Предложение отклонено."
    else:
        await runtime.claims.approve(ref, version, action_of(callback, "Подтвердить предложение"))
        status = "Решение принято."
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(status)
