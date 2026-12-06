import re

import pytest

from .flows import CARD, INVOICE, click, diagnose, finish, in_progress, invoice, marker, new_order, say, settle
from .support import CLIENT, MASTER, OWNER

pytestmark = pytest.mark.e2e


async def test_lost_money_response_is_reconciled_without_reissuing(bot):
    order, working, _ = await in_progress(bot, save_card=True)
    offer = await finish(bot, order, working)
    bot.mcp.drop_next.add("create_invoice")
    after = marker(bot)
    await click(bot, CLIENT, INVOICE, offer, contains="не подтвердила результат")
    assert "response_lost:create_invoice" in bot.mcp.protocol.entries
    issued = bot.mcp.writes[-1]
    assert issued.name == "create_invoice" and issued.result
    notice = await bot.tg.wait_message(OWNER, contains="/reconcile", after=after)
    operation = re.search(r"/reconcile (\d+) ID", notice["text"])[1]
    await click(bot, CLIENT, INVOICE, offer, contains="уже есть оплата")
    bot.mcp.pay(issued.result["id"])
    await say(bot, OWNER, f"/reconcile {operation} {issued.result['id']}", contains="Оплата подтверждена")
    await bot.tg.wait_message(CLIENT, contains="(ремонт). Чек зарегистрирован", after=after)
    assert [row.name for row in bot.mcp.writes].count("create_invoice") == 1


async def test_initialization_failure_leaves_money_call_safe_to_retry(bot):
    order, working, _ = await in_progress(bot, save_card=True)
    offer = await finish(bot, order, working)
    bot.mcp.before_execution = 1
    await click(bot, CLIENT, INVOICE, offer, contains="Запрос не был отправлен")
    assert "initialize_rejected" in bot.mcp.protocol.entries
    assert len(bot.mcp.writes) == 1
    call = await invoice(bot, order, offer)
    await settle(bot, call, purpose="ремонт")
    assert [row.name for row in bot.mcp.writes].count("create_invoice") == 1


async def test_lost_saved_card_response_reconciles_after_malformed_payment_page(bot):
    order, working, _ = await in_progress(bot, save_card=True)
    offer = await finish(bot, order, working)
    bot.mcp.drop_next.add("create_payment")
    bot.mcp.pages["get_payments_list"] = {"items": [], "next_cursor": 42}
    after = marker(bot)
    await click(bot, CLIENT, CARD, offer, contains="Нужна сверка")
    page = await bot.mcp.wait_call("get_payments_list")
    assert page.result["next_cursor"] == 42
    await bot.tg.wait_message(OWNER, contains="/reconcile", after=after)
    del bot.mcp.pages["get_payments_list"]
    await bot.tg.wait_message(CLIENT, contains="(ремонт). Чек зарегистрирован", after=after)
    assert [call.name for call in bot.mcp.writes] == ["create_payment", "create_payment"]


async def test_malformed_receipt_page_is_retried_without_false_success(bot):
    order = await new_order(bot)
    checkout, _ = await diagnose(bot, order)
    mark = len(bot.mcp.calls.entries)
    after = marker(bot)
    bot.mcp.pages["get_receipts"] = {"items": "malformed"}
    payment_id = bot.mcp.pay(checkout.result["id"])
    page = await bot.mcp.wait_call("get_receipts", after=mark,
                                   where=lambda arguments: arguments.get("payment_id") == payment_id)
    assert page.result == {"items": "malformed"}
    assert not any("Чек зарегистрирован" in message.get("text", "") for message in bot.tg.messages.entries[after:])
    del bot.mcp.pages["get_receipts"]
    await bot.tg.wait_message(CLIENT, contains="Фискальный документ", after=after)
    assert len(bot.mcp.writes) == 1


async def test_bot_restart_preserves_pending_checkout_without_duplicate_delivery(bot):
    order, working, _ = await in_progress(bot, save_card=True)
    offer = await finish(bot, order, working)
    call = await invoice(bot, order, offer)
    # /orders observes persisted order state while the external payment remains pending.
    await say(bot, MASTER, "/orders", button=f"№{order.number} · работы завершены")
    await bot.tg.calls.wait(lambda call: call.method == "getUpdates" and call.data.get("offset", 0) > bot.tg.update_id)
    await bot.restart(crash=True)
    await say(bot, MASTER, "/orders", button=f"№{order.number} · работы завершены")
    _, paid, _ = await settle(bot, call, purpose="ремонт")
    await click(bot, MASTER, "Закрыть заказ", paid, contains="Заказ закрыт")
    assert len(bot.mcp.writes) == 2
    assert sum(call.result["url"] in message.get("text", "") for message in bot.tg.messages.entries) == 1
    assert sum(message["chat"]["id"] == CLIENT and "(ремонт). Чек зарегистрирован" in message.get("text", "")
               for message in bot.tg.messages.entries) == 1


async def test_telegram_rate_limit_retries_checkout_delivery(harness):
    harness.tg.fail_once("sendMessage", 429, retry_after=1,
                         where=lambda data: "К оплате за диагностика" in data["text"])
    await harness.start()
    order = await new_order(harness)
    call, _ = await diagnose(harness, order)
    attempts = [row for row in harness.tg.calls.entries
                if row.method == "sendMessage" and call.result["id"] in row.data["text"]]
    assert [row.status for row in attempts] == [429, 200]
    assert attempts[1].at - attempts[0].at >= 1
    assert len(harness.mcp.writes) == 1


async def test_telegram_polling_recovers_after_server_error(bot):
    mark = len(bot.tg.calls.entries)
    bot.tg.fail_once("getUpdates", 502)
    await bot.tg.calls.wait(lambda call: call.method == "getUpdates" and call.status == 502, after=mark)
    await say(bot, MASTER, "/new", contains="Как зовут клиента")
    assert not bot.mcp.writes
