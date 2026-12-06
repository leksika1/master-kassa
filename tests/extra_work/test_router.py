from datetime import UTC, datetime
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, ForceReply, Message, Update, User
from sqlalchemy import select

from master_kassa.bot.extra_work import ask_master, extra_renderer, master_answer, register_extra_work
from master_kassa.bot.notifications import Delivery
from master_kassa.config import ConsentSettings
from master_kassa.db.models import EstimateLine


async def test_master_must_reply_to_exact_prompt_before_forwarding():
    saved = {}

    async def set_data(data):
        saved.update(data)

    state = SimpleNamespace(set_state=AsyncMock(), set_data=set_data, clear=AsyncMock(),
                            get_data=AsyncMock(return_value=saved))
    master = SimpleNamespace(id=11)
    request = AsyncMock(return_value=SimpleNamespace(message_id=42))
    callback = SimpleNamespace(from_user=master, message=SimpleNamespace(answer=request), answer=AsyncMock())
    extra = SimpleNamespace(check_question=AsyncMock(), answer=AsyncMock(return_value=True))
    await ask_master(callback, SimpleNamespace(order=1, arg="2"), state, extra)
    incoming = SimpleNamespace(from_user=master, message_id=44, text="Ответ для другого заказа",
                               reply_to_message=SimpleNamespace(message_id=43), answer=AsyncMock())
    await master_answer(incoming, state, extra)
    extra.answer.assert_not_awaited()
    state.clear.assert_not_awaited()
    assert isinstance(request.await_args.kwargs["reply_markup"], ForceReply)
    incoming.reply_to_message.message_id = 42
    await master_answer(incoming, state, extra)
    extra.answer.assert_awaited_once()
    state.clear.assert_awaited_once()


class TelegramSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.message_ids = count(100)
        self.messages = []
        self.bot_user = User(id=123, is_bot=True, first_name="Касса")

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, AnswerCallbackQuery):
            return True
        assert isinstance(method, SendMessage)
        sent = Message(
            message_id=next(self.message_ids), date=datetime.now(UTC), from_user=self.bot_user,
            chat=Chat(id=method.chat_id, type="private"), text=method.text, reply_markup=method.reply_markup,
        )
        self.messages.append(sent)
        return sent

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("This scenario does not download files")
        yield  # BaseSession requires an async iterator.


@pytest.mark.parametrize("withdraw_by_button", [False, True])
async def test_dispatcher_can_withdraw_prior_approval(shop, withdraw_by_button):
    order = await shop.start("0")
    await shop.propose(order)
    telegram = TelegramSession()
    dp = Dispatcher(runtime=SimpleNamespace(orders=shop.orders))
    register_extra_work(dp, shop.billing, shop.llm)
    async with Bot("123:local-stub", session=telegram) as bot:
        delivery = Delivery(shop.sessions, shop.orders.business_id, bot, fake=True,
                            consent_settings=ConsentSettings(quiet_hours="00:00-00:00"))
        await delivery.tick()
        offer = next(message for message in telegram.messages if "Согласны?" in message.text)
        client = User(id=22, is_bot=False, first_name="Клиент")

        async def click(message, number):
            data = message.reply_markup.inline_keyboard[0][0].callback_data
            callback = CallbackQuery(id=str(number), from_user=client, chat_instance="22",
                                     message=message, data=data)
            await dp.feed_update(bot, Update(update_id=number, callback_query=callback))

        await click(offer, 1)
        confirmation = telegram.messages[-1]
        assert confirmation.text == "Согласие сохранено."
        assert confirmation.reply_markup.inline_keyboard[0][0].text == "Отменить согласие"
        if withdraw_by_button:
            await click(confirmation, 2)
        else:
            incoming = Message(message_id=2, from_user=client, chat=confirmation.chat,
                               date=datetime.now(UTC), text="отменить")
            await dp.feed_update(bot, Update(update_id=2, message=incoming))
        assert telegram.messages[-1].text.startswith("Согласие отменено.")
        await delivery.tick()
        assert any("Клиент отменил согласие — не выполняйте" in message.text and message.chat.id == 11
                   for message in telegram.messages)


@pytest.mark.parametrize("shorten", [False, True])
async def test_dispatcher_text_to_extra_checkout(shop, shorten):
    order = await shop.start("0", card=False)
    telegram = TelegramSession()
    dp = Dispatcher(runtime=SimpleNamespace(orders=shop.orders))
    register_extra_work(dp, shop.billing, shop.llm)
    other_router = Router()
    other_messages = []

    @other_router.message()
    async def other_text(message: Message):
        other_messages.append(message.text)

    dp.include_router(other_router)
    event_ids = count(1)

    async with Bot("123:local-stub", session=telegram) as bot:
        delivery = Delivery(shop.sessions, shop.orders.business_id, bot, fake=True, renderer=extra_renderer)

        async def message(actor, text, reply_to=None):
            event = next(event_ids)
            incoming = Message(
                message_id=event, chat=Chat(id=actor, type="private"),
                from_user=User(id=actor, is_bot=False, first_name="Участник"), date=datetime.now(UTC),
                text=text, reply_to_message=reply_to,
            )
            await dp.feed_update(bot, Update(update_id=event, message=incoming))

        async def press(sent):
            event = next(event_ids)
            callback = CallbackQuery(
                id=str(event), from_user=User(id=sent.chat.id, is_bot=False, first_name="Участник"),
                chat_instance=str(sent.chat.id), message=sent, data=sent.reply_markup.inline_keyboard[0][0].callback_data,
            )
            await dp.feed_update(bot, Update(update_id=event, callback_query=callback))

        await message(11, f"/extra {order.id}")
        await message(11, "помпа; антифриз x 1" if shorten else "антифриз x 1")
        shop.llm.responses.append({"reason": "general"})
        await press(telegram.messages[-1])
        await delivery.tick()
        offer = next(sent for sent in telegram.messages if "Согласны?" in sent.text)
        await message(22, "Да, давайте!")
        unrelated = await bot.send_message(22, "Диагностика оплачена.")
        await message(22, "Вопрос по диагностике", unrelated)
        assert other_messages == ["Да, давайте!", "Вопрос по диагностике"]
        assert len(shop.llm.requests) == 1
        if shorten:
            async with shop.sessions() as session:
                coolant = await session.scalar(select(EstimateLine.id).where(
                    EstimateLine.kind == "extra", EstimateLine.code == "COOLANT",
                ))
            shop.llm.responses.append({
                "label": "partial", "confidence": 0.99,
                "selection": [{"line_id": coolant, "quantity_choice": "original"}],
            })
            await message(22, "Оставьте только антифриз", offer)
            await delivery.tick()
            preview = next(sent for sent in telegram.messages if "Подтвердите новый состав" in sent.text)
            assert preview.chat.id == 22 and "700 ₽" in preview.text
            assert not any("Проверьте обновлённую смету" in sent.text for sent in telegram.messages)
            await press(preview)
            await delivery.tick()
            revised = next(sent for sent in telegram.messages if "Проверьте обновлённую смету" in sent.text)
            assert revised.chat.id == 11 and "700 ₽" in revised.text
            shop.llm.responses.append({"reason": "general"})
            await press(revised)
            await delivery.tick()
            offer = next(sent for sent in reversed(telegram.messages) if "Согласны?" in sent.text)
        shop.llm.responses.append({"label": "yes", "confidence": 0.99, "selection": []})
        await message(22, "Да, давайте!", offer)
        await delivery.tick()
        done = next(sent for sent in telegram.messages if "Отметьте выполнение" in sent.text)
        assert shop.fake.calls["create_payment"] == 1
        await press(done)
        await delivery.tick()
        assert shop.fake.calls["create_payment"] == 2
        assert any("К оплате за допработы 700 ₽" in sent.text and sent.chat.id == 22 for sent in telegram.messages)
