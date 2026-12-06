import asyncio
import os
import re

import pytest

from .flows import CARD, INVOICE, click, diagnose, finish, in_progress, invoice, marker, new_order, say, settle
from .postgres import connect
from .support import CLIENT, MASTER, OTHER, OWNER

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
    def has_diagnostics_link(data):
        return any(button.get("url") for row in data.get("reply_markup", {}).get("inline_keyboard", [])
                   for button in row)

    harness.tg.fail_once("editMessageText", 429, retry_after=1, where=has_diagnostics_link)
    await harness.start()
    order = await new_order(harness)
    await diagnose(harness, order)
    attempts = [row for row in harness.tg.calls.entries
                if row.method == "editMessageText" and has_diagnostics_link(row.data)]
    assert [row.status for row in attempts] == [429, 200]
    assert attempts[1].at - attempts[0].at >= 1
    assert len(harness.mcp.writes) == 1


async def test_telegram_polling_recovers_after_server_error(bot):
    mark = len(bot.tg.calls.entries)
    bot.tg.fail_once("getUpdates", 502)
    await bot.tg.calls.wait(lambda call: call.method == "getUpdates" and call.status == 502, after=mark)
    await say(bot, MASTER, "/new", contains="Как зовут клиента")
    assert not bot.mcp.writes


@pytest.mark.parametrize("later_chat", [False, True], ids=["claim-recovery", "concurrent-chat"])
async def test_interrupted_claim_and_completed_later_update_survive_restart(bot, database_url, later_chat):
    await new_order(bot)
    release = asyncio.Event()

    async def blocked_investigation(body):
        await release.wait()
        return {}

    mark = len(bot.llm.prompts.entries)
    bot.llm.expect(blocked_investigation)
    after = marker(bot)
    complaint = "После ремонта снова стучит"
    bot.tg.text(CLIENT, complaint)
    claim_update_id = bot.tg.update_id
    await bot.llm.prompts.wait(lambda _: True, after=mark)

    connection = await connect(database_url)
    try:
        claims = await connection.fetch("SELECT id FROM approvals WHERE type = 'client_claim'")
        assert len(claims) == 1
        claim_id = claims[0]["id"]
        assert await connection.fetchval("SELECT count(*) FROM notifications WHERE kind = 'claim_proposal'") == 0

        if later_chat:
            bot.tg.text(OTHER, "/start")
            await bot.tg.wait_message(OTHER, contains="Откройте ссылку", after=after, timeout=3)
        later_update_id = bot.tg.update_id
        if later_chat:
            # Another poll round lets the fast handler finish without acknowledging past the gap.
            poll_mark = len(bot.tg.calls.entries)
            await bot.tg.calls.wait(lambda call: call.method == "getUpdates", after=poll_mark)
        assert bot.tg.acknowledged < claim_update_id
        await bot.stop(crash=True)
        await connection.execute("UPDATE approvals SET created_at = now() - interval '2 minutes' WHERE id = $1",
                                 claim_id)
        release.set()
        await bot.start()
        await bot.tg.wait_message(CLIENT, contains=f"Претензия №{claim_id}", after=after)
        await bot.tg.wait_message(OWNER, contains="Нужна ручная проверка", after=after, timeout=4)
        await bot.tg.calls.wait(lambda call: call.method == "getUpdates"
                                and call.data.get("offset", 0) > later_update_id)
        assert await connection.fetchval("SELECT count(*) FROM approvals WHERE type = 'client_claim'") == 1
        assert await connection.fetchval("SELECT count(*) FROM notifications WHERE kind = 'claim_proposal'") == 1
        assert sum(message["chat"]["id"] == OTHER for message in bot.tg.messages.entries[after:]) == int(later_chat)
    finally:
        release.set()
        await connection.close()


@pytest.mark.skipif(os.getenv("E2E_BOT_CMD"), reason="injects a Whisper stub into the bundled Python bot")
async def test_shutdown_with_blocked_whisper_loader(harness):
    (harness.folder / "faster_whisper.py").write_text(
        "from pathlib import Path\n"
        "from threading import Event\n"
        "def WhisperModel(*args, **kwargs):\n"
        "    Path('whisper-loading').touch()\n"
        "    Event().wait()\n",
        encoding="utf-8",
    )
    await harness.start(STT_MODE="local")
    async with asyncio.timeout(5):
        while not (harness.folder / "whisper-loading").exists():
            await asyncio.sleep(0.05)
    process = harness.process
    await harness.stop()
    assert process.returncode == 0
