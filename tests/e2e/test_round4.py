import re

import pytest

from .claim_flow import paid_order, refund_label, script_investigation, submit_claim
from .flows import CARD, DRAFT, INVOICE, begin, check_receipt, click, diagnose, draft, in_progress, invoice
from .flows import marker, new_order, say, settle
from .support import CLIENT, MASTER, OTHER, OWNER
from .test_extra_work import propose

pytestmark = pytest.mark.e2e


async def test_completed_extra_can_be_reoffered_after_refusal(bot):
    order, working, _ = await in_progress(bot, save_card=True, limit="1 000 ₽")
    after = await propose(bot, working, covered=True)
    ready = await bot.tg.wait_message(MASTER, button="Допработы выполнены", after=after)
    limit = bot.tg.history[CLIENT, order.welcome["message_id"]]
    await click(bot, CLIENT, "Спрашивать каждый раз", limit, contains="согласуем отдельно")
    after = marker(bot)
    await click(bot, MASTER, "Допработы выполнены", ready, contains="Запросили согласие")
    first = await bot.tg.wait_message(CLIENT, contains="720 ₽", button="Отказаться", after=after)
    await click(bot, CLIENT, "Отказаться", first, contains="Отказ сохранён")
    retry = await bot.tg.wait_message(MASTER, button="Запросить оплату снова", after=after)
    assert len(bot.mcp.writes) == 1
    after = marker(bot)
    await click(bot, MASTER, "Запросить оплату снова", retry, contains="Запрос отправлен")
    fresh = await bot.tg.wait_message(CLIENT, contains="720 ₽", button="Согласен", after=after)
    await click(bot, CLIENT, "Согласен", first, contains="уже обработан")
    assert len(bot.mcp.writes) == 1
    await click(bot, CLIENT, "Согласен", fresh, contains="Согласие сохранено")
    extra = await bot.mcp.wait_call("create_payment", after=1, where=lambda args: args["amount"]["value"] == "720.00")
    check_receipt(extra, "720.00")
    assert "payment_method_id" not in extra.arguments
    await bot.tg.wait_message(CLIENT, contains=extra.result["confirmation_url"], after=after)
    await settle(bot, extra, purpose="допработы")
    await click(bot, CLIENT, "Согласен", fresh, contains="уже обработан")

    after = marker(bot)
    await click(bot, MASTER, "Работы готовы", working, contains="Работы завершены")
    offer = await bot.tg.wait_message(CLIENT, button=CARD, after=after)
    assert "К оплате за основной ремонт — 1 600 ₽" in offer["text"]
    assert "диагностика — 1 800 ₽" in offer["text"] and "допработы — 720 ₽" in offer["text"]
    main = await invoice(bot, order, offer)
    _, paid, _ = await settle(bot, main, purpose="ремонт")
    await click(bot, MASTER, "Закрыть заказ", paid, contains="Заказ закрыт")
    assert [call.name for call in bot.mcp.writes] == ["create_payment", "create_payment", "create_invoice"]


async def test_canceled_refund_requires_fresh_owner_approval(bot):
    _, payment, _ = await paid_order(bot)
    card = await submit_claim(bot)
    bot.mcp.state.cancel_next.add("create_refund")
    old_label = refund_label(bot, card)
    after = marker(bot)
    await click(bot, OWNER, old_label, card, contains="Решение принято")
    canceled = await bot.mcp.wait_call("create_refund")
    assert canceled.result["status"] == "canceled"
    await bot.tg.wait_message(CLIENT, contains="Возврат 2 320 ₽ отменён", after=after)
    fresh = await bot.tg.wait_message(OWNER, contains="ЮKassa отменила возврат", button="Изменить", after=after)
    await click(bot, OWNER, old_label, card, contains="Откройте свежую карточку")
    assert len([call for call in bot.mcp.writes if call.name == "create_refund"]) == 1
    await click(bot, OWNER, refund_label(bot, fresh), fresh, contains="Решение принято")
    await bot.tg.wait_message(CLIENT, contains="Возврат 2 320 ₽ выполнен", after=after)
    await click(bot, OWNER, refund_label(bot, fresh), fresh, contains="Решение принято")
    refunds = [call for call in bot.mcp.writes if call.name == "create_refund"]
    assert len(refunds) == 2 and all(call.arguments["payment_id"] == payment for call in refunds)


async def test_qr_recovers_existing_checkout_for_diagnostics_and_repair(bot):
    order = await new_order(bot)
    start = re.search(r"\?start=([\w-]+)", order.qr["caption"])[1]
    diagnostics, live = await diagnose(bot, order)
    mark = len(bot.tg.calls.entries)
    bot.tg.fail_once("editMessageText", 400, where=lambda data: data["message_id"] == live["message_id"],
                     description="Bad Request: message is not modified")
    bot.tg.text(CLIENT, f"/start {start}")
    repeated = await bot.tg.calls.wait(lambda call: call.method == "editMessageText", after=mark)
    assert repeated.status == 400  # Telegram reports that the same card is unchanged.
    assert repeated.data["message_id"] == live["message_id"]
    assert any(item.get("url") == diagnostics.result["confirmation_url"] for item in bot.tg.buttons(live))
    refreshed = await click(bot, CLIENT, "3 000 ₽", live, button="✓ 3 000 ₽")
    assert refreshed["message_id"] == live["message_id"]
    assert len(bot.mcp.writes) == 1
    _, ready, _ = await settle(bot, diagnostics, save_card=True)
    working = await begin(bot, await draft(bot, ready))
    after = marker(bot)
    await click(bot, MASTER, "Работы готовы", working, contains="Работы завершены")
    await bot.tg.wait_message(CLIENT, button=INVOICE, after=after)
    offer = await say(bot, CLIENT, f"/start {start}", button=INVOICE, contains="основной ремонт")
    assert len(bot.mcp.writes) == 1
    bill = await invoice(bot, order, offer)
    await say(bot, CLIENT, f"/start {start}", contains=bill.result["url"])
    orders = await say(bot, MASTER, "/orders", button=f"№{order.number} · работы завершены")
    master_card = await click(bot, MASTER, f"№{order.number} · работы завершены", orders,
                              contains="Клиенту доступна ссылка")
    assert f"?start={start}" in master_card["text"]
    assert bill.result["url"] not in master_card["text"]
    assert len(bot.mcp.writes) == 2
    await settle(bot, bill, purpose="ремонт")


async def test_standalone_text_checks_intent_before_filing_claim(bot):
    order, _, _ = await paid_order(bot)
    paid = await bot.tg.wait_message(MASTER, button="Закрыть заказ")
    await click(bot, MASTER, "Закрыть заказ", paid, contains="Заказ закрыт")
    after = marker(bot)
    prompts = len(bot.llm.prompts.entries)
    answer = await say(bot, CLIENT, "Спасибо!", contains="/claim")
    assert "передана на рассмотрение" not in answer["text"]
    assert not any("Претензия №" in row.get("text", "") for row in bot.tg.messages.entries[after:])
    assert len(bot.llm.prompts.entries) == prompts

    _, working, _ = await in_progress(bot, save_card=True)
    after = await propose(bot, working)
    await bot.tg.wait_message(CLIENT, button="Согласен", after=after)
    prompts = len(bot.llm.prompts.entries)
    await say(bot, CLIENT, "Да, согласен", contains="актуальную смету")
    assert len(bot.llm.prompts.entries) == prompts
    assert not any("Претензия №" in row.get("text", "") for row in bot.tg.messages.entries[after:])
    script_investigation(bot)
    await say(bot, CLIENT, f"После ремонта по заказу №{order.number} снова стучит",
              contains="передана на рассмотрение")
    await bot.tg.wait_message(OWNER, contains="снова стучит", after=after)


async def test_manual_estimate_is_available_on_first_parse_failure(bot):
    order = await new_order(bot)
    payment, _ = await diagnose(bot, order)
    _, ready, _ = await settle(bot, payment)
    await click(bot, MASTER, DRAFT, ready, contains="Пришлите список работ", button="Ввести вручную")
    bot.llm.expect("{garbage")
    error = await say(bot, MASTER, "антифриз", contains="Не удалось разобрать запись", button="Ввести вручную")
    await click(bot, MASTER, "Ввести вручную", error, contains="Введите код и количество")
    estimate = await say(bot, MASTER, "LABOR_HOUR 1", button="Подтвердить")
    await click(bot, MASTER, "Подтвердить", estimate, contains="Смета подтверждена")


@pytest.mark.parametrize("outcome", ["succeeded", "canceled"])
async def test_diagnostics_payment_is_visible_before_receipt_finishes(bot, outcome):
    order = await new_order(bot)
    checkout, _ = await diagnose(bot, order)
    after = marker(bot)
    payment_id = bot.mcp.pay(checkout.result["id"])
    receipt = next(row for row in bot.mcp.state.receipts.values() if row["payment_id"] == payment_id)
    receipt["status"] = "pending"
    await bot.tg.wait_message(CLIENT, contains="Диагностика оплачена ✓", after=after)
    paid = await bot.tg.wait_message(MASTER, contains="Чек регистрируется", button=DRAFT, after=after)
    assert "1 800 ₽" in paid["text"]
    await click(bot, MASTER, DRAFT, paid, contains="Пришлите список работ")
    receipt["status"] = outcome
    expected = "Чек зарегистрирован" if outcome == "succeeded" else "ошибка"
    await bot.tg.wait_message(CLIENT, contains=expected, after=after)
    assert len(bot.mcp.writes) == 1


@pytest.mark.parametrize("owner_is_master", [False, True])
async def test_help_shows_commands_for_all_roles_and_bound_clients(harness, owner_is_master):
    await harness.start(OWNER_TG_IDS=f"{OWNER},{MASTER}" if owner_is_master else str(OWNER))
    await new_order(harness)
    owner_actions = ("/owner", "/unpaid", "/digest", "вопрос")
    for command in ("/start", "/help"):
        for actor, expected in (
            (OTHER, ("QR",)),
            (CLIENT, ("/claim",)),
            (OWNER, owner_actions),
            (MASTER, ("/new", "/orders", "/extra") + (owner_actions if owner_is_master else ())),
        ):
            help_message = await say(harness, actor, command, contains=expected[0])
            assert all(part.lower() in help_message["text"].lower() for part in expected)
    owner = await say(harness, OWNER, "/owner", contains="Активных заказов")
    assert all(part in owner["text"] for part in ("/unpaid", "/digest", "вопрос"))


async def test_redo_notifies_master_and_client_can_request_time(bot):
    order, _, _ = await paid_order(bot)
    script_investigation(bot, redo=True)
    after = marker(bot)
    await say(bot, CLIENT, "/claim После ремонта снова стучит", contains="передана на рассмотрение")
    card = await bot.tg.wait_message(OWNER, button="Подтвердить", after=after)
    await click(bot, OWNER, "Подтвердить", card, contains="Решение принято")
    client = await bot.tg.wait_message(CLIENT, button="Запросить время", after=after)
    assert "Согласовали бесплатную переделку" in client["text"]
    task = await bot.tg.wait_message(MASTER, contains="повторный осмотр", after=after)
    assert f"Заказ №{order.number}" in task["text"]
    after = marker(bot)
    await click(bot, CLIENT, "Запросить время", client, contains="Мастер получил запрос")
    request = await bot.tg.wait_message(MASTER, contains="Клиент просит согласовать время", after=after)
    await click(bot, CLIENT, "Запросить время", client, contains="Мастер получил запрос")
    await click(bot, MASTER, "Предложить время", request, contains="Напишите, когда")
    await say(bot, MASTER, "Завтра в 15:30", contains="Предложение отправлено")
    visit = await bot.tg.wait_message(CLIENT, contains="Завтра в 15:30", after=after)
    assert "повторного осмотра" in visit["text"]
    assert [call.name for call in bot.mcp.writes] == ["create_payment", "create_invoice"]


@pytest.mark.parametrize("invalid", ["expired", "paid"])
async def test_invoice_only_statuses_do_not_settle_direct_payment(bot, invalid):
    order = await new_order(bot)
    checkout, link = await diagnose(bot, order)
    after = marker(bot)
    if invalid == "expired":
        bot.mcp.cancel(checkout.result["id"])
        retry = await bot.tg.wait_message(CLIENT, button="Новая ссылка", after=after)
        await click(bot, CLIENT, "Новая ссылка", retry, button="Оплатить диагностику — 1 800 ₽")
        replacement = bot.mcp.writes[-1]
        assert replacement.result["id"] != checkout.result["id"]
        checkout, link = replacement, retry
        after = marker(bot)
    payment_id = checkout.result["id"]
    mark = len(bot.mcp.calls.entries)
    bot.mcp.pages["get_payment"] = {**bot.mcp.state.payments[payment_id], "status": invalid}
    observation = await bot.mcp.wait_call("get_payment", after=mark, where=lambda args: args["id"] == payment_id)
    if invalid == "paid":
        await bot.mcp.wait_call("get_payment", after=bot.mcp.calls.entries.index(observation, mark) + 1,
                                where=lambda args: args["id"] == payment_id)
        assert not any(call.name == "get_receipts" for call in bot.mcp.calls.entries[mark:])
    if invalid == "expired":
        await click(bot, CLIENT, "Новая ссылка", link, contains="уже есть оплата")
    orders = await say(bot, MASTER, "/orders", contains="Выберите заказ")
    assert any(row["text"] == f"№{order.number} · принят" for row in bot.tg.buttons(orders))
    assert not any("отменена" in row.get("text", "") for row in bot.tg.messages.entries[after:])
    del bot.mcp.pages["get_payment"]
    await settle(bot, checkout)
    assert len(bot.mcp.writes) == (2 if invalid == "expired" else 1)


@pytest.mark.parametrize("kind", ["payment", "refund"])
async def test_filtered_receipt_checks_shape_and_follows_cursor(bot, kind):
    if kind == "refund":
        await paid_order(bot)
        card = await submit_claim(bot)
    else:
        order = await new_order(bot)
        checkout, _ = await diagnose(bot, order)
    document = "round4-fiscal"
    key = f"{kind}_id"

    def pages(args):
        identifier = args[key]
        valid = next(row for row in bot.mcp.state.receipts.values() if row.get(key) == identifier)
        if "cursor" in args:
            return {"items": [{field: value for field, value in valid.items() if field != key}
                              | {"fiscal_document_number": document}]}
        return {"items": [
            {"type": kind, key: identifier, "status": "succeeded", "fiscal_document_number": "incomplete"},
            {**valid, key: "different-id", "fiscal_document_number": "wrong-receipt"},
        ], "next_cursor": "2"}

    after = marker(bot)
    bot.mcp.pages["get_receipts"] = pages
    if kind == "refund":
        await click(bot, OWNER, refund_label(bot, card), card, contains="Решение принято")
    else:
        bot.mcp.pay(checkout.result["id"])
    await bot.mcp.wait_call("get_receipts", where=lambda args: "cursor" in args and key in args)
    await bot.tg.wait_message(CLIENT, contains=f"Фискальный документ №{document}", after=after)
    assert not any(re.search("incomplete|wrong-receipt", row.get("text", ""))
                   for row in bot.tg.messages.entries[after:])
