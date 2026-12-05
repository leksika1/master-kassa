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


def limit_keyboard(order_id: int, version: int = 0):
    return keyboard(
        [button(f"{amount:,} ₽".replace(",", " "), "lim", order_id, f"{version}.{amount}")
         for amount in (1000, 3000, 5000)],
        [button("Своя сумма", "lim", order_id, f"{version}.custom"),
         button("Без лимита", "lim", order_id, f"{version}.unlimited")],
        [button("Только с согласованием", "lim", order_id, f"{version}.0")],
    )
