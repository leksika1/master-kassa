import os
import socket
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

ROOT = Path(__file__).resolve().parents[2]
POSTGRES_BIN = Path("C:/Program Files/PostgreSQL/17/bin")


def postgres_command(executable, *args, cwd):
    # Output goes to a file, not a pipe: on Windows the server started by
    # "pg_ctl start" inherits pipe handles and run() would never see EOF.
    with (cwd / "command.log").open("w+", encoding="utf-8", errors="replace") as output:
        result = subprocess.run(
            [str(executable), *args], cwd=cwd, stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.STDOUT, timeout=45,
        )
        output.seek(0)
        if result.returncode:
            raise subprocess.CalledProcessError(result.returncode, result.args, stderr=output.read())


@pytest.fixture(scope="session")
def postgres_url(tmp_path_factory):
    if configured := os.getenv("TEST_DATABASE_URL"):
        url = make_url(configured)
        if url.get_backend_name() != "postgresql":
            pytest.fail("TEST_DATABASE_URL must point to PostgreSQL")
        yield url.set(drivername="postgresql+asyncpg")
        return

    initdb, pg_ctl = (POSTGRES_BIN / name for name in ("initdb.exe", "pg_ctl.exe"))
    if not initdb.is_file() or not pg_ctl.is_file():
        pytest.skip("Set TEST_DATABASE_URL or install PostgreSQL 17 for the local test cluster")

    cluster = tmp_path_factory.mktemp("postgres")
    (cluster / "data").mkdir()
    user = "test_runner"
    try:
        try:
            postgres_command(initdb, "-D", "data", "-U", user, "-A", "trust", "--no-locale",
                             "--encoding=UTF8", cwd=cluster)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            postgres_command(pg_ctl, "-D", "data", "-l", "postgres.log", "-w", "-t", "15",
                             "-o", f"-h 127.0.0.1 -p {port}", "start", cwd=cluster)
        except (OSError, subprocess.SubprocessError) as exc:
            detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
            pytest.skip(f"Local PostgreSQL test cluster could not start ({detail or exc}). Set TEST_DATABASE_URL.")
        yield URL.create("postgresql+asyncpg", username=user, host="127.0.0.1", port=port, database="postgres")
    finally:
        if (cluster / "data" / "postmaster.pid").exists():
            postgres_command(pg_ctl, "-D", "data", "-w", "-t", "15", "stop", "-m", "fast", cwd=cluster)


@pytest.fixture
async def postgres_sessions(postgres_url):
    # CI also uses this database for its migration check on the default schema.
    schema = f"test_money_{uuid4().hex}"
    engine = create_async_engine(
        postgres_url, pool_pre_ping=True, pool_size=20,
        connect_args={"server_settings": {"search_path": schema}},
    )

    def migrate(connection):
        config = Config(str(ROOT / "alembic.ini"))
        config.attributes["connection"] = connection
        command.upgrade(config, "head")

    try:
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(migrate)
        try:
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            async with engine.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
    finally:
        await engine.dispose()
