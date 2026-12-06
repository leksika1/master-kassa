import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Generic, TypeVar

from aiohttp import web

T = TypeVar("T")
WAIT = 20
MASTER, CLIENT, OWNER, OTHER = 10101, 20202, 30303, 40404


class Journal(Generic[T]):
    def __init__(self):
        self.entries: list[T] = []
        self.changed = asyncio.Event()

    def append(self, value: T) -> None:
        self.entries.append(value)
        self.changed.set()
        self.changed = asyncio.Event()

    async def wait(self, predicate: Callable[[T], bool], *, after=0, timeout=WAIT, label="event") -> T:
        try:
            async with asyncio.timeout(timeout):
                while True:
                    changed = self.changed
                    for entry in self.entries[after:]:
                        if predicate(entry):
                            return entry
                    after = len(self.entries)
                    await changed.wait()
        except TimeoutError:
            raise AssertionError(f"Timed out waiting for {label}") from None


@asynccontextmanager
async def serve_http(app: web.Application):
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        _, port = runner.addresses[0]
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()
