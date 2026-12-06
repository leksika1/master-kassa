import asyncio

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, Filter, StateFilter
from aiogram.types import Message

from master_kassa.bot.common import send_long
from master_kassa.bot.keyboards import debtor_offer
from master_kassa.bot.voice import transcribe_voice
from master_kassa.config import Settings
from master_kassa.llm.owner_agent import OwnerAgent, ToolChat
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.analytics import Analytics
from master_kassa.services.digest import DigestRejected, DigestSchedule
from master_kassa.services.owner_mcp import OwnerMCP
from master_kassa.services.owner_qa import OwnerQA

from .session import REJECTED_REQUEST_ERRORS


def register_owner_qa(dp: Dispatcher, analytics: Analytics, guard: RulesGuard, chat: ToolChat | None,
                      *, expensive=None) -> None:
    provider = OwnerMCP(analytics.sessions, analytics.business_id, guard)
    dp["owner_qa"] = OwnerQA(analytics, provider, OwnerAgent(chat) if chat is not None else None, expensive=expensive)
    dp.include_router(build_router())


def start_owner_digest(settings: Settings, analytics: Analytics, bot: Bot) -> asyncio.Task | None:
    if not settings.owner_digest_enabled:
        return None

    async def send(recipient: int, text: str):
        try:
            return await bot.send_message(recipient, text)
        except TelegramRetryAfter as exc:
            raise DigestRejected(exc.retry_after) from None
        except REJECTED_REQUEST_ERRORS:
            raise DigestRejected() from None

    schedule = DigestSchedule(analytics, send, settings.owner_digest_time)
    return asyncio.create_task(schedule.run())


class OwnerQuestion(Filter):
    async def __call__(self, message: Message, owner_qa: OwnerQA) -> bool:
        return await owner_qa.allowed(message.from_user.id)


async def digest(message: Message, owner_qa: OwnerQA):
    await send_long(message, await owner_qa.digest(message.from_user.id))


async def unpaid(message: Message, owner_qa: OwnerQA):
    await send_with_reminder(message, owner_qa, await owner_qa.unpaid(message.from_user.id))


async def send_with_reminder(message: Message, owner_qa: OwnerQA, text: str, question: str | None = None):
    count = await owner_qa.reminder_count(message.from_user.id, question)
    await send_long(message, text, reply_markup=debtor_offer(count) if count else None)


async def question(message: Message, owner_qa: OwnerQA):
    with owner_qa.expensive.admit(message.from_user.id):
        result = await owner_qa.answer(message.from_user.id, message.text)
    await send_with_reminder(message, owner_qa, result, message.text)


async def voice_question(message: Message, bot: Bot, runtime, owner_qa: OwnerQA):
    actor = message.from_user.id
    await owner_qa.require_owner(actor)
    with owner_qa.expensive.admit(actor):
        transcript = await transcribe_voice(bot, message.voice, runtime.stt)
        result = await owner_qa.answer(actor, transcript)
    await send_with_reminder(message, owner_qa, result, transcript)


def build_router() -> Router:
    router = Router(name="owner_qa")
    router.message.register(digest, Command("digest"))
    router.message.register(unpaid, Command("unpaid"))
    router.message.register(question, StateFilter(None), F.text, ~F.text.startswith("/"), OwnerQuestion())
    router.message.register(voice_question, StateFilter(None), F.voice, OwnerQuestion())
    return router


router = build_router()
