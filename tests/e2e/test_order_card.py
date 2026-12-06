import pytest

from .flows import JOIN, click, marker, new_order, say, settle
from .support import CLIENT, MASTER

pytestmark = pytest.mark.e2e
PUSH = "Диагностика готова, ссылка на оплату в карточке заказа ↑"
PAY = "Оплатить диагностику — 1 800 ₽"


def writes(bot):
    return [call for call in bot.tg.calls.entries if call.data.get("chat_id") == CLIENT
            and call.method in {"sendMessage", "editMessageText", "editMessageReplyMarkup"}]


@pytest.mark.parametrize("master_first", [True, False])
async def test_diagnostics_updates_the_opening_card_in_both_orders(bot, master_first):
    order = await new_order(bot)
    before = marker(bot)
    current = order.welcome
    if master_first:
        await click(bot, MASTER, "Диагностика готова", order.qr)
        current = await bot.tg.wait_message(CLIENT, contains="Диагностика готова —", button=JOIN, after=before)
        assert not bot.mcp.writes
    consent = await click(bot, CLIENT, JOIN, current, contains="Ссылки на оплату — согласие получено", button="3 000 ₽")
    if not master_first:
        await click(bot, MASTER, "Диагностика готова", order.qr)
    payment = await bot.mcp.wait_call("create_payment")
    link = await bot.tg.wait_message(CLIENT, button=PAY, after=before)
    await bot.tg.wait_message(CLIENT, contains=PUSH, after=before)
    assert consent["message_id"] == link["message_id"] == order.welcome["message_id"]
    assert next(button["url"] for button in bot.tg.buttons(link) if button["text"] == PAY) == payment.result["confirmation_url"]
    assert [call.method for call in writes(bot)] == ["sendMessage", "editMessageText", "editMessageText", "sendMessage"]
    before = marker(bot)
    await settle(bot, payment)
    paid = await bot.tg.wait_message(CLIENT, contains="Диагностика оплачена ✓", after=before)
    assert paid["message_id"] == order.welcome["message_id"]
    assert sum(row.method == "editMessageText" for row in writes(bot)) == 3
    assert sum(row.method == "sendMessage" for row in writes(bot)) == 3  # Card, push, receipt.


async def test_fixed_limit_changes_and_custom_reply_update_the_same_card(bot):
    order = await new_order(bot)
    card = await click(bot, CLIENT, JOIN, order.welcome, button="3 000 ₽")
    first = await click(bot, CLIENT, "3 000 ₽", card, contains="Лимит допработ: 3 000 ₽", button="✓ 3 000 ₽")
    second = await click(bot, CLIENT, "1 000 ₽", first, contains="Лимит допработ: 1 000 ₽", button="✓ 1 000 ₽")
    await bot.tg.press(CLIENT, "5 000 ₽", message=first)
    await bot.tg.calls.wait(lambda call: call.method == "answerCallbackQuery" and "устарел" in call.data.get("text", ""))
    prompt = await click(bot, CLIENT, "Своя сумма", second, contains="введите лимит в рублях")
    custom = await say(bot, CLIENT, "2500,50", reply_to=prompt, button="✓ Своя сумма")
    assert "Лимит допработ: 2 500,50 ₽" in custom["text"]
    assert {first["message_id"], second["message_id"], custom["message_id"]} == {order.welcome["message_id"]}
    assert sum(call.method == "sendMessage" for call in writes(bot)) == 2
    assert sum(call.method == "editMessageText" for call in writes(bot)) == 5  # Includes the stale refresh.


@pytest.mark.parametrize("outcome", [400, 0], ids=["rejected-edit", "lost-edit-response"])
async def test_unusable_edit_replaces_card_once(bot, outcome):
    order = await new_order(bot)
    bot.tg.fail_once("editMessageText", outcome, where=lambda data: data["chat_id"] == CLIENT)
    await bot.tg.press(CLIENT, JOIN, message=order.welcome)
    await bot.tg.calls.wait(lambda call: call.method == "editMessageReplyMarkup")
    replacement = bot.tg.history[CLIENT, max(mid for actor, mid in bot.tg.history if actor == CLIENT)]
    assert replacement["message_id"] != order.welcome["message_id"]
    assert not bot.tg.buttons(bot.tg.history[CLIENT, order.welcome["message_id"]])
    bot.tg.callback(CLIENT, order.welcome, f"mk:lim:{order.number}:0.unlimited")
    await bot.tg.calls.wait(lambda call: call.method == "answerCallbackQuery"
                            and "больше недоступен" in call.data.get("text", ""))
    picked = await click(bot, CLIENT, "3 000 ₽", replacement, button="✓ 3 000 ₽")
    assert picked["message_id"] == replacement["message_id"]
    assert sum(call.method == "sendMessage" for call in writes(bot)) == 2
    assert sum(call.method == "editMessageText" for call in writes(bot)) == 3
    assert sum(call.method == "editMessageReplyMarkup" for call in writes(bot)) == 1


async def test_lost_replacement_response_does_not_send_a_third_card(bot):
    order = await new_order(bot)
    bot.tg.fail_once("editMessageText", 400, where=lambda data: data["chat_id"] == CLIENT)
    bot.tg.lose_send_response(where=lambda data: data["chat_id"] == CLIENT)
    replacement = await click(bot, CLIENT, JOIN, order.welcome, button="3 000 ₽")
    assert replacement["message_id"] != order.welcome["message_id"]
    await bot.tg.press(CLIENT, JOIN, message=order.welcome)
    await bot.tg.calls.wait(lambda call: call.method == "answerCallbackQuery" and "устарел" in call.data.get("text", ""))
    picked = await click(bot, CLIENT, "3 000 ₽", replacement, button="✓ 3 000 ₽")
    assert picked["message_id"] == replacement["message_id"]
    await bot.tg.calls.wait(lambda call: call.method == "editMessageReplyMarkup")
    assert [call.method for call in writes(bot)] == [
        "sendMessage", "editMessageText", "sendMessage", "editMessageText", "editMessageReplyMarkup",
    ]
