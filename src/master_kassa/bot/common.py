from aiogram.types import CallbackQuery, Message

from master_kassa.rules.consent import HumanAction


def action_of(callback: CallbackQuery, text: str) -> HumanAction:
    return HumanAction(callback.from_user.id, callback.message.message_id, f"cb:{callback.id}", text)


def message_action(message: Message, text: str) -> HumanAction:
    return HumanAction(message.from_user.id, message.message_id, f"msg:{message.message_id}", text)


async def send_long(message: Message, text: str, **last_kwargs):
    lines = text.splitlines()
    parts = []
    current = ""
    for line in lines:
        while len(line) > 3700:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:3700])
            line = line[3700:]
        if len(current) + len(line) + 1 > 3700:
            parts.append(current)
            current = ""
        current += ("\n" if current else "") + line
    for part in parts:
        await message.answer(part)
    if current:
        await message.answer(current, **last_kwargs)
