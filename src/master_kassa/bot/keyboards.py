from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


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
