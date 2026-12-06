import asyncio
from datetime import time, timedelta
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher, F, Router
from aiogram.methods import SendMessage
from aiogram.types import Update
from sqlalchemy import select

from master_kassa.bot.__main__ import errors
from master_kassa.bot.owner_qa import register_owner_qa
from master_kassa.config import Settings
from master_kassa.db.models import AuditLog, Business, Notification
from master_kassa.llm.owner_agent import Call, Turn
from master_kassa.services.analytics import Period
from master_kassa.services.digest import ATTEMPT, UNKNOWN, DigestRejected, DigestSchedule
from master_kassa.services.owner_qa import OwnerQA
from master_kassa.workers.poller import Poller


async def test_daily_schedule_respects_moscow_time_and_retries_only_failed_owner(seed, at):
    async with seed.sessions.begin() as session:
        business = await session.get(Business, seed.analytics.business_id)
        business.owner_tg_ids = [101, 102, 102]
    sent = []
    fail = {102}

    async def send(recipient, text):
        async with seed.sessions() as session:
            event = await session.scalar(select(AuditLog).order_by(AuditLog.id.desc()).limit(1))
            assert event.tool == ATTEMPT
        if recipient in fail:
            fail.remove(recipient)
            raise DigestRejected(120)
        sent.append((recipient, text))

    schedule = DigestSchedule(seed.analytics, send, time(9))
    await schedule.tick(at.replace(hour=5, minute=59))
    assert not sent
    await schedule.tick(at.replace(hour=6))
    assert [recipient for recipient, _ in sent] == [101]
    scheduler_after_restart = DigestSchedule(seed.analytics, send, time(9))
    await scheduler_after_restart.tick(at.replace(hour=6, minute=1))
    assert [recipient for recipient, _ in sent] == [101]
    await scheduler_after_restart.tick(at)
    await scheduler_after_restart.tick(at)
    assert [recipient for recipient, _ in sent] == [101, 102]
    assert "Сводка за 04.12.2026" in sent[0][1]
    assert "подтверждённые при сверке за период 04.12.2026: 3800,00 ₽. Число оплат: 2" in sent[0][1]
    assert "Возвратов: 1 на 300,00 ₽" in sent[0][1]
    assert "Сводка за 04.12.2026" in await OwnerQA(seed.analytics, seed.provider, None).digest(101, at=at)


@pytest.mark.parametrize(("error", "event"), [(TimeoutError, UNKNOWN), (asyncio.CancelledError, ATTEMPT)])
async def test_unknown_or_interrupted_digest_does_not_resend(seed, at, error, event):
    sent = []

    async def send(recipient, text):
        sent.append(recipient)
        raise error

    schedule = DigestSchedule(seed.analytics, send, time(9))
    if error is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await schedule.tick(at)
    else:
        await schedule.tick(at)
    restarted = DigestSchedule(seed.analytics, send, time(9))
    await restarted.tick(at + timedelta(minutes=5))
    assert sent == [101]
    async with seed.sessions() as session:
        rows = list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))
    assert rows[0].tool == ATTEMPT and rows[-1].tool == event
    assert all(str(101) not in entry.reason for entry in rows)


async def test_second_scheduler_does_not_send_while_first_delivery_is_in_flight(seed, at):
    sending, finish = asyncio.Event(), asyncio.Event()
    sent = []

    async def send(recipient, text):
        sent.append(recipient)
        sending.set()
        await finish.wait()

    first = DigestSchedule(seed.analytics, send, time(9))
    second = DigestSchedule(seed.analytics, send, time(9))
    task = asyncio.create_task(first.tick(at))
    try:
        await asyncio.wait_for(sending.wait(), timeout=2)
        await asyncio.wait_for(second.tick(at), timeout=2)
        assert sent == [101]
    finally:
        finish.set()
        await task


async def test_voice_limit_uses_stream_bytes_without_file_size(seed):
    from unittest.mock import AsyncMock

    from master_kassa.bot.owner_qa import voice_question
    from master_kassa.services.orders import FlowError

    async def download(source, destination, **kwargs):
        audio = b"x" * 19_000_001
        if hasattr(destination, "write"):
            destination.write(audio[:-1])
            destination.write(audio[-1:])
        else:
            destination.write_bytes(audio)

    message = SimpleNamespace(from_user=SimpleNamespace(id=101), voice=SimpleNamespace(duration=60, file_size=None))
    qa = OwnerQA(seed.analytics, seed.provider, None)
    stt = SimpleNamespace(transcribe=AsyncMock(return_value="текст"))
    with pytest.raises(FlowError, match="4 минут"):
        await voice_question(message, SimpleNamespace(download=download), SimpleNamespace(stt=stt), qa)
    stt.transcribe.assert_not_awaited()


async def test_voice_admission_precedes_download_and_caps_concurrency(seed):
    from unittest.mock import AsyncMock

    from master_kassa.bot.owner_qa import voice_question
    from master_kassa.services.request_limits import ExpensiveRequests, RequestLimitError

    async with seed.sessions.begin() as session:
        business = await session.get(Business, seed.analytics.business_id)
        business.owner_tg_ids = [101, 102, 103]
    started, resume = asyncio.Event(), asyncio.Event()

    async def download(voice, destination, **kwargs):
        started.set()
        await resume.wait()
        destination.write(b"voice")

    def message(actor):
        return SimpleNamespace(from_user=SimpleNamespace(id=actor), answer=AsyncMock(),
                               voice=SimpleNamespace(duration=60, file_size=None))

    bot = SimpleNamespace(download=AsyncMock(side_effect=download))
    runtime = SimpleNamespace(stt=SimpleNamespace(transcribe=AsyncMock(return_value="текст")))
    qa = OwnerQA(seed.analytics, seed.provider, None,
                 expensive=ExpensiveRequests(per_user=2, per_business=3, parallel=1))
    first = asyncio.create_task(voice_question(message(101), bot, runtime, qa))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(RequestLimitError, match="слишком много"):
            await voice_question(message(102), bot, runtime, qa)
        assert bot.download.await_count == 1
    finally:
        resume.set()
        await first
    await voice_question(message(101), bot, runtime, qa)
    with pytest.raises(RequestLimitError, match="часто"):
        await voice_question(message(101), bot, runtime, qa)
    await voice_question(message(102), bot, runtime, qa)
    with pytest.raises(RequestLimitError, match="часто"):
        await voice_question(message(103), bot, runtime, qa)
    assert bot.download.await_count == runtime.stt.transcribe.await_count == 3


def test_digest_setting_defaults_and_time_validation():
    settings = Settings(_env_file=None)
    assert settings.owner_digest_enabled is False
    assert settings.owner_digest_time == time(9)
    with pytest.raises(ValueError):
        Settings(_env_file=None, owner_digest_time="09:00+03:00")


async def test_poller_queues_reminders_without_chat_and_owner_can_read_them(seed, at, monkeypatch):
    monkeypatch.setattr("master_kassa.workers.poller.now", lambda: at)
    worker = Poller(seed.sessions, seed.guard, seed.analytics.business_id, reminder_hours=48)
    await worker.tick()
    await worker.tick()
    async with seed.sessions() as session:
        notifications = list(await session.scalars(select(Notification).where(Notification.kind == "reminder")))
    queued = [row for row in notifications if row.data.get("url")]
    assert len(queued) == 2
    days = sorted(row.created_at.date() for row in notifications)
    period = Period(days[0] - timedelta(days=1), days[-1] + timedelta(days=2))
    assert (await seed.analytics.unpaid_reminders(period)).data["client_reminders"] == 3


async def test_bot_dispatches_text_voice_and_commands_only_for_owner(seed, stub_chat, monkeypatch, at):
    monkeypatch.setattr("master_kassa.services.owner_qa.now", lambda: at)
    tool = Turn(calls=(Call("call", "unpaid", '{"older_than_days": 3}'),))
    reply = Turn('{"metrics":["m1.debtors_and_link_statuses"]}')
    chat = stub_chat(tool, reply, tool, reply)
    replies = []
    client_texts = []
    downloads = []

    class BotStub(Bot):
        async def __call__(self, method, request_timeout=None):
            assert isinstance(method, SendMessage)
            replies.append(method.text)
            return True

        async def download(self, source, destination, **kwargs):
            downloads.append(source.file_id)
            destination.write(b"voice")

    class SttStub:
        async def transcribe(self, audio):
            assert audio.read_bytes() == b"voice"
            return "Кто не оплатил?"

    dispatcher = Dispatcher(runtime=SimpleNamespace(stt=SttStub()))
    dispatcher.errors.register(errors)
    generic_client = Router(name="generic_client")

    @generic_client.message(F.text)
    async def client_text(message):
        client_texts.append(message.text)

    register_owner_qa(dispatcher, seed.analytics, seed.guard, chat)
    dispatcher.include_router(generic_client)
    async with BotStub("123456:example") as bot:
        async def feed(actor, **content):
            update = Update.model_validate({"update_id": len(replies) + 1, "message": {
                "message_id": len(replies) + 1, "date": 1796475600, "chat": {"id": actor, "type": "private"},
                "from": {"id": actor, "is_bot": False, "first_name": "Владелец"}, **content,
            }})
            await dispatcher.feed_update(bot, update)

        await feed(555, text="Кто не оплатил?")
        assert not replies and not chat.requests
        assert client_texts == ["Кто не оплатил?"]
        await feed(555, text="/digest")
        assert replies[-1] == "Команда доступна владельцу."
        await feed(101, text="/digest")
        assert replies[-1].startswith("Сводка за 04.12.2026")
        await feed(101, text="/unpaid")
        assert "Борис" in replies[-1]
        await feed(101, text="Кто не оплатил?")
        assert "Борис · 6500,00 ₽" in replies[-1]
        assert client_texts == ["Кто не оплатил?"]
        await feed(101, voice={"file_id": "file", "file_unique_id": "unique", "duration": 3})
        assert downloads == ["file"]
        assert "Борис · 6500,00 ₽" in replies[-1]
        await feed(101, voice={"file_id": "file", "file_unique_id": "unique", "duration": 241})
        assert replies[-1].startswith("Пришлите запись")
        assert downloads == ["file"]
