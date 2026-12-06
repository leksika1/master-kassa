import re

from .flows import click, finish, in_progress, invoice, marker, say, settle
from .openai_server import tool_results, tool_turn
from .support import CLIENT, OWNER


async def paid_order(bot):
    order, working, diagnostics = await in_progress(bot, save_card=True, two_lines=True)
    offer = await finish(bot, order, working)
    call = await invoice(bot, order, offer, amount="2320.00")
    paid, _, _ = await settle(bot, call, purpose="ремонт")
    return order, paid, diagnostics.result["id"]


def script_investigation(bot, *, indexes=(), prelude=(), warranty_category="labor", redo=False):
    bot.llm.expect(tool_turn(("get_order", {}), ("get_warranty", {}), *prelude))

    def relevant_payment(body):
        return next(payment["payment_ref"] for payment in tool_results(body)[0]["payments"]
                    if payment["purpose"] == "final")

    def inspect(body):
        ref = {"payment_ref": relevant_payment(body)}
        return tool_turn(*[(name, ref) for name in ("get_payment", "get_refunds_list", "get_receipts")])

    def proposal(body):
        return {
            "decision": "redo_without_refund" if redo else ("refund_partial" if indexes else "refund_full"),
            "payment_ref": None if redo else relevant_payment(body),
            "line_indexes": list(indexes), "warranty_category": warranty_category,
            "owner_text": "Проверены состав платежа и гарантия.",
            "client_text": "Приглашаем на повторный осмотр." if redo else "Возвращаем за выбранные работы.",
        }

    bot.llm.expect(inspect)
    bot.llm.expect(proposal)


async def submit_claim(
    bot, *, complaint="После замены масла появилась течь.", indexes=(), prelude=(), rendered=None,
    warranty_category="labor",
):
    script_investigation(bot, indexes=indexes, prelude=prelude, warranty_category=warranty_category)
    after = marker(bot)
    await say(bot, CLIENT, f"/claim {complaint}", contains="передана на рассмотрение")
    card = await bot.tg.wait_message(OWNER, contains=rendered or f"Обращение: {complaint}", after=after)
    assert "Клиент: Клиент" in card["text"].splitlines()
    return card


def payment_reference(card):
    return int(re.search(r"Платёж №(\d+) · итоговый ремонт · (?:оплачен|создан) \d{4}-\d{2}-\d{2}", card["text"])[1])


def refund_label(bot, card):
    labels = [item["text"] for item in bot.tg.buttons(card) if item["text"].startswith("Возврат по №")]
    assert len(labels) == 1 and f"№{payment_reference(card)}" in labels[0]
    return labels[0]


async def select_lines(bot, card, *, remove=None):
    editor = await click(bot, OWNER, "Изменить", card, contains="Выберите позиции для возврата")
    if remove is not None:
        label = next(row["text"] for row in bot.tg.buttons(editor) if row["text"].startswith(f"✓ {remove}."))
        editor = await click(bot, OWNER, label, editor, contains="Выберите позиции для возврата")
    after = marker(bot)
    await bot.tg.press(OWNER, "Сохранить выбор", message=editor)
    return await bot.tg.wait_message(OWNER, contains="Состав возврата изменён владельцем", after=after)
