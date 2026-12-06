from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from master_kassa.bot import notifications
from master_kassa.config import ConsentSettings, Settings
from master_kassa.db.models import Approval, Client, EstimateLine, Notification, PaymentOp, WorkOrder, utc
from master_kassa.db.repositories import contact_of, snapshot
from master_kassa.domain.receipt import receipt_for
from master_kassa.domain.states import LineStatus, OrderStatus, Purpose
from master_kassa.rules.errors import GuardViolation
from master_kassa.rules.guard import Charge
from master_kassa.services import extra_work
from master_kassa.services.analytics import Analytics, Period
from master_kassa.services.orders import FlowError
from master_kassa.workers import poller

from .conftest import CLIENT, MASTER


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setenv("QUIET_HOURS", "22:00-09:00")
    clock = SimpleNamespace(at=datetime(2030, 1, 1, 13, tzinfo=UTC))
    for module in (notifications, extra_work, poller):
        monkeypatch.setattr(module, "now", lambda: clock.at)
    return clock


def delivery(shop):
    send = AsyncMock(side_effect=lambda *_args, **_kwargs: SimpleNamespace(message_id=987))
    return notifications.Delivery(
        shop.sessions, shop.orders.business_id, SimpleNamespace(send_message=send), fake=True,
    ), send


def sent_about(send, phrase):
    return [call for call in send.await_args_list if phrase in call.args[1]]


@pytest.mark.parametrize(("start_hour", "evening"), [(9, True), (16, True), (17, False)])
async def test_reminder_schedule_and_restart(shop, clock, start_hour, evening):
    clock.at = clock.at.replace(hour=start_hour - 3)
    order = await shop.start("0")
    draft, _ = await shop.propose(order)
    sender, send = delivery(shop)
    await sender.tick()
    first_offer, = sent_about(send, "Согласны?")
    start = clock.at
    for minute, expected in ((14, 0), (15, 1), (59, 1), (60, 2)):
        clock.at = start + timedelta(minutes=minute)
        await poller.Poller(shop.sessions, shop.billing.guard, shop.orders.business_id).tick()
        await sender.tick()
        reminders = sent_about(send, "Если будет удобно")
        assert len(reminders) == expected
        for message in reminders:
            assert message.args[0] == CLIENT
            assert len(message.args[1]) <= 400
            assert message.kwargs["reply_markup"] == first_offer.kwargs["reply_markup"]
    assert not sent_about(send, "Клиент не ответил")
    clock.at = start + timedelta(hours=3)
    await shop.poller.tick()
    await sender.tick()
    assert len(sent_about(send, "Клиент не ответил")) == 1
    clock.at = max(clock.at, start.replace(hour=16))
    for _ in range(2):
        await shop.poller.tick()
        await sender.tick()
    assert len(sent_about(send, "Клиент не ответил")) == 1
    assert len(sent_about(send, "Если будет удобно")) == (3 if evening else 2)
    assert (await shop.extra.find_reply(CLIENT, reply_to=987))[1:] == (draft, 1)


async def test_early_evening_hands_off_before_three_hours(shop, clock, monkeypatch):
    monkeypatch.setenv("CONSENT_EVENING_TIME", "17:30")
    monkeypatch.setenv("CONSENT_REMINDER_MINUTES", "10,45")
    shop.billing.guard.consent_settings = ConsentSettings()
    worker = poller.Poller(shop.sessions, shop.billing.guard, shop.orders.business_id)
    order = await shop.start("0")
    await shop.propose(order)
    sender, send = delivery(shop)
    await sender.tick()
    start = clock.at
    for minute, expected in ((9, 0), (10, 1), (45, 2), (89, 2), (90, 3)):
        clock.at = start + timedelta(minutes=minute)
        await worker.tick()
        await sender.tick()
        assert len(sent_about(send, "Если будет удобно")) == expected
        assert not sent_about(send, "Клиент не ответил")
    await worker.tick()
    await sender.tick()
    assert len(sent_about(send, "Клиент не ответил")) == 1


async def test_quiet_offer_begins_timers_at_delivery_and_handoff_waits_for_morning(shop, clock):
    clock.at = clock.at.replace(hour=17)
    order = await shop.start("0")
    await shop.propose(order)
    sender, send = delivery(shop)
    await sender.tick()
    start = clock.at
    clock.at = start + timedelta(hours=1)
    await shop.poller.tick()
    await sender.tick()
    assert len(sent_about(send, "Согласны?")) == 1
    clock.at = start + timedelta(hours=2)
    await shop.poller.tick()
    await sender.tick()
    assert len(sent_about(send, "Если будет удобно")) == 2
    assert not sent_about(send, "Клиент не ответил")
    clock.at = start + timedelta(hours=2, minutes=5)
    await shop.propose(order, "помпа x 1")
    await sender.tick()
    assert len(sent_about(send, "Согласны?")) == 1
    clock.at = start + timedelta(hours=12, minutes=59)
    await shop.poller.tick()
    await sender.tick()
    assert len(sent_about(send, "Согласны?")) == 1
    assert not sent_about(send, "Клиент не ответил")
    clock.at += timedelta(minutes=1)
    await sender.tick()
    assert len(sent_about(send, "Согласны?")) == 2
    assert len(sent_about(send, "Клиент не ответил")) == 1
    assert len(sent_about(send, "Если будет удобно")) == 2
    clock.at += timedelta(minutes=15)
    await shop.poller.tick()
    await sender.tick()
    assert len(sent_about(send, "Если будет удобно")) == 3


@pytest.mark.parametrize("stop", ["yes", "question", "unclear", "close"])
async def test_pending_reminders_stop_on_any_answer_or_closed_order(shop, clock, stop):
    order = await shop.start("0")
    draft, _ = await shop.propose(order)
    sender, send = delivery(shop)
    await sender.tick()
    clock.at += timedelta(minutes=15)
    await shop.poller.tick()
    if stop == "close":
        async with shop.sessions.begin() as session:
            await shop.orders.master_order(session, order.id, MASTER)
            saved = await session.get(WorkOrder, order.id)
            saved.status, saved.closed_at = OrderStatus.CLOSED, clock.at
    elif stop == "yes":
        await shop.extra.reply(order.id, draft, 1, shop.action(CLIENT, "Согласен"), choice="yes")
    else:
        shop.llm.responses.append({"label": stop, "confidence": 0.99, "selection": []})
        await shop.extra.reply(order.id, draft, 1, shop.action(CLIENT, "А сколько времени?"), reply_to=987)
    await sender.tick()
    clock.at += timedelta(hours=5)
    await shop.poller.tick()
    await sender.tick()
    assert not sent_about(send, "Если будет удобно")
    assert not sent_about(send, "Клиент не ответил")


async def test_quiet_hours_allow_reply_to_client_question(shop, clock):
    order = await shop.start("0")
    draft, _ = await shop.propose(order)
    sender, send = delivery(shop)
    await sender.tick()
    clock.at = clock.at.replace(hour=20)
    shop.llm.responses.append({"label": "question", "confidence": 0.99, "selection": []})
    await shop.extra.reply(order.id, draft, 1, shop.action(CLIENT, "Сколько времени?"), reply_to=987)
    async with shop.sessions() as session:
        notice = await session.scalar(select(Notification).where(Notification.key.contains(":question:")))
    question_id = int(notice.data["buttons"][0][2])
    await shop.extra.answer(order.id, question_id, shop.action(text="Около часа"))
    await sender.tick()
    assert len(sent_about(send, "Около часа")) == 1


async def test_client_reminder_due_at_quiet_start_is_sent_in_the_morning(shop, clock):
    clock.at = clock.at.replace(hour=18, minute=45)
    order = await shop.start("0")
    await shop.propose(order)
    sender, send = delivery(shop)
    await sender.tick()
    clock.at += timedelta(minutes=15)
    await shop.poller.tick()
    await sender.tick()
    assert not sent_about(send, "Если будет удобно")
    clock.at += timedelta(hours=11)
    await sender.tick()
    assert len(sent_about(send, "Если будет удобно")) == 1


async def test_recovered_second_reminder_after_evening_cutoff_skips_the_evening_slot(shop, clock):
    order = await shop.start("0")
    await shop.propose(order)
    sender, send = delivery(shop)
    await sender.tick()
    clock.at = (clock.at + timedelta(days=1)).replace(hour=6)
    await shop.poller.tick()
    await sender.tick()
    assert len(sent_about(send, "Если будет удобно")) == 2
    assert len(sent_about(send, "Клиент не ответил")) == 1


async def test_withdrawal_suppresses_pending_work_approval_notices(shop, clock):
    order = await shop.start("700")
    draft, state = await shop.propose(order)
    assert state == "approved"
    async with shop.sessions() as session:
        saved = await session.get(Approval, draft)
    await shop.extra.withdraw(order.id, draft, saved.details["consent_id"], shop.action(CLIENT, "отменить"))
    sender, send = delivery(shop)
    await sender.tick()
    assert not sent_about(send, "в рамках вашего лимита")
    assert not sent_about(send, "согласованы.")
    assert len(sent_about(send, "Клиент отменил согласие — не выполняйте")) == 1


@pytest.mark.parametrize("card", [False, True])
async def test_expired_consent_reoffers_instead_of_charging(shop, monkeypatch, card):
    monkeypatch.setenv("CONSENT_TTL_HOURS", "12")
    shop.billing.guard.consent_settings = ConsentSettings()
    order = await shop.start("0", card=card)
    draft, _ = await shop.propose(order)
    await shop.extra.reply(order.id, draft, 1, shop.action(CLIENT, "Согласен"), choice="yes")
    async with shop.sessions.begin() as session:
        saved = await session.get(Approval, draft)
        evidence = await session.get(Approval, saved.details["consent_id"])
        assert utc(evidence.valid_until) - utc(evidence.created_at) == timedelta(hours=12)
        evidence.created_at -= timedelta(hours=12)
        evidence.valid_until -= timedelta(hours=12)
    assert await shop.extra.complete(order.id, draft, shop.action(text="Выполнено")) is None
    async with shop.sessions() as session:
        saved = await session.get(Approval, draft)
        assert saved.details["state"] == "awaiting"
        assert saved.details["offer_version"] == 2 and saved.details["done"]
        assert await session.scalar(select(PaymentOp.id).where(PaymentOp.purpose == Purpose.EXTRA)) is None
        notices = list(await session.scalars(select(Notification).where(Notification.recipient == MASTER)))
        assert any("срок согласия" in notice.data.get("text", "").lower() for notice in notices)
    await shop.extra.reply(order.id, draft, 2, shop.action(CLIENT, "Согласен"), choice="yes")
    async with shop.sessions() as session:
        assert await session.scalar(select(PaymentOp.id).where(PaymentOp.purpose == Purpose.EXTRA))


@pytest.mark.parametrize("legacy", [False, True])
async def test_guard_rejects_expired_proof_even_with_completed_lines(shop, monkeypatch, legacy):
    order = await shop.start("0", card=False)
    draft, _ = await shop.propose(order)
    await shop.extra.reply(order.id, draft, 1, shop.action(CLIENT, "Согласен"), choice="yes")
    async with shop.sessions.begin() as session:
        saved = await session.get(Approval, draft)
        evidence = await session.get(Approval, saved.details["consent_id"])
        expires_at = utc(evidence.valid_until)
        if legacy:
            evidence.valid_until = None
        rows = list(await session.scalars(select(EstimateLine).where(EstimateLine.revision == draft,
                                                                    EstimateLine.kind == "extra")))
        for row in rows:
            row.status = LineStatus.DONE
        client = await session.get(Client, order.client_id)
        command = Charge(order.id, Purpose.EXTRA, evidence.id, saved.details["master_id"], saved.amount,
                         receipt_for([snapshot(row) for row in rows], contact_of(client), order.tax_system_code),
                         "link")
    monkeypatch.setattr("master_kassa.rules.guard.now", lambda: expires_at)
    with pytest.raises(GuardViolation, match="согласие"):
        await shop.billing.guard.create_payment(command)
    async with shop.sessions() as session:
        assert await session.scalar(select(PaymentOp.id).where(PaymentOp.purpose == Purpose.EXTRA)) is None


@pytest.mark.parametrize("limit", ["0", "700"])
async def test_withdrawal_is_a_decline_and_releases_the_reservation(shop, limit):
    order = await shop.start(limit)
    draft, state = await shop.propose(order)
    if state == "awaiting":
        await shop.extra.reply(order.id, draft, 1, shop.action(CLIENT, "Согласен"), choice="yes")
    async with shop.sessions() as session:
        saved = await session.get(Approval, draft)
        consent = saved.details["consent_id"]
    with pytest.raises(FlowError):
        await shop.extra.withdraw(order.id, draft, consent, shop.action(MASTER, "Отменить"))
    assert await shop.extra.withdraw(order.id, draft, consent, shop.action(CLIENT, "Отменить"))
    assert not await shop.extra.withdraw(order.id, draft, consent, shop.action(CLIENT, "Отменить"))
    with pytest.raises(FlowError):
        await shop.extra.complete(order.id, draft, shop.action())
    analytics = Analytics(shop.sessions, shop.orders.business_id, shop.orders.catalog)
    report = await analytics.extra_work(Period(datetime(2020, 1, 1).date(), datetime(2100, 1, 1).date()),
                                        "declined")
    assert report.data["count"] == 1 and report.data["total_rub"] == Decimal("700")
    _, state = await shop.propose(order)
    assert state == ("approved" if limit == "700" else "awaiting")


def test_consent_defaults():
    settings = Settings(_env_file=None)
    assert settings.consent_reminder_minutes == (15, 60)
    assert settings.consent_evening_time.isoformat(timespec="minutes") == "19:00"
    assert settings.consent_ttl_hours == 24
