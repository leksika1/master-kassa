import asyncio
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message, Update, User
from sqlalchemy import select

from master_kassa.bot import __main__ as entrypoint

from master_kassa.bot.__main__ import Runtime, build_runtime, start_runtime_tasks
from master_kassa.bot.claims import ClaimAction
from master_kassa.bot.keyboards import Action
from master_kassa.bot.notifications import Delivery, render
from master_kassa.config import Settings
from master_kassa.db.models import Approval, Base, Business, Notification, PaymentOp, SavedPaymentMethod, now, utc
from master_kassa.db.repositories import notify
from master_kassa.db.session import connect
from master_kassa.domain.money import amount_json
from master_kassa.domain.states import ConsentType
from master_kassa.llm.claim_tools import ClaimTools
from master_kassa.llm.extra_work import EXPLANATION_SCHEMA, REPLY_SCHEMA
from master_kassa.llm.parser import SCHEMA as ESTIMATE_SCHEMA
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.rules.consent import HumanAction
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.analytics import BUSINESS_TIME, Period
from master_kassa.services.claims import CLAIM
from master_kassa.services.digest import DigestSchedule
from master_kassa.services.extra_work import DRAFT
from master_kassa.stt import LocalWhisper

MASTER, CLIENT, OWNER, VISITOR = 11, 22, 33, 44


@pytest.mark.parametrize("interval", ["inf", "1e100", "1e6", "0.00000000001"])
async def test_invalid_reminder_interval_stops_before_startup(monkeypatch, interval):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:fixture")
    monkeypatch.setenv("MASTER_TG_IDS", str(MASTER))
    monkeypatch.setenv("REMINDER_HOURS", interval)
    connect = Mock(side_effect=AssertionError("Database startup reached with an invalid interval"))
    monkeypatch.setattr(entrypoint, "connect", connect)
    with pytest.raises(SystemExit, match="REMINDER_HOURS"):
        await entrypoint.main()
    connect.assert_not_called()


def test_fractional_reminder_interval_is_accepted(monkeypatch):
    monkeypatch.setenv("REMINDER_HOURS", "0.5")
    assert entrypoint.load_settings().reminder_hours == 0.5


class SharedChatStub:
    def __init__(self):
        self.typed_turns = False
        self.propose_refund = False
        self.completions = []
        self.tool_rounds = []

    async def complete(self, system, request, schema, **options):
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
        names = {tool["function"]["name"] for tool in tools}
        results = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
        if "unpaid" in names:
            if not results:
                self.tool_rounds.append([("unpaid", {"older_than_days": 3})])
                return {"tool_calls": [{"id": "owner-1", "type": "function", "function": {
                    "name": "unpaid", "arguments": '{"older_than_days":3}',
                }}]}
            self.tool_rounds.append([])
            assert "m1.total_debt" in results[0]["metrics"]
            return {"content": '{"metrics":["m1.total_debt"]}'}
        assert names == {
            "get_order", "get_warranty", "get_payment", "get_refunds_list", "get_receipts",
        }
        content = None
        if not results:
            specs = [("get_order", {}), ("get_warranty", {})]
        elif len(results) == 2 and results[0]["payments"]:
            ref = results[0]["payments"][0]["payment_ref"]
            specs = [(name, {"payment_ref": ref}) for name in ("get_payment", "get_refunds_list", "get_receipts")]
        else:
            specs = []
            proposal = {
                "decision": "reject", "payment_ref": None, "line_indexes": [], "warranty_category": None,
                "owner_text": "Предлагаю отклонить претензию.", "client_text": "Проверили обращение.",
            }
            if self.propose_refund:
                proposal.update(decision="refund_full", payment_ref=results[0]["payments"][0]["payment_ref"],
                                warranty_category="diagnostic", owner_text="Ошибка при диагностике.")
            content = json.dumps(proposal)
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
        self.history = {}

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, (EditMessageText, EditMessageReplyMarkup)):
            key = (method.chat_id, method.message_id)
            data = {"reply_markup": method.reply_markup}
            if isinstance(method, EditMessageText):
                data["text"] = method.text
            message = self.history[key].model_copy(update=data)
            self.history[key] = message
            self.messages.append(message)
            return message
        assert isinstance(method, SendMessage)
        message = Message(
            message_id=next(self.ids), date=datetime.now(UTC), chat=Chat(id=method.chat_id, type="private"),
            from_user=User(id=bot.id, first_name="Касса", is_bot=True),
            text=method.text,
            reply_markup=method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None,
        )
        self.messages.append(message)
        self.history[method.chat_id, message.message_id] = message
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

    async def press(self, sent, verb, *, arg=None, order=None):
        event = next(self.events)
        data = next(button.callback_data for row in sent.reply_markup.inline_keyboard for button in row
                    if Action.unpack(button.callback_data).verb == verb
                    and (arg is None or Action.unpack(button.callback_data).arg == arg)
                    and (order is None or Action.unpack(button.callback_data).order == order))
        callback = CallbackQuery(
            id=str(event), from_user=User(id=sent.chat.id, is_bot=False, first_name="Участник"),
            chat_instance=str(sent.chat.id), message=sent, data=data,
        )
        await self.dispatcher.feed_update(self.delivery.bot, Update(update_id=event, callback_query=callback))

    def action(self, actor, text):
        event = next(self.events)
        return HumanAction(actor, event, f"msg:{event}", text)

    async def order(self, *, master=MASTER):
        order = await self.runtime.orders.create(master, "Клиент", "client@example.test", "Автомобиль")
        await self.runtime.orders.bind(order.order_token, CLIENT)
        return order

    async def paid_diagnostics(self, *, save_card=False, master=MASTER):
        order = await self.order(master=master)
        await self.runtime.billing.diagnostics_ready(order.id, self.action(master, "Диагностика готова"))
        payment = await self.runtime.billing.accept_checkout(order.id, self.action(CLIENT, "Оплатить диагностику"))
        self.runtime.fake.pay(payment["id"], save_card=save_card)
        await self.runtime.poller.tick()
        return order

    async def extra_offer(self, *, save_card=False):
        order = await self.paid_diagnostics(save_card=save_card)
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


async def test_runtime_starts_offline_with_shared_guard_and_renderer(settings, sessions, core_catalog, monkeypatch):
    settings = settings.model_copy(update={"owner_digest_enabled": True})
    send_calls = []

    async def send_message(recipient, text):
        send_calls.append((recipient, text))

    telegram = SimpleNamespace(send_message=send_message)
    runtime, dispatcher, delivery = await build_runtime(
        settings, sessions, core_catalog, FakeYooKassaMCP(), SharedChatStub(), LocalWhisper(), telegram,
    )
    assert settings.telegram_bot_token is None
    assert [router.name for router in dispatcher.sub_routers] == [
        "client", "master", "owner", "extra_work", "claims", "owner_qa", "unprompted-voice",
    ]
    assert set(dispatcher.resolve_used_update_types()) == {"message", "callback_query"}
    assert dispatcher["runtime"] is runtime
    guard = runtime.billing.guard
    assert isinstance(guard, RulesGuard) and guard._transport is runtime.fake
    assert guard is runtime.claims.refunds.guard is runtime.poller.guard is dispatcher["extra"].guard
    assert runtime.poller.reconcile_for_owner.__self__ is runtime.poller
    assert delivery.renderer is render
    owner_qa = dispatcher["owner_qa"]
    assert owner_qa.analytics.business_id == runtime.orders.business_id
    assert not send_calls

    async def run_digest(schedule):
        assert schedule.analytics is owner_qa.analytics
        await schedule.tick(datetime(2026, 12, 5, 13, tzinfo=UTC))

    await runtime.poller.tick()
    await delivery.tick()
    monkeypatch.setattr(DigestSchedule, "run", run_digest)
    poller_run, delivery_run = AsyncMock(), AsyncMock()
    monkeypatch.setattr(runtime.poller, "run", poller_run)
    monkeypatch.setattr(delivery, "run", delivery_run)
    tasks = start_runtime_tasks(settings, runtime, dispatcher, delivery)
    assert len(tasks) == 3
    await asyncio.gather(*tasks)
    poller_run.assert_awaited_once()
    delivery_run.assert_awaited_once()
    assert not runtime.fake.calls
    [(recipient, text)] = send_calls
    assert recipient == OWNER and text.startswith("Сводка за 04.12.2026")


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
    order = await app.paid_diagnostics()
    await app.message(CLIENT, f"/start {order.order_token}")
    await app.press(app.telegram.messages[-1], "lim", arg="0.custom")
    await app.message(CLIENT, "2500", reply_to=app.telegram.messages[-1])
    assert "Лимит допработ: 2 500 ₽" in app.telegram.messages[-1].text
    assert not app.chat.tool_rounds and not app.chat.completions


async def test_final_review_limit_reply_is_bound_to_order(app):
    first = await app.paid_diagnostics()
    second = await app.paid_diagnostics()
    await app.message(CLIENT, f"/start {first.order_token}")
    await app.press(app.telegram.messages[-1], "lim", arg="0.custom")
    first_prompt = app.telegram.messages[-1]
    await app.message(CLIENT, f"/start {second.order_token}")
    second_limits = app.telegram.messages[-1]
    await app.press(second_limits, "lim", arg="0.custom")
    second_prompt = app.telegram.messages[-1]
    await app.press(second_limits, "lim", arg="0.custom")
    stale_prompt = app.telegram.messages[-1]
    await app.message(CLIENT, "9000")
    assert await app.runtime.billing.limit_version(first.id, CLIENT) == 0
    assert await app.runtime.billing.limit_version(second.id, CLIENT) == 0
    await app.message(CLIENT, "5000", reply_to=first_prompt)
    first_version = await app.runtime.billing.limit_version(first.id, CLIENT)
    assert first_version != 0
    assert await app.runtime.billing.limit_version(second.id, CLIENT) == 0
    await app.message(CLIENT, "1000", reply_to=second_prompt)
    second_version = await app.runtime.billing.limit_version(second.id, CLIENT)
    await app.message(CLIENT, "8000", reply_to=stale_prompt)
    assert await app.runtime.billing.limit_version(second.id, CLIENT) == second_version
    assert "изменились" in app.telegram.messages[-1].text
    async with app.runtime.orders.sessions() as session:
        for version, order, prompt, amount in [(first_version, first, first_prompt, 5000),
                                                (second_version, second, second_prompt, 1000)]:
            consent = await session.get(Approval, version)
            assert (consent.work_order_id, consent.amount) == (order.id, amount)
            assert consent.details == {"unlimited": False, "prompt_id": prompt.message_id, "limit_version": 0}


@pytest.mark.parametrize("force_reply", [False, True])
async def test_limit_prompt_does_not_intercept_extra_work_or_complaints(app, force_reply):
    extra_order, offer = await app.extra_offer()
    limit_order = await app.paid_diagnostics()
    await app.message(CLIENT, f"/start {limit_order.order_token}")
    limits = app.telegram.messages[-1]
    if force_reply:
        await app.press(offer, "x_reply")
        offer = app.telegram.messages[-1]
    await app.press(limits, "lim", arg="0.custom")
    prompt = app.telegram.messages[-1]

    await app.message(CLIENT, "Да, давайте!", reply_to=offer)
    assert "Согласие сохранено" in app.telegram.messages[-1].text
    complaint = "После ремонта снова стучит"
    await app.message(CLIENT, complaint)
    choices = app.telegram.messages[-1]
    assert "По какому заказу" in choices.text
    await app.message(CLIENT, "2500", reply_to=prompt)
    assert "Лимит допработ: 2 500 ₽" in app.telegram.messages[-1].text
    callback = CallbackQuery(
        id="claim-choice", from_user=User(id=CLIENT, is_bot=False, first_name="Клиент"),
        chat_instance=str(CLIENT), message=choices,
        data=next(item.callback_data for row in choices.reply_markup.inline_keyboard for item in row
                  if ClaimAction.unpack(item.callback_data).value == extra_order.id),
    )
    await app.dispatcher.feed_update(app.delivery.bot, Update(update_id=next(app.events), callback_query=callback))

    version = await app.runtime.billing.limit_version(limit_order.id, CLIENT)
    async with app.runtime.orders.sessions() as session:
        limit = await session.get(Approval, version)
        consent = await session.scalar(select(Approval).where(Approval.type == ConsentType.CLIENT_EXTRA))
        claim = await session.scalar(select(Approval).where(Approval.type == CLAIM))
    assert (limit.work_order_id, limit.amount) == (limit_order.id, Decimal(2500))
    assert (consent.work_order_id, consent.raw_text) == (extra_order.id, "Да, давайте!")
    assert (claim.work_order_id, claim.raw_text) == (extra_order.id, complaint)


@pytest.mark.parametrize(("verb", "text"), [("draft", "антифриз"), ("edit", "COOLANT 1")])
async def test_owner_can_ask_question_after_confirming_estimate(app, verb, text):
    async with app.runtime.orders.sessions.begin() as session:
        business = await session.get(Business, app.runtime.orders.business_id)
        business.master_tg_ids = [MASTER, OWNER]
    first = await app.paid_diagnostics(master=OWNER)
    second = await app.paid_diagnostics(master=OWNER)

    async def start_estimate(order):
        await app.message(OWNER, "/orders")
        await app.press(app.telegram.messages[-1], "open", order=order.id)
        card = app.telegram.messages[-1]
        if verb == "edit":
            await app.press(card, "draft")
            await app.message(OWNER, "антифриз")
            card = app.telegram.messages[-1]
        await app.press(card, verb)

    await start_estimate(first)
    await app.message(OWNER, text)
    confirmed = app.telegram.messages[-1]
    await app.press(confirmed, "confirm")
    begin = app.telegram.messages[-1]
    await app.message(OWNER, "Кто не оплатил?")
    assert "0,00 ₽" in app.telegram.messages[-1].text
    await start_estimate(second)
    await app.press(confirmed, "confirm")
    await app.message(OWNER, text)
    assert f"Смета по заказу №{second.id}" in app.telegram.messages[-1].text
    await app.press(app.telegram.messages[-1], "confirm")
    await app.press(begin, "begin")
    await app.message(OWNER, "Кто не оплатил?")
    assert "0,00 ₽" in app.telegram.messages[-1].text
    assert app.chat.tool_rounds == [[("unpaid", {"older_than_days": 3})], []] * 2


@pytest.mark.parametrize("owner_ids", [None, ""])
async def test_real_restart_without_owners_preserves_business(app, settings, core_catalog, monkeypatch, owner_ids):
    if owner_ids is None:
        monkeypatch.delenv("OWNER_TG_IDS", raising=False)
    else:
        monkeypatch.setenv("OWNER_TG_IDS", owner_ids)
    with pytest.raises((ValueError, SystemExit), match=r"OWNER_TG_IDS|owner_tg_ids"):
        restart = Settings(_env_file=None, business_key=settings.business_key, mcp_mode="real")
        await build_runtime(
            restart, app.runtime.orders.sessions, core_catalog, app.runtime.fake, None,
            app.runtime.stt, app.delivery.bot,
        )
    assert (await app.runtime.orders.business()).owner_tg_ids == [OWNER]


async def test_notification_accepted_before_lost_response_is_not_resent(app, monkeypatch):
    order = await app.order()
    sessions = app.runtime.orders.sessions
    async with sessions.begin() as session:
        await notify(session, order, CLIENT, "diagnostics_offer", "lost-response", amount="1000", version=0)
    at = now()
    monkeypatch.setattr("master_kassa.bot.notifications.now", lambda: at)
    send = app.telegram.make_request

    async def lose_response(*args, **kwargs):
        await send(*args, **kwargs)
        raise TimeoutError

    monkeypatch.setattr(app.telegram, "make_request", lose_response)
    await app.delivery.tick()
    at += timedelta(minutes=5)
    await app.delivery.tick()
    restarted = Delivery(sessions, app.runtime.orders.business_id, app.delivery.bot, fake=True)
    await restarted.tick()
    assert len(app.telegram.messages) == 1
    async with sessions() as session:
        notice = await session.scalar(select(Notification).where(Notification.kind == "order_card"))
    assert notice.delivered_at is None and notice.delivery_uncertain_at is not None


@pytest.mark.parametrize("retry_after", [17, None])
async def test_multipart_notification_retries_only_rejected_part(app, monkeypatch, retry_after):
    order = await app.order()
    sessions = app.runtime.orders.sessions
    async with sessions.begin() as session:
        await notify(session, order, OWNER, "claim_proposal", "multipart")
    at = now()
    monkeypatch.setattr("master_kassa.bot.notifications.now", lambda: at)
    send = app.telegram.make_request
    attempts = []

    async def reject_second_part(bot, method, **kwargs):
        attempts.append(method.text)
        if len(attempts) == 2:
            if retry_after:
                raise TelegramRetryAfter(method, "rate limited", retry_after)
            raise TelegramBadRequest(method, "rejected")
        return await send(bot, method, **kwargs)

    monkeypatch.setattr(app.telegram, "make_request", reject_second_part)
    renderer = lambda event, fake: ("А" * 2000 + "Б" * 2000 + "В" * 10, None)
    delivery = Delivery(sessions, app.runtime.orders.business_id, app.delivery.bot, fake=True, renderer=renderer)
    await delivery.tick()
    async with sessions() as session:
        notice = await session.scalar(select(Notification))
    assert notice.delivered_at is None
    delay = timedelta(seconds=retry_after or 120)
    assert utc(notice.next_attempt_at) == at + delay
    at += delay - timedelta(seconds=1)
    await delivery.tick()
    assert len(attempts) == 2
    at += timedelta(seconds=1)
    restarted = Delivery(sessions, app.runtime.orders.business_id, app.delivery.bot, fake=True, renderer=renderer)
    await restarted.tick()
    assert attempts == ["А" * 2000, "Б" * 2000, "Б" * 2000, "В" * 10]
    assert len(app.telegram.messages) == 3
    async with sessions() as session:
        notice = await session.scalar(select(Notification))
    assert notice.delivered_at is not None


async def test_final_review_external_refund_can_be_reconciled_only_by_owner(app):
    order = await app.paid_diagnostics()
    sessions = app.runtime.orders.sessions
    async with sessions() as session:
        payment = await session.scalar(select(PaymentOp).where(PaymentOp.work_order_id == order.id))
    app.runtime.fake.refunds["external"] = {
        "id": "external", "payment_id": payment.payment_id, "status": "succeeded",
        "amount": amount_json(payment.amount),
    }
    command = f"/reconcile_refund {payment.id} external 1"
    await app.message(CLIENT, command)
    assert "доступна владельцу" in app.telegram.messages[-1].text
    await app.message(OWNER, command)
    assert "Позиции внешнего возврата записаны" in app.telegram.messages[-1].text
    async with sessions() as session:
        consent = await session.scalar(select(Approval).where(Approval.details["refund_id"].as_string() == "external"))
        assert consent.actor_tg_id == OWNER
        assert consent.details == {"payment_op_id": payment.id, "refund_id": "external", "line_indexes": [0]}
    assert app.runtime.fake.calls["create_refund"] == 0


async def test_standalone_customer_complaint_is_preserved(app):
    await app.order()
    await app.message(CLIENT, "Когда забрал машину, снова появился стук")
    assert "Претензия" in app.telegram.messages[-1].text
    assert app.chat.tool_rounds and not app.chat.completions


async def test_owner_and_claim_agents_use_the_same_shared_llm_client(app):
    await app.order()
    owner_qa = app.dispatcher["owner_qa"]
    assert owner_qa.agent.chat.client is app.runtime.claims.investigator.chat.client is app.chat
    await app.message(OWNER, "Кто не оплатил?")
    assert "0,00 ₽" in app.telegram.messages[-1].text
    assert app.chat.tool_rounds == [[("unpaid", {"older_than_days": 3})], []]
    await app.message(CLIENT, "Стучит после ремонта")
    assert "Претензия" in app.telegram.messages[-1].text
    assert app.chat.tool_rounds[2] == [("get_order", {}), ("get_warranty", {})]
    async with app.runtime.orders.sessions() as session:
        claim = await session.scalar(select(Approval).where(Approval.type == CLAIM))
    assert claim.details["decision"] == "reject"


async def test_owner_question_router_leaves_dual_role_master_dialog_to_core(app):
    async with app.runtime.orders.sessions.begin() as session:
        business = await session.get(Business, app.runtime.orders.business_id)
        business.master_tg_ids = [MASTER, OWNER]
    await app.message(OWNER, "/new")
    await app.message(OWNER, "Иван")
    assert "Укажите телефон" in app.telegram.messages[-1].text
    assert not app.chat.tool_rounds


@pytest.mark.parametrize("legacy", [False, True])
async def test_extra_work_report_uses_only_the_accepted_offer_version(app, legacy):
    order, _ = await app.extra_offer(save_card=True)
    sessions = app.runtime.orders.sessions
    async with sessions.begin() as session:
        draft_id = await session.scalar(select(Approval.id).where(
            Approval.type == DRAFT, Approval.work_order_id == order.id,
        ))
        card = await session.scalar(select(SavedPaymentMethod).where(SavedPaymentMethod.client_id == order.client_id))
        card.payment_method_id = "replacement-card"
    extra = app.dispatcher["extra"]
    assert await extra.reply(order.id, draft_id, 1, app.action(CLIENT, "Согласен"), choice="yes") == "reoffered"
    assert await extra.reply(order.id, draft_id, 2, app.action(CLIENT, "Согласен"), choice="yes") == "yes"
    async with sessions.begin() as session:
        first, second = (await session.scalars(select(Approval).where(
            Approval.type == ConsentType.CLIENT_EXTRA, Approval.work_order_id == order.id,
        ).order_by(Approval.id))).all()
        assert (first.details["offer_version"], second.details["offer_version"]) == (1, 2)
        first.created_at = datetime(2026, 12, 1, 12, tzinfo=UTC)
        second.created_at = datetime(2026, 12, 2, 12, tzinfo=UTC)
        draft = await session.get(Approval, draft_id)
        assert draft.details["accepted_consent_id"] == second.id
        if legacy:
            draft.details = {key: value for key, value in draft.details.items() if key != "accepted_consent_id"}
    analytics = app.dispatcher["owner_qa"].analytics
    day_1, day_2, day_3 = (date(2026, 12, day) for day in range(1, 4))
    assert (await analytics.extra_work(Period(day_1, day_2), "approved")).data["count"] == 0
    accepted = await analytics.extra_work(Period(day_2, day_3), "approved")
    assert accepted.data["count"] == 1 and accepted.data["total_rub"] == Decimal("700")


async def test_refund_report_separates_defects_under_the_same_warranty(app):
    app.chat.propose_refund = True
    claims = app.runtime.claims
    defects = ("При диагностике пропустили утечку антифриза.", "При диагностике не нашли шум подшипника.")
    claim_ids = []
    for defect in defects:
        order = await app.paid_diagnostics()
        claim_id = await claims.submit(order.id, app.action(CLIENT, defect))
        result = await claims.approve(claim_id, 1, app.action(OWNER, "Подтвердить возврат"))
        assert result["status"] == "succeeded"
        claim_ids.append(claim_id)
    async with app.runtime.orders.sessions() as session:
        first, second = [await session.get(Approval, claim_id) for claim_id in claim_ids]
        assert first.details["warranty"] == second.details["warranty"]
        approvals = await session.scalars(select(Approval).where(Approval.type == ConsentType.OWNER_REFUND))
        assert {approval.details["reason"] for approval in approvals} == set(defects)
    today = now().astimezone(BUSINESS_TIME).date()
    analytics = app.dispatcher["owner_qa"].analytics
    report = await analytics.refunds_by_reason(Period(today - timedelta(days=1), today + timedelta(days=1)))
    assert report.data["count"] == 2
    assert {row["reason"]: row["count"] for row in report.data["reasons"]} == dict.fromkeys(defects, 1)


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
