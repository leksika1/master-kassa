import pytest

from .flows import CARD, INVOICE, check_receipt, click, finish, in_progress, invoice, marker, settle
from .support import CLIENT, MASTER, OTHER

pytestmark = pytest.mark.e2e


async def test_client_chooses_invoice_and_receives_receipt(bot):
    order, working, _ = await in_progress(bot, save_card=True, two_lines=True)
    offer = await finish(bot, order, working)
    assert "К оплате за основной ремонт — 2 320 ₽" in offer["text"]
    assert "Работы готовы" in offer["text"]
    assert "Замена масла в двигателе × 1 = 1 600 ₽" in offer["text"]
    assert "Фильтр масляный × 1 = 720 ₽" in offer["text"]
    assert len(bot.mcp.writes) == 1
    call = await invoice(bot, order, offer, amount="2320.00")
    _, paid, receipt = await settle(bot, call, purpose="ремонт")
    assert "Замена масла" in receipt["text"] and "Фильтр масляный" in receipt["text"]
    await click(bot, MASTER, "Закрыть заказ", paid, contains="Заказ закрыт")


async def test_client_without_saved_card_receives_invoice_under_standing_consent(bot):
    order, working, _ = await in_progress(bot)
    after = marker(bot)
    await click(bot, MASTER, "Работы готовы", working, contains="Работы завершены")
    call = await bot.mcp.wait_call("create_invoice")
    check_receipt(call, "1600.00", email="customer-e2e@example.invalid")
    card = await bot.tg.wait_message(order.client, contains=call.result["url"], after=after)
    assert "Работы готовы" in card["text"]
    assert "Замена масла в двигателе × 1 = 1 600 ₽" in card["text"]
    assert "К оплате за основной ремонт — 1 600 ₽" in card["text"]
    await settle(bot, call, purpose="ремонт")
    assert [row.name for row in bot.mcp.writes] == ["create_payment", "create_invoice"]


async def test_saved_card_requires_explicit_consent_and_stale_button_cannot_recharge(bot):
    order, working, diagnostics = await in_progress(bot, save_card=True)
    offer = await finish(bot, order, working)
    assert "Списать с карты *1234?" in offer["text"]
    assert len(bot.mcp.writes) == 1
    after = marker(bot)
    mark = len(bot.mcp.calls.entries)
    await click(bot, CLIENT, CARD, offer, contains="Запрос принят")
    call = await bot.mcp.wait_call("create_payment", after=mark)
    check_receipt(call, "1600.00")
    assert call.arguments["payment_method_id"] == f"card-{diagnostics.result['id']}"
    await bot.tg.wait_message(CLIENT, contains="(ремонт). Чек зарегистрирован", after=after)
    await click(bot, CLIENT, CARD, offer, contains="Эта оплата сейчас недоступна")
    assert len(bot.mcp.writes) == 2


@pytest.mark.parametrize("outcome", ["canceled", "expired"])
async def test_closed_invoice_can_be_retried_once(bot, outcome):
    order, working, _ = await in_progress(bot, save_card=True)
    offer = await finish(bot, order, working)
    initial = await invoice(bot, order, offer)
    await click(bot, CLIENT, INVOICE, offer, contains="уже есть оплата или действующая ссылка")
    after = marker(bot)
    if outcome == "expired":
        bot.mcp.expire_invoice(initial.result["id"])
    else:
        bot.mcp.cancel(initial.result["id"])
    retry = await bot.tg.wait_message(CLIENT, contains="отменена", button="Новый счёт", after=after)
    await click(bot, CLIENT, "Новый счёт", retry, contains="Запрос принят")
    recreated = bot.mcp.writes[-1]
    check_receipt(recreated, "1600.00")
    assert recreated.result["id"] != initial.result["id"]
    await bot.tg.wait_message(CLIENT, contains=recreated.result["url"], after=after)
    await click(bot, CLIENT, "Новый счёт", retry, contains="уже есть оплата или действующая ссылка")
    await settle(bot, recreated, purpose="ремонт")
    assert [call.name for call in bot.mcp.writes] == ["create_payment", "create_invoice", "create_invoice"]


async def test_reminder_and_foreign_client_denial(harness):
    await harness.start(REMINDER_HOURS="0.0005")
    order, working, _ = await in_progress(harness, save_card=True)
    offer = await finish(harness, order, working)
    await click(harness, OTHER, INVOICE, offer, contains="Заказ не найден")
    assert len(harness.mcp.writes) == 1
    after = marker(harness)
    call = await invoice(harness, order, offer)
    reminder = await harness.tg.wait_message(CLIENT, contains="Ссылка на оплату ещё действует", after=after)
    assert call.result["url"] in reminder["text"]
    await harness.tg.wait_message(MASTER, contains="Клиент ещё не оплатил", after=after)
    assert len(harness.mcp.writes) == 2
