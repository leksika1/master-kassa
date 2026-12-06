from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from master_kassa.bot.texts import money


class Action(CallbackData, prefix="mk"):
    verb: str
    order: int
    arg: str = ""


def button(text: str, verb: str, order: int, arg: str = "") -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=Action(verb=verb, order=order, arg=arg).pack())


def keyboard(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(row) for row in rows])


def limit_keyboard(order_id: int, version: int = 0, *, selected: str | None = None):
    def choice(label, value):
        return button(("✓ " if value == selected else "") + label, "lim", order_id, f"{version}.{value}")

    return keyboard(
        [choice(f"{amount:,} ₽".replace(",", " "), str(amount)) for amount in (1000, 3000, 5000)],
        [choice("Своя сумма", "custom")],
        [choice("Спрашивать каждый раз", "0")],
    )


class DebtorAction(CallbackData, prefix="debt"):
    verb: str
    preview: int = 0


def debtor_offer(count: int) -> InlineKeyboardMarkup:
    return keyboard([InlineKeyboardButton(text=f"Напомнить должникам ({count})",
                                          callback_data=DebtorAction(verb="open").pack())])


def debtor_confirmation(preview_id: int) -> InlineKeyboardMarkup:
    return keyboard([
        InlineKeyboardButton(text=text, callback_data=DebtorAction(verb=verb, preview=preview_id).pack())
        for text, verb in (("Отправить", "confirm"), ("Отмена", "cancel"))
    ])


def debtor_payment_buttons(order_id: int, routes) -> InlineKeyboardMarkup:
    multiple = len(routes) > 1
    rows = []
    for route in routes:
        if route.url:
            label = f"Оплатить {money(route.operation.amount)}" if multiple else "Перейти к оплате"
            rows.append([InlineKeyboardButton(text=label, url=route.url)])
        elif route.retry:
            label = f"Получить ссылку на {money(route.operation.amount)}" if multiple else "Получить новую ссылку"
            rows.append([button(label, route.retry, order_id, str(route.operation.id))])
    return keyboard(*rows)
