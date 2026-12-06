import asyncio
from contextlib import asynccontextmanager

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

Sessions = async_sessionmaker[AsyncSession]

# One Telegram consumer and worker group per Master Kassa database.
RUNTIME_LOCK_KEY = 0x4D41535445524B41


@asynccontextmanager
async def runtime_lock(engine: AsyncEngine):
    if engine.dialect.name != "postgresql":
        yield None
        return

    async with engine.connect() as connection:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        try:
            acquired = await connection.scalar(text(
                "SELECT pg_try_advisory_lock(CAST(:key AS bigint))"
            ), {"key": RUNTIME_LOCK_KEY})
            if not acquired:
                raise SystemExit("Бот уже запущен для этой базы PostgreSQL.")
            yield connection
        finally:
            # The session owns the lock. Discard it before returning to the pool.
            await connection.invalidate()


async def watch_runtime_lock(connection):
    while True:
        # On disconnect, SQLAlchemy cannot reconnect this active logical transaction.
        async with asyncio.timeout(5):
            await connection.execute(text("SELECT 1"))
        await asyncio.sleep(2)


def connect(url: str) -> tuple[AsyncEngine, Sessions]:
    engine = create_async_engine(url, pool_pre_ping=True)
    if engine.url.get_backend_name() == "sqlite":
        @event.listens_for(engine.sync_engine, "connect")
        def configure_sqlite(connection, _record):
            connection.isolation_level = None
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=10000")
            cursor.close()

        @event.listens_for(engine.sync_engine, "begin")
        def serialize_demo_transactions(connection):
            connection.exec_driver_sql("BEGIN IMMEDIATE")

    return engine, async_sessionmaker(engine, expire_on_commit=False)
