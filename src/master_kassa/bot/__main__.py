import asyncio
import logging
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass

from aiogram import Bot, Dispatcher, F
from aiogram.types import ErrorEvent, Message

from master_kassa.codifier import load_catalog
from master_kassa.config import Settings
from master_kassa.db.session import connect
from master_kassa.llm.owner_agent import OwnerAgent, OwnerChatCompletions
from master_kassa.llm.parser import EstimateParseError, EstimateParser
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.mcp.real import YooKassaMCP
from master_kassa.rules.errors import GuardViolation
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.analytics import Analytics
from master_kassa.services.billing import Billing
from master_kassa.services.digest import DigestSchedule
from master_kassa.services.orders import FlowError, Orders, bootstrap
from master_kassa.services.owner_mcp import OwnerMCP
from master_kassa.services.owner_qa import OwnerQA
from master_kassa.stt import ApiTranscriber, LocalWhisper, SpeechToText, TranscriptionError
from master_kassa.workers.poller import Poller

from . import client, master, owner, owner_qa
from .notifications import Delivery

logger = logging.getLogger(__name__)


@dataclass
class Runtime:
    orders: Orders
    billing: Billing
    stt: SpeechToText
    fake: FakeYooKassaMCP | None
    owner_qa: OwnerQA | None = None


async def errors(event: ErrorEvent):
    exc, update = event.exception, event.update
    callback = update.callback_query
    message = update.message or (callback.message if callback else None)
    if isinstance(exc, (FlowError, GuardViolation, TranscriptionError, EstimateParseError)):
        text = str(exc)
    else:
        logger.error("bot_update_failed type=%s", type(exc).__name__)
        text = "Действие не выполнено. Попробуйте ещё раз или обратитесь к мастеру."
    if callback:
        with suppress(Exception):
            await callback.answer()
    if isinstance(message, Message):
        with suppress(Exception):
            await message.answer(text)
    return True


async def main():
    settings = Settings()
    if settings.telegram_bot_token is None:
        raise SystemExit("Укажите TELEGRAM_BOT_TOKEN. Для локального демо без токенов запустите scripts/demo_seed.py.")
    if not settings.master_tg_ids:
        raise SystemExit("Укажите MASTER_TG_IDS.")
    if settings.mcp_mode == "real" and (
        settings.yookassa_mcp_token is None or not settings.llm_api_key or not settings.llm_model
    ):
        raise SystemExit("Укажите YOOKASSA_MCP_TOKEN, LLM_API_KEY и LLM_MODEL.")
    if (settings.llm_api_key is None) != (settings.llm_model is None):
        raise SystemExit("Укажите LLM_API_KEY и LLM_MODEL вместе.")
    if settings.stt_mode == "api" and settings.stt_api_key is None:
        raise SystemExit("Укажите STT_API_KEY для STT_MODE=api.")

    catalog = load_catalog(settings.codifier_path)
    engine, sessions = connect(settings.database_url.get_secret_value())
    async with AsyncExitStack() as exit_stack:
        exit_stack.push_async_callback(engine.dispose)
        fake = FakeYooKassaMCP() if settings.mcp_mode == "fake" else None
        transport = fake if fake is not None else YooKassaMCP(
            settings.yookassa_mcp_token, settings.mcp_timeout_seconds, settings.mcp_read_attempts
        )
        chat = None
        if settings.llm_api_key is not None:
            def redact(value: str) -> str:
                token = settings.yookassa_mcp_token
                return value.replace(token.get_secret_value(), "[redacted]") if token else value

            chat = OwnerChatCompletions(settings.llm_api_key, settings.llm_base_url, settings.llm_model, redact)
            exit_stack.push_async_callback(chat.close)
        if settings.stt_mode == "api":
            stt = ApiTranscriber(settings.stt_api_key, settings.stt_base_url, settings.stt_model or "whisper-1")
            exit_stack.push_async_callback(stt.close)
        else:
            stt = LocalWhisper(settings.stt_model or "large-v3-turbo", settings.stt_device, settings.stt_compute_type)
        bot = await exit_stack.enter_async_context(Bot(settings.telegram_bot_token.get_secret_value()))
        # Prove the bot is reachable before starting background work.
        profile = await bot.me()
        return_url = (settings.payment_return_url if settings.payment_return_url != "https://t.me/"
                      else f"https://t.me/{profile.username}")
        guard = RulesGuard(sessions, transport, return_url)
        business = await bootstrap(sessions, settings, catalog)
        orders = Orders(sessions, business.id, catalog, EstimateParser(chat))
        analytics = Analytics(sessions, business.id, catalog)
        qa = OwnerQA(analytics, OwnerMCP(sessions, business.id, guard),
                     OwnerAgent(chat) if chat is not None else None)
        runtime = Runtime(orders, Billing(orders, guard), stt, fake, owner_qa=qa)
        dp = Dispatcher(runtime=runtime)
        dp.message.filter(F.chat.type == "private", F.from_user)
        dp.callback_query.filter(F.message.chat.type == "private")
        dp.errors.register(errors)
        # Idle owner questions must reach this router before generic client text handlers.
        dp.include_router(owner_qa.router)
        dp.include_routers(client.router, master.router, owner.router)
        poller = Poller(sessions, guard, business.id, interval=settings.poll_seconds,
                        reminder_hours=settings.reminder_hours)
        tasks = [asyncio.create_task(poller.run()),
                 asyncio.create_task(Delivery(sessions, business.id, bot, fake=fake is not None).run())]
        if settings.owner_digest_enabled:
            digest = DigestSchedule(analytics, bot.send_message, settings.owner_digest_time)
            tasks.append(asyncio.create_task(digest.run()))
        try:
            await dp.start_polling(bot, close_bot_session=False, allowed_updates=dp.resolve_used_update_types())
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        asyncio.run(main())
    except Exception as exc:
        logger.error("startup_failed type=%s", type(exc).__name__)
        raise SystemExit(1) from None
