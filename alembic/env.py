import asyncio

from alembic import context

from master_kassa.config import Settings
from master_kassa.db.models import Base
from master_kassa.db.session import connect


def offline():
    context.configure(url=Settings().database_connection_url, target_metadata=Base.metadata, literal_binds=True,
                      dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def migrate(connection):
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def online():
    engine, _ = connect(Settings().database_connection_url)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
            if connection.in_transaction():
                await connection.commit()
    finally:
        await engine.dispose()


if context.is_offline_mode():
    offline()
elif (connection := context.config.attributes.get("connection")) is not None:
    migrate(connection)
else:
    asyncio.run(online())
