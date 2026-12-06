import re
from dataclasses import dataclass
from decimal import Decimal

from .support import CLIENT, MASTER

JOIN = "Согласен получать ссылки на оплату"
DRAFT = "Подготовить смету"
EXTRA = "Предложить допработы"
INVOICE = "Получить счёт"
CARD = "Подтвердить списание"


@dataclass
class Order:
    number: int
    client: int
    qr: dict
    welcome: dict


def marker(bot):
    return len(bot.tg.messages.entries)


async def say(bot, actor, text, *, contains="", button=None, reply_to=None):
    after = marker(bot)
    bot.tg.text(actor, text, reply_to=reply_to)
    return await bot.tg.wait_message(actor, contains=contains, button=button, after=after)


async def click(bot, actor, label, message, *, contains="", button=None):
    after = marker(bot)
    await bot.tg.press(actor, label, message=message)
    return await bot.tg.wait_message(actor, contains=contains, button=button, after=after)


async def new_order(bot, *, client=CLIENT, email="customer-e2e@example.invalid", asset="Kia Rio"):
    await say(bot, MASTER, "/new", contains="Как зовут клиента")
    await say(bot, MASTER, "Клиент", contains="email для чека")
    await say(bot, MASTER, email, contains="Укажите автомобиль")
    qr = await say(bot, MASTER, asset, contains="Передайте клиенту QR")
    number, token = re.search(r"Заказ №(\d+).*?\?start=([\w-]+)", qr["caption"], re.S).groups()
    assert qr["photo"]
    welcome = await say(bot, client, f"/start {token}", button=JOIN)
    assert "1 800 ₽" in welcome["text"]
    return Order(int(number), client, qr, welcome)


def check_receipt(call, amount, *, email=None):
    assert call.result is not None
    args = call.arguments
    assert args["amount"] == {"value": amount, "currency": "RUB"}
    receipt = args["receipt"]
    assert sum(Decimal(row["amount"]["value"]) * row["quantity"] for row in receipt["items"]) == Decimal(amount)
    assert all(row["payment_mode"] == "full_payment" and row["measure"] == "piece" for row in receipt["items"])
    if email is not None:
        assert receipt["customer"] == {"email": email}


async def diagnose(bot, order):
    after = marker(bot)
    calls = len(bot.mcp.calls.entries)
    await click(bot, order.client, JOIN, order.welcome, button="3 000 ₽")
    await click(bot, MASTER, "Диагностика готова", order.qr, contains="Оплата диагностики запрошена")
    call = await bot.mcp.wait_call("create_payment", after=calls)
    check_receipt(call, "1800.00")
    assert call.arguments["save_payment_method"] == "optional"
    message = await bot.tg.wait_message(order.client, button="Оплатить диагностику — 1 800 ₽", after=after)
    assert any(button.get("url") == call.result["confirmation_url"] for button in bot.tg.buttons(message))
    assert message["message_id"] == order.welcome["message_id"]
    return call, message


async def settle(bot, call, *, client=CLIENT, save_card=False, purpose="диагностика"):
    after = marker(bot)
    payment_id = bot.mcp.pay(call.result["id"], save_card=save_card)
    receipt = await bot.tg.wait_message(client, contains="Фискальный документ №", after=after)
    assert purpose in receipt["text"]
    master = await bot.tg.wait_message(MASTER, contains=f"({purpose}). Чек зарегистрирован", after=after)
    return payment_id, master, receipt


async def draft(bot, master_message, *, audio=False, two_lines=False):
    await click(bot, MASTER, DRAFT, master_message, contains="Пришлите список работ")
    transcript = "замена масла и масляный фильтр" if two_lines else "замена масла"
    items = [("OIL_CHANGE", 1, "замена масла")]
    if two_lines:
        items.append(("FILTER_OIL", 1, "масляный фильтр"))
    bot.llm.estimate(transcript, *items)
    after = marker(bot)
    if audio:
        bot.llm.transcripts.append(transcript)
        bot.tg.voice(MASTER)
    else:
        bot.tg.text(MASTER, transcript)
    return await bot.tg.wait_message(MASTER, button="Подтвердить", after=after)


async def begin(bot, estimate):
    confirmed = await click(bot, MASTER, "Подтвердить", estimate, button="Начать работы")
    return await click(bot, MASTER, "Начать работы", confirmed, contains="Работы начаты")


async def in_progress(bot, *, save_card=False, two_lines=False, limit=None):
    order = await new_order(bot)
    diagnostics, link = await diagnose(bot, order)
    if limit:
        await click(bot, order.client, limit, link, contains=f"Лимит допработ: {limit}")
    _, ready, _ = await settle(bot, diagnostics, client=order.client, save_card=save_card)
    working = await begin(bot, await draft(bot, ready, two_lines=two_lines))
    return order, working, diagnostics


async def finish(bot, order, working):
    after = marker(bot)
    await click(bot, MASTER, "Работы готовы", working, contains="Работы завершены")
    return await bot.tg.wait_message(order.client, contains="К оплате за основной ремонт", button=INVOICE, after=after)


async def invoice(bot, order, offer, *, amount="1600.00"):
    after = marker(bot)
    mark = len(bot.mcp.calls.entries)
    await click(bot, order.client, INVOICE, offer, contains="Запрос принят")
    call = await bot.mcp.wait_call("create_invoice", after=mark)
    check_receipt(call, amount)
    assert call.arguments["cart"][0]["description"] == call.arguments["receipt"]["items"][0]["description"]
    await bot.tg.wait_message(order.client, contains=call.result["url"], after=after)
    return call
