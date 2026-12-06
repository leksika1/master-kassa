import asyncio
import logging
import signal
from contextlib import contextmanager, suppress

from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.methods import GetUpdates
from aiogram.utils.backoff import Backoff, BackoffConfig

logger = logging.getLogger(__name__)


@contextmanager
def shutdown_signals(stopping):
    loop = asyncio.get_running_loop()
    callbacks = {}
    for signum in (signal.SIGTERM, signal.SIGINT):
        previous = signal.getsignal(signum)
        try:
            loop.add_signal_handler(signum, stopping.set)
        except NotImplementedError:
            signal.signal(signum, lambda *_: loop.call_soon_threadsafe(stopping.set))
        callbacks[signum] = previous
    try:
        yield
    finally:
        for signum, previous in callbacks.items():
            with suppress(NotImplementedError):
                loop.remove_signal_handler(signum)
            signal.signal(signum, previous)


async def poll_telegram(bot, dispatcher, guard, stopping):
    allowed_updates = dispatcher.resolve_used_update_types()
    backoff = Backoff(BackoffConfig(min_delay=1, max_delay=5, factor=1.3, jitter=0.1))
    profile = None
    offset = confirmed_offset = None
    while not stopping.is_set():
        try:
            if profile is None:
                async with asyncio.timeout(20):
                    profile = await bot.me()
                if guard.return_url == "https://t.me/":
                    guard.return_url = f"https://t.me/{profile.username}"
                if stopping.is_set():
                    break
            updates = await bot(
                GetUpdates(offset=offset, timeout=10, allowed_updates=allowed_updates),
                request_timeout=20,
            )
        except (TelegramNetworkError, TelegramRetryAfter, TelegramServerError, TimeoutError) as exc:
            logger.warning("telegram_poll_retry type=%s", type(exc).__name__)
            delay = max(next(backoff), getattr(exc, "retry_after", 0))
            with suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), timeout=delay)
            continue

        confirmed_offset = offset
        backoff.reset()
        for update in updates:
            if stopping.is_set():
                break
            await dispatcher.feed_update(bot, update)
            offset = update.update_id + 1

    if offset != confirmed_offset:
        # Telegram acknowledges only updates below the supplied offset.
        try:
            await bot(GetUpdates(offset=offset, timeout=0, limit=1, allowed_updates=allowed_updates),
                      request_timeout=5)
        except (TelegramNetworkError, TelegramRetryAfter, TelegramServerError) as exc:
            logger.warning("telegram_shutdown_ack_failed type=%s", type(exc).__name__)
