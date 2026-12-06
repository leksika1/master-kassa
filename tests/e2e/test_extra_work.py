import pytest

from .flows import EXTRA, check_receipt, click, finish, in_progress, invoice, marker, say, settle
from .postgres import connect
from .support import CLIENT, MASTER

pytestmark = pytest.mark.e2e


async def propose(bot, working, *, code="FILTER_OIL", phrase="масляный фильтр", quantity=1, covered=False, notes=""):
    await click(bot, MASTER, EXTRA, working, contains="Опишите голосом или текстом")
    bot.llm.estimate(phrase, (code, quantity, phrase))
    proposal = await say(bot, MASTER, f"{phrase}\n{notes}" if notes else phrase, button="Подтвердить смету")
    if not covered:
        bot.llm.expect({"reason": "general"})
    after = marker(bot)
    await click(bot, MASTER, "Подтвердить смету", proposal)
    return after


async def test_limit_covers_completed_work_then_requires_separate_approval(bot):
    order, working, original = await in_progress(bot, save_card=True, limit="1 000 ₽")
    after = await propose(bot, working, covered=True, notes="Причина: Старый фильтр забит.")
    notice = await bot.tg.wait_message(CLIENT, contains="в рамках вашего лимита", after=after)
    assert "720 ₽" in notice["text"]
    ready = await bot.tg.wait_message(MASTER, button="Допработы выполнены", after=after)
    assert len(bot.mcp.writes) == 1
    after = marker(bot)
    await click(bot, MASTER, "Допработы выполнены", ready, contains="Проверяем результат оплаты")
    first = bot.mcp.writes[-1]
    check_receipt(first, "720.00")
    assert first.arguments["payment_method_id"] == f"card-{original.result['id']}"
    paid = await bot.tg.wait_message(CLIENT, contains="Списали 720 ₽", after=after)
    assert all(part in paid["text"] for part in (
        "Фильтр масляный", "Старый фильтр забит", "Остаток лимита 280 ₽", "Чек зарегистрирован",
    ))

    after = await propose(bot, working, code="COOLANT", phrase="антифриз",
                          notes="Срок: 30 минут\nЕсли отложить: двигатель может перегреться")
    consent = await bot.tg.wait_message(CLIENT, contains="700 ₽", button="Согласен", after=after)
    assert "Займёт 30 минут" in consent["text"] and "двигатель может перегреться" in consent["text"]
    assert len(bot.mcp.writes) == 2
    after = marker(bot)
    await click(bot, CLIENT, "Согласен", consent, contains="Согласие сохранено")
    ready = await bot.tg.wait_message(MASTER, button="Допработы выполнены", after=after)
    assert len(bot.mcp.writes) == 2
    after = marker(bot)
    await click(bot, MASTER, "Допработы выполнены", ready, contains="Проверяем результат оплаты")
    second = bot.mcp.writes[-1]
    check_receipt(second, "700.00")
    await bot.tg.wait_message(CLIENT, contains="(допработы). Чек зарегистрирован", after=after)
    assert len(bot.mcp.writes) == 3


async def test_declined_extra_does_not_charge(bot):
    _, working, _ = await in_progress(bot, save_card=True)
    after = await propose(bot, working)
    approval = await bot.tg.wait_message(CLIENT, button="Отказаться", after=after)
    await click(bot, CLIENT, "Отказаться", approval, contains="Отказ сохранён")
    await bot.tg.wait_message(MASTER, contains="Клиент отказался от допработ", after=after)
    await click(bot, CLIENT, "Согласен", approval, contains="уже обработан")
    assert len(bot.mcp.writes) == 1


async def test_order_cannot_close_until_approved_extra_is_paid(bot):
    order, working, _ = await in_progress(bot, save_card=True)
    after = await propose(bot, working)
    consent = await bot.tg.wait_message(CLIENT, button="Согласен", after=after)
    await click(bot, CLIENT, "Согласен", consent, contains="Согласие сохранено")
    ready = await bot.tg.wait_message(MASTER, button="Допработы выполнены", after=after)
    offer = await finish(bot, order, working)
    main_bill = await invoice(bot, order, offer)
    _, paid, _ = await settle(bot, main_bill, purpose="ремонт")
    await click(bot, MASTER, "Закрыть заказ", paid, contains="после оплаты согласованных допработ")
    after = marker(bot)
    await click(bot, MASTER, "Допработы выполнены", ready, contains="Проверяем результат оплаты")
    await bot.tg.wait_message(CLIENT, contains="(допработы). Чек зарегистрирован", after=after)
    await click(bot, MASTER, "Закрыть заказ", paid, contains="Заказ закрыт")
    assert len(bot.mcp.writes) == 3


@pytest.mark.parametrize("has_markup", [True, False])
async def test_reply_to_extra_offer_with_lost_send_response(bot, database_url, has_markup):
    _, working, _ = await in_progress(bot, save_card=True)
    bot.tg.lose_send_response(where=lambda data: "Согласны?" in data["text"])
    after = await propose(bot, working, code="COOLANT", phrase="антифриз")
    offer = await bot.tg.wait_message(CLIENT, button="Написать ответ", after=after)
    question = "Почему нужно менять антифриз?"
    connection = await connect(database_url)
    try:
        if has_markup:
            bot.llm.expect({"label": "question", "confidence": 0.99, "selection": []})
        else:
            offer = {key: value for key, value in offer.items() if key != "reply_markup"}
        bot.tg.text(CLIENT, question, reply_to=offer)
        update_id = bot.tg.update_id
        await bot.tg.calls.wait(lambda call: call.method == "getUpdates" and call.data.get("offset", 0) > update_id)
        assert await connection.fetchval("SELECT count(*) FROM approvals WHERE type = 'client_claim'") == 0
        assert await connection.fetchval(
            "SELECT count(*) FROM approvals WHERE raw_text = $1 AND details->>'classification' = 'question'", question,
        ) == int(has_markup)
        expected = "Вопрос отправлен мастеру" if has_markup else "Написать ответ"
        await bot.tg.wait_message(CLIENT, contains=expected, after=after)
        assert await connection.fetchval(
            "SELECT count(*) FROM notifications WHERE delivery_uncertain_at IS NOT NULL AND data->>'offer' IS NOT NULL",
        ) == 1
        sends = [call for call in bot.tg.calls.entries
                 if call.method == "sendMessage" and "Согласны?" in call.data["text"]]
        assert [call.status for call in sends] == [0]
    finally:
        await connection.close()
