import asyncio
import logging
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass

from aiogram import Bot, Dispatcher, F
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import ErrorEvent, Message
from pydantic import ValidationError

from master_kassa.codifier import load_catalog
from master_kassa.config import Settings
from master_kassa.db.session import connect, runtime_lock, watch_runtime_lock
from master_kassa.llm.client import ChatCompletions
from master_kassa.llm.investigation import Investigation
from master_kassa.llm.owner_agent import OwnerChatAdapter
from master_kassa.llm.parser import EstimateParseError, EstimateParser
from master_kassa.mcp.arguments import ToolArguments
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.mcp.real import YooKassaMCP
from master_kassa.rules.errors import GuardViolation
from master_kassa.services.analytics import Analytics
from master_kassa.services.billing import Billing
from master_kassa.services.claims import Claims
from master_kassa.services.extra_work_payments import ExtraWorkGuard, ExtraWorkPoller
from master_kassa.services.orders import FlowError, Orders, bootstrap
from master_kassa.services.refunds import Refunds
from master_kassa.services.request_limits import RequestLimitError
from master_kassa.stt import ApiTranscriber, LocalWhisper, SpeechToText, TranscriptionError
from master_kassa.workers.poller import Poller

from . import claims, client, extra_work, master, owner, owner_qa
from .notifications import Delivery
from .polling import poll_telegram, shutdown_signals
from .session import ProxiedTelegramSession, TelegramSession

logger = logging.getLogger(__name__)


@dataclass
class Runtime:
    orders: Orders
    billing: Billing
    stt: SpeechToText
    fake: FakeYooKassaMCP | None
    poller: Poller | None = None
    claims: Claims | None = None
    delivery: Delivery | None = None


async def errors(event: ErrorEvent):
    exc, update = event.exception, event.update
    callback = update.callback_query
    message = update.message or (callback.message if callback else None)
    if isinstance(exc, (FlowError, GuardViolation, TranscriptionError, EstimateParseError, RequestLimitError)):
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


def build_dispatcher(runtime: Runtime, chat) -> Dispatcher:
    dp = Dispatcher(runtime=runtime)
    dp.message.filter(F.chat.type == "private", F.from_user)
    dp.callback_query.filter(F.message.chat.type == "private")
    dp.errors.register(errors)
    # Core forms have priority. Extra work accepts its own states and targeted replies.
    # Claims handle their own states and new complaints from clients outside other dialogs.
    dp.include_routers(client.build_router(), master.build_router(), owner.build_router())
    extra_work.register_extra_work(dp, runtime.billing, chat)
    claims.register_claims(dp)
    orders = runtime.orders
    analytics = Analytics(orders.sessions, orders.business_id, orders.catalog)
    owner_qa.register_owner_qa(dp, analytics, runtime.billing.guard,
                              OwnerChatAdapter(chat) if chat is not None else None, expensive=orders.expensive)
    # Last resort: a master's voice note without a pressed button goes to the latest active order.
    extra_work.register_unprompted_voice(dp)
    return dp


async def build_runtime(settings, sessions, catalog, transport, chat, stt, bot, *, return_url=None):
    guard = ExtraWorkGuard(
        sessions, transport, return_url or settings.payment_return_url,
        tool_arguments=ToolArguments(settings.mcp_tools_schema),
    )
    business = await bootstrap(sessions, settings, catalog)
    orders = Orders(sessions, business.id, catalog, EstimateParser(chat))
    fake = transport if isinstance(transport, FakeYooKassaMCP) else None
    runtime = Runtime(orders, Billing(orders, guard), stt, fake,
                      claims=Claims(orders, Refunds(guard), Investigation(chat)))
    dp = build_dispatcher(runtime, chat)
    runtime.poller = ExtraWorkPoller(dp["extra"], business.id, claims=runtime.claims, interval=settings.poll_seconds,
                                     reminder_hours=settings.reminder_hours)
    delivery = Delivery(sessions, business.id, bot, fake=fake is not None)
    runtime.delivery = delivery
    return runtime, dp, delivery


def start_runtime_tasks(settings, runtime, dispatcher, delivery):
    tasks = [asyncio.create_task(runtime.poller.run()), asyncio.create_task(delivery.run())]
    digest_task = owner_qa.start_owner_digest(settings, dispatcher["owner_qa"].analytics, delivery.bot)
    if digest_task is not None:
        tasks.append(digest_task)
    return tasks


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_context=False, include_url=False):
            if error["loc"] in {("telegram_proxy",), ("llm_proxy",), ("owner_tg_ids",), ("mcp_mode",),
                                ("production",), ("reminder_hours",)}:
                raise SystemExit(f"{error['loc'][0].upper()}: {error['msg']}") from None
            if not error["loc"]:
                raise SystemExit(error["msg"]) from None
        raise


def build_bot(settings: Settings) -> Bot:
    session = ProxiedTelegramSession(settings.telegram_proxy) if settings.telegram_proxy else TelegramSession()
    if settings.telegram_api_base:
        session.api = TelegramAPIServer.from_base(settings.telegram_api_base)
    return Bot(settings.telegram_bot_token.get_secret_value(), session=session)


async def main():
    settings = load_settings()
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
    engine, sessions = connect(settings.database_connection_url)
    stopping = asyncio.Event()
    async with AsyncExitStack() as exit_stack:
        exit_stack.enter_context(shutdown_signals(stopping))
        exit_stack.push_async_callback(engine.dispose)
        if settings.production and engine.dialect.name != "postgresql":
            raise SystemExit("Для production требуется PostgreSQL.")
        lock_connection = await exit_stack.enter_async_context(runtime_lock(engine))
        transport = (FakeYooKassaMCP() if settings.mcp_mode == "fake" else YooKassaMCP(
            settings.yookassa_mcp_token, settings.mcp_timeout_seconds, settings.mcp_read_attempts,
            endpoint=settings.mcp_url,
        ))
        chat = None
        if settings.llm_api_key is not None:
            def redact(value: str) -> str:
                token = settings.yookassa_mcp_token
                return value.replace(token.get_secret_value(), "[redacted]") if token else value

            chat = ChatCompletions(
                settings.llm_api_key, settings.llm_base_url, settings.llm_model, redact, proxy=settings.llm_proxy,
            )
            exit_stack.push_async_callback(chat.close)
        if settings.stt_mode == "api":
            stt = ApiTranscriber(
                settings.stt_api_key, settings.stt_base_url, settings.stt_model or "whisper-1",
                proxy=settings.llm_proxy,
            )
            exit_stack.push_async_callback(stt.close)
        else:
            stt = LocalWhisper(
                settings.stt_model or "large-v3-turbo", settings.stt_device, settings.stt_compute_type,
                cpu_threads=settings.stt_cpu_threads, timeout_seconds=settings.stt_timeout_seconds,
            )
        bot = await exit_stack.enter_async_context(build_bot(settings))
        runtime, dp, delivery = await build_runtime(
            settings, sessions, catalog, transport, chat, stt, bot,
        )
        if stopping.is_set():
            return
        await dp.emit_startup(bot=bot)
        exit_stack.push_async_callback(dp.emit_shutdown, bot=bot)
        tasks = start_runtime_tasks(settings, runtime, dp, delivery)
        warmup = asyncio.create_task(stt.warm_up()) if isinstance(stt, LocalWhisper) else None
        polling = asyncio.create_task(poll_telegram(bot, dp, runtime.billing.guard, stopping, sessions=sessions))
        tasks.append(polling)
        try:
            if lock_connection is not None:
                tasks.append(asyncio.create_task(watch_runtime_lock(lock_connection)))
            finished, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                task.result()
            if polling not in finished:
                raise RuntimeError("A background task stopped unexpectedly")
        finally:
            if warmup is not None:
                tasks.append(warmup)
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
