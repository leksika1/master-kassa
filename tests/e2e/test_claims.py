import pytest

from .claim_flow import paid_order, payment_reference, refund_label, select_lines, submit_claim
from .flows import check_receipt, click, marker, say
from .support import CLIENT, OWNER

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("partial", [False, True], ids=["full", "owner-selects-lines"])
async def test_claim_investigation_and_owner_refund(bot, partial):
    _, payment_id, _ = await paid_order(bot)
    card = await submit_claim(bot)
    assert "Сумма возврата: 2 320 ₽" in card["text"]
    assert any(call.name == "get_refunds_list" and call.arguments["payment_id"] == payment_id
               for call in bot.mcp.calls.entries)
    assert len(bot.mcp.writes) == 2
    if partial:
        card = await select_lines(bot, card, remove=1)
        assert "Сумма возврата: 720 ₽" in card["text"]
    label = refund_label(bot, card)
    after = marker(bot)
    await click(bot, OWNER, label, card, contains="Решение принято")
    call = await bot.mcp.wait_call("create_refund")
    check_receipt(call, "720.00" if partial else "2320.00")
    assert call.arguments["payment_id"] == payment_id
    assert len(call.arguments["receipt"]["items"]) == (1 if partial else 2)
    receipt = await bot.tg.wait_message(CLIENT, contains="Возврат", after=after)
    if "Фискальный документ" not in receipt["text"]:
        await bot.tg.wait_message(CLIENT, contains="Чек возврата зарегистрирован", after=after)
    await bot.mcp.wait_call("get_receipts", where=lambda args: args.get("refund_id") == call.result["id"])
    await click(bot, OWNER, label, card, contains="Решение принято")
    assert [row.name for row in bot.mcp.writes].count("create_refund") == 1
    if partial:
        duplicate = await submit_claim(
            bot, complaint="Снова прошу вернуть за фильтр.", indexes=[1], warranty_category="parts",
        )
        assert "уже проведён или зарезервирован возврат" in duplicate["text"]
        assert not any(row["text"].startswith("Возврат по") for row in bot.tg.buttons(duplicate))


async def test_external_refund_blocks_new_refund_until_owner_reconciles(bot):
    _, payment_id, _ = await paid_order(bot)
    card = await submit_claim(bot, indexes=[0])
    external = bot.mcp.add_external_refund(payment_id, "720.00")
    ref = payment_reference(card)
    after = marker(bot)
    await click(bot, OWNER, refund_label(bot, card), card, contains="должен сверить позиции внешнего возврата")
    notice = await bot.tg.wait_message(OWNER, contains="До сверки новые возвраты заблокированы", after=after)
    assert f"/reconcile_refund {ref} {external}" in notice["text"]
    assert not any(call.name == "create_refund" for call in bot.mcp.writes)
    fresh = await bot.tg.wait_message(OWNER, contains="Владелец должен сверить позиции", button="Изменить", after=after)
    await say(bot, OWNER, f"/reconcile_refund {ref} {external} 2", contains="Позиции внешнего возврата записаны")
    revised = await select_lines(bot, fresh)
    await click(bot, OWNER, refund_label(bot, revised), revised, contains="Решение принято")
    call = await bot.mcp.wait_call("create_refund")
    check_receipt(call, "1600.00")
    assert call.arguments["payment_id"] == payment_id
