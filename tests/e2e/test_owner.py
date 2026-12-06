from datetime import datetime, timedelta, timezone

import pytest

from .claim_flow import paid_order, refund_label, submit_claim
from .flows import click, diagnose, new_order, say, settle
from .openai_server import tool_results, tool_turn, user_text
from .support import OTHER, OWNER

pytestmark = pytest.mark.e2e


def owner_query(bot, name, **arguments):
    bot.llm.expect(tool_turn((name, arguments)))
    bot.llm.expect(lambda body: {"metrics": list(tool_results(body)[-1]["metrics"])[:1]})


def period():
    date = datetime.now(timezone(timedelta(hours=3))).date()
    return {"start": (date - timedelta(days=1)).isoformat(), "end": (date + timedelta(days=2)).isoformat()}


async def test_owner_revenue_and_unpaid_answers_use_code_computed_totals(bot):
    order = await new_order(bot)
    payment, _ = await diagnose(bot, order)
    owner_query(bot, "unpaid", older_than_days=0)
    await say(bot, OWNER, "Какие заказы не оплачены?", contains="1 заказов на 1800,00 ₽")
    await settle(bot, payment)
    owner_query(bot, "revenue", **period())
    await say(bot, OWNER, "Какая выручка сервиса?", contains="1800,00 ₽. Число оплат: 1")
    await say(bot, OWNER, "/unpaid", contains="0,00 ₽")
    await say(bot, OWNER, "/digest", contains="Сводка за")
    assert len(bot.mcp.writes) == 1


@pytest.mark.parametrize(("start", "separator", "end"), [
    ("2026-11-25", " по ", "2026-12-05"),
    ("2026-11-25", " — ", "2026-12-05"),
    ("2026-11-25", "-", "2026-12-05"),
    ("25.11.2026", "–", "05.12.2026"),
])
async def test_owner_revenue_calendar_range_survives_phone_masking(bot, start, separator, end):
    phone = "+7 (999) 123-45-67"
    period_text = start + separator + end

    def revenue(body):
        prompt = user_text(body)
        assert period_text in prompt and phone not in prompt and "[redacted]" in prompt
        return tool_turn(("revenue", {"start": "2026-11-25", "end": "2026-12-06"}))

    bot.llm.expect(revenue)
    bot.llm.expect(lambda body: {"metrics": list(tool_results(body)[-1]["metrics"])[:1]})
    await say(bot, OWNER, f"Выручка {period_text}? Телефон {phone}", contains="Число оплат: 0")


async def test_owner_refund_reason_answer_uses_refund_records(bot):
    _, _, _ = await paid_order(bot)
    reason = "После замены масла появилась течь."
    card = await submit_claim(bot, complaint=reason, indexes=[0])
    await click(bot, OWNER, refund_label(bot, card), card, contains="Решение принято")
    owner_query(bot, "refunds_by_reason", **period())
    response = await say(bot, OWNER, "Какие причины возвратов?", contains="1600,00 ₽")
    assert reason in response["text"]
    assert [row.name for row in bot.mcp.writes].count("create_refund") == 1


async def test_scheduled_digest_is_sent_once_across_restart(harness):
    options = {"OWNER_DIGEST_ENABLED": "true", "OWNER_DIGEST_TIME": "00:00"}
    await harness.start(**options)
    first = await harness.tg.wait_message(OWNER, contains="Сводка за")
    # Waiting for a command after restarting verifies that both polling and the scheduled job have run.
    await harness.restart(**options)
    await say(harness, OWNER, "/owner", contains="Активных заказов")
    await harness.tg.calls.wait(lambda call: call.method == "getUpdates" and call.data.get("offset", 0) > 0)
    day = first["text"].splitlines()[0]
    assert sum(message.get("text", "").startswith(day) for message in harness.tg.messages.entries) == 1


@pytest.mark.parametrize("command", ["/owner", "/unpaid", "/digest", "/reconcile 1 abc", "/reconcile_refund 1 abc 1"])
async def test_owner_commands_reject_other_users(bot, command):
    await say(bot, OTHER, command, contains="доступна владельцу")
    assert not bot.llm.prompts.entries and not bot.mcp.writes
