import pytest

from .flows import begin, click, diagnose, draft, marker, new_order, say, settle
from .openai_server import tool_results, tool_turn
from .support import CLIENT, MASTER, OTHER, OWNER
from .test_owner import owner_query, period

pytestmark = pytest.mark.e2e
OFFER = "Напомнить должникам (1)"
REMINDER = "Напоминаем об оплате"


async def callback_answer(bot, actor, label, message):
    query = await bot.tg.press(actor, label, message=message)
    return await bot.tg.calls.wait(
        lambda call: call.method == "answerCallbackQuery" and call.data["callback_query_id"] == query,
    )


async def test_owner_previews_and_sends_only_once_with_existing_link(harness):
    await harness.start()
    order = await new_order(harness)
    payment, checkout = await diagnose(harness, order)
    harness.llm.expect(tool_turn(("unpaid", {"older_than_days": 0})))
    harness.llm.expect(lambda body: {"metrics": list(tool_results(body)[-1]["metrics"])[:1]})
    offer = await say(harness, OWNER, "Кто ещё не оплатил?", button=OFFER)
    denied = await callback_answer(harness, OTHER, OFFER, offer)
    assert "владельцу" in denied.data["text"]
    preview = await click(harness, OWNER, OFFER, offer, button="Отправить")
    assert f"Клиент · Заказ №{order.number} · 1 800 ₽" in preview["text"]
    assert "дней просрочки: 0" in preview["text"]
    assert "Если уже оплатили — просто проигнорируйте" in preview["text"]
    for label in ("Отправить", "Отмена"):
        denied = await callback_answer(harness, OTHER, label, preview)
        assert "владельцу" in denied.data["text"]
    assert not any(REMINDER in row.get("text", "") for row in harness.tg.messages.entries
                   if row["chat"]["id"] == CLIENT)

    after = marker(harness)
    await click(harness, OWNER, "Отправить", preview, contains="Отправлено: 1. Не удалось: 0.")
    reminder = await harness.tg.wait_message(CLIENT, contains=REMINDER, after=after)
    assert payment.result["confirmation_url"] in reminder["text"]
    assert checkout["text"] != reminder["text"]
    assert len(reminder["text"]) <= 400
    assert len(harness.mcp.writes) == 1

    await harness.restart()
    await callback_answer(harness, OWNER, "Отправить", preview)
    still_unpaid = await say(harness, OWNER, "/debtors", button="Отправить")
    await click(harness, OWNER, "Отправить", still_unpaid, contains="Отправлено: 0. Не удалось: 0.")
    assert [row for row in harness.tg.messages.entries[after:]
            if row["chat"]["id"] == CLIENT and REMINDER in row.get("text", "")] == [reminder]
    assert len(harness.mcp.writes) == 1


async def test_confirmation_excludes_orders_paid_or_added_since_preview_and_can_be_canceled(bot):
    original = await new_order(bot)
    payment, _ = await diagnose(bot, original)
    offer = await say(bot, OWNER, "/unpaid", button=OFFER)
    canceled = await click(bot, OWNER, OFFER, offer, button="Отмена")
    await click(bot, OWNER, "Отмена", canceled, contains="Рассылка отменена")
    await callback_answer(bot, OWNER, "Отправить", canceled)

    preview = await say(bot, OWNER, "/debtors", button="Отправить")
    await settle(bot, payment)
    new = await new_order(bot)
    await diagnose(bot, new)
    after = marker(bot)
    await click(bot, OWNER, "Отправить", preview, contains="Отправлено: 0. Не удалось: 0.")
    assert not any(REMINDER in row.get("text", "") for row in bot.tg.messages.entries[after:]
                   if row["chat"]["id"] == CLIENT)
    assert len(bot.mcp.writes) == 2


async def test_expired_final_invoice_is_reissued_using_standing_consent(bot):
    async def consents():
        owner_query(bot, "consents", **period())
        return (await say(bot, OWNER, "Какие согласия записаны?", contains="Согласий:"))["text"]

    order = await new_order(bot)
    diagnostic, _ = await diagnose(bot, order)
    _, ready, _ = await settle(bot, diagnostic)
    working = await begin(bot, await draft(bot, ready))
    await click(bot, MASTER, "Работы готовы", working, contains="Работы завершены")
    invoice = await bot.mcp.wait_call("create_invoice")
    await bot.tg.wait_message(CLIENT, contains=invoice.result["url"])
    original_consents = await consents()
    preview = await say(bot, OWNER, "/debtors", button="Отправить")

    after = marker(bot)
    bot.mcp.expire_invoice(invoice.result["id"])
    await click(bot, OWNER, "Отправить", preview, contains="Отправлено: 1. Не удалось: 0.")
    reminder = await bot.tg.wait_message(CLIENT, contains=REMINDER, after=after)
    renewed = bot.mcp.writes[-1]
    assert renewed.name == "create_invoice" and renewed.result["id"] != invoice.result["id"]
    assert renewed.arguments["amount"] == invoice.arguments["amount"]
    assert renewed.arguments["receipt"] == invoice.arguments["receipt"]
    assert renewed.result["url"] in reminder["text"]
    assert await consents() == original_consents


async def test_canceled_diagnostics_link_requires_another_client_action(bot):
    order = await new_order(bot)
    payment, _ = await diagnose(bot, order)
    preview = await say(bot, OWNER, "/debtors", button="Отправить")
    after = marker(bot)
    bot.mcp.cancel(payment.result["id"])
    await click(bot, OWNER, "Отправить", preview, contains="Отправлено: 1. Не удалось: 0.")
    reminder = await bot.tg.wait_message(CLIENT, contains=REMINDER, after=after, button="Получить новую ссылку")
    assert payment.result["confirmation_url"] not in reminder["text"]
    assert len(bot.mcp.writes) == 1
    await click(bot, CLIENT, "Получить новую ссылку", reminder, contains="Запрос принят")
    renewed = bot.mcp.writes[-1]
    assert renewed.arguments["amount"] == payment.arguments["amount"]
    assert renewed.arguments["receipt"] == payment.arguments["receipt"]


async def test_blocked_recipient_is_suppressed_and_reported_as_failed(bot):
    await say(bot, OTHER, "/debtors", contains="доступна владельцу")
    order = await new_order(bot)
    await diagnose(bot, order)
    preview = await say(bot, OWNER, "/debtors", button="Отправить")
    bot.tg.fail_once("sendMessage", 403, where=lambda data: data["chat_id"] == CLIENT and REMINDER in data["text"])
    await click(bot, OWNER, "Отправить", preview, contains="Отправлено: 0. Не удалось: 1.")
    await say(bot, OWNER, "/debtors", contains="Нет заказов для напоминания")
    second = await new_order(bot)
    await diagnose(bot, second)
    await say(bot, OWNER, "/debtors", contains="Нет заказов для напоминания")
    assert len(bot.mcp.writes) == 2
