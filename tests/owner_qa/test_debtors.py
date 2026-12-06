from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from master_kassa.bot.owner import send_debtor_reminder
from master_kassa.services.debtors import Debtor, PaymentRoute, Reminder
from master_kassa.services.owner_qa import OwnerQA


@pytest.mark.parametrize(("question", "expected"), [
    ("Как неделя по допработам?", 2),
    ("Кто ещё не рассчитался?", 2),
    ("Что по кассе за месяц?", 2),
    ("Какие заказы закрыл мастер?", 0),
])
async def test_money_questions_offer_reminders(seed, question, expected):
    qa = OwnerQA(seed.analytics, seed.provider, None)
    qa.debtors.count = AsyncMock(return_value=2)
    assert await qa.reminder_count(101, question) == expected
    assert qa.debtors.count.await_count == bool(expected)


async def test_long_url_keeps_the_reminder_short_and_clickable():
    debtor = Debtor(1, 2, 3, "Клиент", "К" * 500, [])
    payment = SimpleNamespace(amount=Decimal("1234.50"))
    url = "https://example.invalid/pay/" + "x" * 380
    bot = AsyncMock()
    await send_debtor_reminder(bot, Reminder(debtor, [PaymentRoute(payment, url=url)]))
    recipient, text = bot.send_message.await_args.args
    button = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert recipient == debtor.recipient
    assert "1 234,50 ₽" in text and len(text) <= 400
    assert button.url == url
