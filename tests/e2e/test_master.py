import pytest

from .flows import DRAFT, click, diagnose, draft, new_order, say, settle
from .support import MASTER, OTHER

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("audio", [False, True], ids=["text", "voice"])
async def test_master_edits_and_approves_estimate(bot, audio):
    order = await new_order(bot)
    payment, _ = await diagnose(bot, order)
    _, ready, receipt = await settle(bot, payment)
    assert "Компьютерная диагностика" in receipt["text"]
    estimate = await draft(bot, ready, audio=audio)
    assert "Итого 1 600 ₽" in estimate["text"]
    assert len(bot.llm.audio.entries) == int(audio)
    await click(bot, MASTER, "Изменить", estimate, contains="Введите код и количество")
    denied = await say(bot, MASTER, "OIL_CHANGE 2\nFILTER_OIL 1", contains="Недопустимое количество")
    assert "Подтвердить" not in [button["text"] for button in bot.tg.buttons(denied)]
    edited = await say(bot, MASTER, "OIL_CHANGE 1\nFILTER_OIL 1", button="Подтвердить")
    assert "Итого 2 320 ₽" in edited["text"]
    await click(bot, MASTER, "Подтвердить", edited, contains="Смета подтверждена")
    assert [call.name for call in bot.mcp.writes] == ["create_payment"]


@pytest.mark.parametrize("failure", ["unknown_code", "garbage", "unavailable", "unmatched"])
async def test_unusable_estimate_can_be_corrected(bot, failure):
    order = await new_order(bot)
    payment, _ = await diagnose(bot, order)
    _, ready, _ = await settle(bot, payment)
    await click(bot, MASTER, DRAFT, ready, contains="Пришлите список работ")
    text = "неизвестная работа"
    if failure == "unknown_code":
        bot.llm.estimate(text, ("NONEXISTENT", 1, text))
    elif failure == "garbage":
        bot.llm.expect("{garbage")
    elif failure == "unavailable":
        bot.llm.expect(503, times=2)
    else:
        bot.llm.estimate(text, unmatched=[text])
    if failure == "unmatched":
        response = await say(bot, MASTER, text, contains="Уточните позиции", button="Изменить")
        assert text in response["text"]
        assert "Подтвердить" not in [button["text"] for button in bot.tg.buttons(response)]
    else:
        await say(bot, MASTER, text, contains="Не удалось разобрать запись")
    await click(bot, MASTER, "Подготовить смету", ready, contains="Пришлите список работ")
    bot.llm.estimate("замена масла", ("OIL_CHANGE", 1, "замена масла"))
    corrected = await say(bot, MASTER, "замена масла", button="Подтвердить")
    assert "1 600 ₽" in corrected["text"]
    assert len(bot.mcp.writes) == 1


async def test_non_master_cannot_create_order(bot):
    await say(bot, OTHER, "/new", contains="Команда доступна мастеру")
    assert not bot.mcp.writes
