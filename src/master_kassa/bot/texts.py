import re
from decimal import Decimal

START_CONSENT = (
    "За диагностику {amount} после её выполнения пришлём ссылку. "
    "Карту можно сохранить при оплате. "
    "Сохраните карту и задайте лимит, чтобы мелкие работы не задерживали ремонт и не нужно было "
    "каждый раз оплачивать по ссылке. "
    "После ремонта можем прислать итоговый счёт по заказу."
)
ACCEPT_CHECKOUT = "Согласен получать ссылки на оплату"
LIMIT_INSTRUCTIONS = (
    "Выберите общий лимит на выполненные допработы по этому заказу. "
    "С сохранённой карты можно оплатить работы в пределах лимита. "
    "Выберите «Спрашивать каждый раз», если хотите согласовывать каждую допработу."
)
MANUAL_ESTIMATE = "Введите код и количество для каждой позиции с новой строки. Например: {example} 1"
RECEIPT_STATUS = {
    "pending": "Чек регистрируется.",
    "succeeded": "Чек зарегистрирован.",
    "canceled": "Ошибка регистрации чека. Мастер уведомлён.",
}
EMOJI = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u200d\u20e3\ufe0e\ufe0f]")
PRICE_IN_NOTE = re.compile(r"₽|\bруб(?:\.|л[\w]*)?\b", re.IGNORECASE)


def money(value) -> str:
    number = Decimal(value)
    places = 0 if number == number.to_integral_value() else 2
    return format(number, f",.{places}f").replace(",", " ").replace(".", ",") + " ₽"


def moneyless(value) -> str:
    return format(Decimal(value).normalize(), "f").replace(".", ",")


def _master_note(value: str, max_length: int) -> str:
    # Keep prices in the generated estimate and payment fields.
    if PRICE_IN_NOTE.search(value):
        return ""
    note = " ".join(EMOJI.sub("", value).split())
    if len(note) > max_length:
        return note[:max_length - 1].rstrip() + "…"
    return note + "." if note and not note.endswith((".", "!", "?", "…")) else note


def extra_charge_text(amount, remaining, receipt_status, reason, items, *, fiscal=None):
    reason = _master_note(reason, 140)
    parts = ["Выполнили допработы.", items]
    if reason:
        parts.append(f"Комментарий мастера: {reason}")
    parts += [f"Списали {money(amount)}. Остаток лимита {money(remaining)}.", RECEIPT_STATUS[receipt_status]]
    if receipt_status == "succeeded" and fiscal:
        parts.append(f"Фискальный документ №{fiscal}.")
    return "\n".join(part for part in parts if part)


def extra_offer_text(explanation, items, terms, *, duration="", if_deferred=""):
    parts = [explanation]
    duration = _master_note(duration, 55)
    if_deferred = _master_note(if_deferred, 80)
    if duration:
        parts.append(f"Займёт {duration}")
    if if_deferred:
        parts.append(f"Если отложить: {if_deferred}")
    parts.extend([items, terms, "Согласны? Ответьте на это сообщение или нажмите кнопку."])
    return "\n".join(parts)


def final_work_text(amount, items):
    lines = ["Работы готовы."]
    lines.extend(f"{item['name']} × {moneyless(item['quantity'])} = {money(item['amount'])}" for item in items[:6])
    if len(items) > 6:
        remaining = len(items) - 6
        word = "позиций"
        if not 11 <= remaining % 100 <= 14:
            last_digit = remaining % 10
            if last_digit == 1:
                word = "позиция"
            elif 2 <= last_digit <= 4:
                word = "позиции"
        lines.append(f"и ещё {remaining} {word}")
    lines.append(f"К оплате за основной ремонт — {money(amount)}.")
    return "\n".join(lines)


DEBTORS_EMPTY = "Нет заказов для напоминания."
DEBTORS_CANCELED = "Рассылка отменена."
DEBTORS_OWNER = "Команда доступна владельцу."
DEBTORS_PREVIEW = (
    "Клиенты получат такое напоминание:\n"
    "«Напоминаем об оплате ремонта {авто}: {сумма}. Ссылка: …\n"
    "Если уже оплатили — просто проигнорируйте.»"
)
DEBTORS_ROW = "{client} · Заказ №{order} · {amount} · дней просрочки: {days}"
DEBTORS_TOTAL = "Отправлено: {sent}. Не удалось: {failed}."
DEBTOR_REMINDER = (
    "Напоминаем об оплате ремонта {asset}: {amount}. {payment}\n"
    "Если уже оплатили — просто проигнорируйте."
)
