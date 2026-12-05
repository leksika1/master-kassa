from datetime import time, timedelta
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher, F, Router
from aiogram.methods import SendMessage
from aiogram.types import Update
from sqlalchemy import select

from master_kassa.bot.__main__ import errors
from master_kassa.bot.owner_qa import router
from master_kassa.config import Settings
from master_kassa.db.models import Business, Notification
from master_kassa.llm.owner_agent import Call, OwnerAgent, Turn
from master_kassa.services.analytics import Period
from master_kassa.services.digest import DigestSchedule
from master_kassa.services.owner_qa import OwnerQA
from master_kassa.workers.poller import Poller


async def test_daily_schedule_respects_moscow_time_and_retries_only_failed_owner(seed, at):
    async with seed.sessions.begin() as session:
        business = await session.get(Business, seed.analytics.business_id)
        business.owner_tg_ids = [101, 102, 102]
    sent = []
    fail = {102}

    async def send(recipient, text):
        if recipient in fail:
            fail.remove(recipient)
            raise RuntimeError("Demo failure")
        sent.append((recipient, text))

    schedule = DigestSchedule(seed.analytics, send, time(9))
    await schedule.tick(at.replace(hour=5, minute=59))
    assert not sent
    await schedule.tick(at.replace(hour=6))
    assert [recipient for recipient, _ in sent] == [101]
    scheduler_after_restart = DigestSchedule(seed.analytics, send, time(9))
    await scheduler_after_restart.tick(at)
    await scheduler_after_restart.tick(at)
    assert [recipient for recipient, _ in sent] == [101, 102]
    assert "Сводка за 04.12.2026" in sent[0][1]
    assert "Оплат: 2 на 3800,00 ₽" in sent[0][1]
    assert "Возвратов: 1 на 300,00 ₽" in sent[0][1]
    assert "Сводка за 04.12.2026" in await OwnerQA(seed.analytics, seed.provider, None).digest(101, at=at)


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
    chat = stub_chat(tool, Turn("Не оплатил Борис."), tool, Turn("Не оплатил Борис."))
    qa = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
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
            destination.write_bytes(b"voice")

    class SttStub:
        async def transcribe(self, audio):
            assert audio.read_bytes() == b"voice"
            return "Кто не оплатил?"

    dispatcher = Dispatcher(runtime=SimpleNamespace(owner_qa=qa, stt=SttStub()))
    dispatcher.errors.register(errors)
    generic_client = Router(name="generic_client")

    @generic_client.message(F.text)
    async def client_text(message):
        client_texts.append(message.text)

    dispatcher.include_routers(router, generic_client)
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
        assert replies[-1] == "Не оплатил Борис."
        assert client_texts == ["Кто не оплатил?"]
        await feed(101, voice={"file_id": "file", "file_unique_id": "unique", "duration": 3})
        assert downloads == ["file"]
        assert replies[-1] == "Не оплатил Борис."
        await feed(101, voice={"file_id": "file", "file_unique_id": "unique", "duration": 241})
        assert replies[-1].startswith("Пришлите запись")
        assert downloads == ["file"]
