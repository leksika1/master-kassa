import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message, Update, User
from sqlalchemy import select

from master_kassa.bot.__main__ import Runtime, build_runtime
from master_kassa.bot.client import LimitInput
from master_kassa.bot.keyboards import Action
from master_kassa.bot.notifications import Delivery, render
from master_kassa.config import Settings
from master_kassa.db.models import Approval, Base, now
from master_kassa.db.session import connect
from master_kassa.llm.claim_tools import ClaimTools
from master_kassa.llm.extra_work import EXPLANATION_SCHEMA, REPLY_SCHEMA
from master_kassa.llm.parser import SCHEMA as ESTIMATE_SCHEMA
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.rules.consent import HumanAction
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.claims import CLAIM
from master_kassa.stt import LocalWhisper

MASTER, CLIENT, OWNER, VISITOR = 11, 22, 33, 44


class SharedChatStub:
    def __init__(self):
        self.typed_turns = False
        self.completions = []
        self.tool_rounds = []

    async def complete(self, system, request, schema):
        self.completions.append(json.loads(request))
        if schema == ESTIMATE_SCHEMA:
            return json.dumps({"items": [{
                "code": "COOLANT", "quantity": 1, "source_phrase": "антифриз", "confidence": 0.99,
            }], "unmatched": []})
        if schema == EXPLANATION_SCHEMA:
            return '{"reason": "general"}'
        assert schema == REPLY_SCHEMA
        return '{"label": "yes", "confidence": 0.99, "selection": []}'

    async def tool_turn(self, messages, tools):
        assert {tool["function"]["name"] for tool in tools} == {
            "get_order", "get_warranty", "get_payment", "get_refunds_list", "get_receipts",
        }
        results = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
        content = None
        if not results:
            specs = [("get_order", {}), ("get_warranty", {})]
        elif len(results) == 2 and results[0]["payments"]:
            ref = results[0]["payments"][0]["payment_ref"]
            specs = [(name, {"payment_ref": ref}) for name in ("get_payment", "get_refunds_list", "get_receipts")]
        else:
            specs = []
            content = json.dumps({
                "decision": "reject", "payment_ref": None, "line_indexes": [], "warranty_category": None,
                "owner_text": "Предлагаю отклонить претензию.", "client_text": "Проверили обращение.",
            })
        self.tool_rounds.append(specs)
        calls = [
            SimpleNamespace(id=f"call-{len(results)}-{index}", name=name, arguments=json.dumps(arguments))
            for index, (name, arguments) in enumerate(specs)
        ]
        if self.typed_turns:
            return SimpleNamespace(content=content, calls=tuple(calls))
        return {
            "content": content,
            "tool_calls": [
                {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
                for call in calls
            ],
        }


class LocalTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.ids = count(1000)
        self.messages = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, AnswerCallbackQuery):
            return True
        assert isinstance(method, SendMessage)
        message = Message(
            message_id=next(self.ids), date=datetime.now(UTC), chat=Chat(id=method.chat_id, type="private"),
            from_user=User(id=bot.id, first_name="Касса", is_bot=True),
            text=method.text,
            reply_markup=method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None,
        )
        self.messages.append(message)
        return message

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Unexpected Telegram download")
        yield


@dataclass
class App:
    runtime: Runtime
    dispatcher: Dispatcher
    delivery: Delivery
    chat: SharedChatStub
    telegram: LocalTelegram
    events: Iterator[int]

    async def message(self, actor, text, *, reply_to=None):
        event = next(self.events)
        message = Message(
            message_id=event, date=datetime.now(UTC), chat=Chat(id=actor, type="private"),
            from_user=User(id=actor, first_name="Участник", is_bot=False), text=text, reply_to_message=reply_to,
        )
        return await self.dispatcher.feed_update(self.delivery.bot, Update(update_id=event, message=message))

    async def press(self, sent, verb):
        event = next(self.events)
        data = next(button.callback_data for row in sent.reply_markup.inline_keyboard for button in row
                    if Action.unpack(button.callback_data).verb == verb)
        callback = CallbackQuery(
            id=str(event), from_user=User(id=sent.chat.id, is_bot=False, first_name="Участник"),
            chat_instance=str(sent.chat.id), message=sent, data=data,
        )
        await self.dispatcher.feed_update(self.delivery.bot, Update(update_id=event, callback_query=callback))

    def action(self, actor, text):
        event = next(self.events)
        return HumanAction(actor, event, f"msg:{event}", text)

    async def order(self):
        order = await self.runtime.orders.create(MASTER, "Клиент", "client@example.test", "Автомобиль")
        await self.runtime.orders.bind(order.order_token, CLIENT)
        return order

    async def extra_offer(self):
        order = await self.order()
        await self.runtime.billing.diagnostics_ready(order.id, self.action(MASTER, "Диагностика готова"))
        payment = await self.runtime.billing.accept_checkout(order.id, self.action(CLIENT, "Оплатить диагностику"))
        self.runtime.fake.pay(payment["id"], save_card=False)
        await self.runtime.poller.tick()
        revision, _, _ = await self.runtime.orders.propose(order.id, MASTER, [("LABOR_HOUR", Decimal(1))])
        await self.runtime.orders.confirm(order.id, revision, self.action(MASTER, "Подтвердить смету"))
        await self.runtime.orders.begin_work(order.id, MASTER)
        extra = self.dispatcher["extra"]
        draft, _, _ = await extra.propose(order.id, self.action(MASTER, "антифриз x 1"))
        assert await extra.confirm(order.id, draft, self.action(MASTER, "Подтвердить допработы")) == "awaiting"
        await self.delivery.tick()
        offer = next(message for message in self.telegram.messages if "Согласны?" in message.text)
        return order, offer


@pytest.fixture
def settings():
    return Settings(_env_file=None, telegram_bot_token=None, master_tg_ids=[MASTER], owner_tg_ids=[OWNER])


@pytest.fixture
async def sessions():
    engine, sessions = connect("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield sessions
    finally:
        await engine.dispose()


@pytest.fixture
async def app(settings, sessions, core_catalog):
    telegram = LocalTelegram()
    chat = SharedChatStub()
    async with Bot("123:offline", session=telegram) as bot:
        runtime, dispatcher, delivery = await build_runtime(
            settings, sessions, core_catalog, FakeYooKassaMCP(), chat, LocalWhisper(), bot,
        )
        yield App(runtime, dispatcher, delivery, chat, telegram, count(1))


async def test_runtime_starts_offline_with_shared_guard_and_renderer(settings, sessions, core_catalog):
    async def unexpected_send(*args, **kwargs):
        pytest.fail("Startup must not send a Telegram message")

    telegram = SimpleNamespace(send_message=unexpected_send)
    runtime, dispatcher, delivery = await build_runtime(
        settings, sessions, core_catalog, FakeYooKassaMCP(), SharedChatStub(), LocalWhisper(), telegram,
    )
    assert settings.telegram_bot_token is None
    assert [router.name for router in dispatcher.sub_routers] == ["client", "master", "owner", "extra_work", "claims"]
    assert set(dispatcher.resolve_used_update_types()) == {"message", "callback_query"}
    assert dispatcher["runtime"] is runtime
    guard = runtime.billing.guard
    assert isinstance(guard, RulesGuard) and guard._transport is runtime.fake
    assert guard is runtime.claims.refunds.guard is runtime.poller.guard is dispatcher["extra"].guard
    assert runtime.poller.reconcile_for_owner.__self__ is runtime.poller
    assert delivery.renderer is render
    await runtime.poller.tick()
    await delivery.tick()
    assert not runtime.fake.calls


async def test_extra_work_reply_cannot_open_claim(app):
    _, offer = await app.extra_offer()
    await app.press(offer, "x_reply")
    prompt = app.telegram.messages[-1]
    await app.message(CLIENT, "Да, давайте!")
    assert "Ответьте на сообщение" in app.telegram.messages[-1].text
    assert len(app.chat.completions) == 2
    await app.message(CLIENT, "Да, давайте!", reply_to=prompt)
    assert "Согласие сохранено" in app.telegram.messages[-1].text
    assert len(app.chat.completions) == 3
    assert not app.chat.tool_rounds


async def test_claim_dialog_wins_over_reply_to_extra_offer(app):
    _, offer = await app.extra_offer()
    await app.message(CLIENT, "/claim")
    complaint = "После ремонта снова стучит"
    await app.message(CLIENT, complaint, reply_to=offer)
    assert "Претензия" in app.telegram.messages[-1].text
    assert len(app.chat.completions) == 2
    async with app.runtime.orders.sessions() as session:
        claim = await session.scalar(select(Approval).where(Approval.type == CLAIM))
    assert claim.raw_text == complaint and claim.details["state"] == "proposed"


async def test_text_without_feature_dialog_reaches_core(app):
    assert await app.message(VISITOR, "Здравствуйте") is UNHANDLED
    await app.message(MASTER, "/new")
    await app.message(MASTER, "Иван")
    assert "Укажите телефон" in app.telegram.messages[-1].text
    order = await app.order()
    context = app.dispatcher.fsm.get_context(bot=app.delivery.bot, chat_id=CLIENT, user_id=CLIENT)
    await context.set_state(LimitInput.amount)
    await context.set_data({"order_id": order.id, "limit_version": 0})
    await app.message(CLIENT, "2500")
    assert "Лимит 2 500 ₽ сохранён" in app.telegram.messages[-1].text
    assert not app.chat.tool_rounds and not app.chat.completions


async def test_standalone_customer_complaint_is_preserved(app):
    await app.order()
    await app.message(CLIENT, "Когда забрал машину, снова появился стук")
    assert "Претензия" in app.telegram.messages[-1].text
    assert app.chat.tool_rounds and not app.chat.completions


@pytest.mark.parametrize("failing", [None, "payments", "refunds", "extra_payments"])
async def test_poller_runs_every_handler_even_after_failure(app, monkeypatch, caplog, failing):
    handlers = {
        "payments": "_poll_payments", "refunds": "_poll_refunds", "extra_payments": "recover_extra_payments",
    }
    calls = []

    def record(name):
        async def handler():
            calls.append(name)
            if name == failing:
                raise RuntimeError("handler failed")

        return handler

    for name, method in handlers.items():
        monkeypatch.setattr(app.runtime.poller, method, record(name))
    await app.runtime.poller.tick()
    assert calls == list(handlers)
    if failing:
        assert f"poll_handler_failed handler={failing} type=RuntimeError" in caplog.text
    else:
        assert not caplog.records


@pytest.mark.parametrize("typed_turns", [False, True], ids=["shared-dict", "owner-turn"])
async def test_investigation_and_extra_work_share_llm_client(app, typed_turns):
    app.chat.typed_turns = typed_turns
    order, offer = await app.extra_offer()
    await app.message(CLIENT, "Да, давайте!", reply_to=offer)
    assert "Согласие сохранено" in app.telegram.messages[-1].text
    runtime = app.runtime
    tools = ClaimTools(runtime.billing.guard, runtime.orders.business_id, order.id, runtime.orders.catalog, now())
    proposal = await runtime.claims.investigator.run("Работа не устранила стук", tools)
    assert proposal.decision == "reject"
    assert tools.order_read and tools.warranty_read
    assert tools.payments and all(tools.examined(ref) for ref in tools.payments)
    assert len(app.chat.completions) == 3 and len(app.chat.tool_rounds) == 3
