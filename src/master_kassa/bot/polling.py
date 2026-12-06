import asyncio
import logging
import signal
from contextlib import contextmanager, suppress

from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.methods import GetUpdates
from aiogram.utils.backoff import Backoff, BackoffConfig
from sqlalchemy import delete, select

from master_kassa.db.models import HandledTelegramUpdate

logger = logging.getLogger(__name__)
MAX_ACTIVE_CHATS = 8
PENDING_POLL_INTERVAL = 0.2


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


def _chat_id(update):
    if update.message is not None:
        return update.message.chat.id
    if callback := update.callback_query:
        return callback.message.chat.id if callback.message else callback.from_user.id
    return None


class PendingUpdates:
    def __init__(self, bot, dispatcher, sessions):
        self.bot, self.dispatcher, self.sessions = bot, dispatcher, sessions
        self.updates = {}
        self.running = {}
        self.completed = set()

    async def receive(self, updates, acknowledged_offset):
        new = {update.update_id: (_chat_id(update), update)
               for update in updates if update.update_id not in self.updates}
        if self.sessions is not None and (new or acknowledged_offset is not None):
            update_id = HandledTelegramUpdate.update_id
            for_bot = HandledTelegramUpdate.bot_id == self.bot.id
            async with self.sessions.begin() as session:
                if acknowledged_offset is not None:
                    await session.execute(delete(HandledTelegramUpdate).where(for_bot, update_id < acknowledged_offset))
                if new:
                    self.completed.update(await session.scalars(select(update_id).where(for_bot, update_id.in_(new))))
        self.updates.update(new)

    async def _handle(self, update):
        await self.dispatcher.feed_update(self.bot, update)
        if self.sessions is not None:
            async with self.sessions.begin() as session:
                session.add(HandledTelegramUpdate(bot_id=self.bot.id, update_id=update.update_id))

    def start(self):
        busy = {self.updates[update_id][0] for update_id in self.running}
        for update_id, (chat_id, update) in self.updates.items():
            if len(self.running) >= MAX_ACTIVE_CHATS:
                break
            if chat_id not in busy and update_id not in self.completed:
                self.running[update_id] = asyncio.create_task(self._handle(update))
                busy.add(chat_id)

    def advance(self, offset):
        for update_id, task in tuple(self.running.items()):
            if task.done():
                task.result()
                self.completed.add(update_id)
                del self.running[update_id]

        # Telegram can omit update IDs, so advance through the received order.
        while self.updates:
            first = next(iter(self.updates))
            if first not in self.completed:
                break
            del self.updates[first]
            self.completed.remove(first)
            offset = first + 1
        return offset


async def _get_updates(bot, method, shutdown):
    request = asyncio.create_task(bot(method, request_timeout=20))
    try:
        finished, _ = await asyncio.wait((request, shutdown), return_when=asyncio.FIRST_COMPLETED)
        return request.result() if request in finished else None
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


async def poll_telegram(bot, dispatcher, guard, stopping, *, sessions=None):
    allowed_updates = dispatcher.resolve_used_update_types()
    backoff = Backoff(BackoffConfig(min_delay=1, max_delay=5, factor=1.3, jitter=0.1))
    profile = None
    offset = confirmed_offset = None
    pending = PendingUpdates(bot, dispatcher, sessions)
    shutdown = asyncio.create_task(stopping.wait())
    try:
        while not stopping.is_set():
            offset = pending.advance(offset)
            pending.start()
            if pending.running and offset == confirmed_offset:
                # Requests at the same offset can immediately return the same unfinished prefix.
                ready, _ = await asyncio.wait((shutdown, *pending.running.values()), timeout=PENDING_POLL_INTERVAL,
                                              return_when=asyncio.FIRST_COMPLETED)
                if ready:
                    continue
            try:
                if profile is None:
                    async with asyncio.timeout(20):
                        profile = await bot.me()
                    if guard.return_url == "https://t.me/":
                        guard.return_url = f"https://t.me/{profile.username}"
                    if stopping.is_set():
                        break
                updates = await _get_updates(
                    bot, GetUpdates(offset=offset, timeout=0 if pending.updates else 10,
                                    allowed_updates=allowed_updates), shutdown,
                )
            except (TelegramNetworkError, TelegramRetryAfter, TelegramServerError, TimeoutError) as exc:
                logger.warning("telegram_poll_retry type=%s", type(exc).__name__)
                delay = max(next(backoff), getattr(exc, "retry_after", 0))
                await asyncio.wait((shutdown,), timeout=delay)
                continue
            if updates is None:
                break
            backoff.reset()
            await pending.receive(updates, offset if offset != confirmed_offset else None)
            confirmed_offset = offset

        await asyncio.gather(*pending.running.values())
        offset = pending.advance(offset)
        if offset != confirmed_offset:
            try:
                await bot(GetUpdates(offset=offset, timeout=0, limit=1, allowed_updates=allowed_updates),
                          request_timeout=5)
                await pending.receive((), offset)
            except (TelegramNetworkError, TelegramRetryAfter, TelegramServerError, TimeoutError) as exc:
                logger.warning("telegram_shutdown_ack_failed type=%s", type(exc).__name__)
    finally:
        tasks = (shutdown, *pending.running.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
