import asyncio
import os
import shutil
import socket
import subprocess
import tempfile
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]
WINDOWS_BIN = Path("C:/Program Files/PostgreSQL/17/bin")


def executable(name):
    suffix = ".exe" if os.name == "nt" else ""
    windows_path = WINDOWS_BIN / f"{name}{suffix}"
    return str(windows_path) if windows_path.is_file() else shutil.which(name)


async def connect(url):
    dsn = make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    return await asyncpg.connect(dsn, timeout=3)


def run(command, folder, **kwargs):
    # Output goes to a file, not a pipe: on Windows the server started by
    # "pg_ctl start" inherits pipe handles and run() would never see EOF.
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as output:
        result = subprocess.run(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.STDOUT, timeout=45, **kwargs)
        output.seek(0)
        return subprocess.CompletedProcess(result.args, result.returncode, output.read(), "")


async def ready(url, process):
    async with asyncio.timeout(10):
        while process is None or process.poll() is None:
            try:
                conn = await connect(url)
            except (OSError, asyncpg.CannotConnectNowError):
                await asyncio.sleep(0.05)
            else:
                await conn.close()
                return
    raise RuntimeError("Local PostgreSQL exited during startup")


@asynccontextmanager
async def local_cluster(folder):
    initdb, pg_ctl, postgres = (executable(name) for name in ("initdb", "pg_ctl", "postgres"))
    if not all((initdb, pg_ctl, postgres)):
        pytest.skip("Set E2E_DATABASE_URL or install PostgreSQL with initdb and pg_ctl for black-box E2E tests")
    initialized = await asyncio.to_thread(
        run, [initdb, "-D", ".", "-U", "e2e", "-A", "trust", "--locale=C", "--encoding=UTF8", "--no-sync"], folder,
    )
    assert initialized.returncode == 0, initialized.stdout + initialized.stderr
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        _, port = listener.getsockname()
    options = ["-h", "127.0.0.1", "-p", str(port), "-c", "fsync=off"]
    start = await asyncio.to_thread(
        run, [pg_ctl, "-D", ".", "-l", "server.log", "-o", " ".join(options), "-w", "start"], folder,
    )
    process = None
    log = folder / "server.log"
    if start.returncode:
        if os.name != "nt" or "restricted token" not in start.stdout:
            pytest.fail(f"pg_ctl failed: {start.stdout}{start.stderr}\n{log.read_text(errors='replace') if log.exists() else ''}")
        # Restricted Windows accounts can launch postgres directly even when pg_ctl cannot create a token.
        with log.open("ab") as output:
            process = subprocess.Popen([postgres, "-D", ".", *options], cwd=folder,
                                       stdout=output, stderr=subprocess.STDOUT)
    url = f"postgresql+asyncpg://e2e@127.0.0.1:{port}/postgres"
    try:
        await ready(url, process)
        yield url
    finally:
        stopped = await asyncio.to_thread(run, [pg_ctl, "-D", ".", "-m", "fast", "-w", "stop"], folder)
        if process is not None:
            if stopped.returncode and process.poll() is None:
                process.terminate()
            await asyncio.to_thread(process.wait, 10)
        else:
            assert stopped.returncode == 0, stopped.stdout + stopped.stderr


@asynccontextmanager
async def database(admin_url, *, template=None):
    name = f"mk_e2e_{uuid4().hex}"
    admin = await connect(admin_url)
    suffix = f' TEMPLATE "{template}"' if template is not None else ""
    try:
        await admin.execute(f'CREATE DATABASE "{name}"{suffix}')
        url = make_url(admin_url).set(drivername="postgresql+asyncpg", database=name)
        try:
            yield url.render_as_string(hide_password=False), name
        finally:
            await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    finally:
        await admin.close()


async def migrate(url, folder, env):
    result = await asyncio.to_thread(
        run, [sys.executable, "-m", "alembic", "-c", str(ROOT / "alembic.ini"), "upgrade", "head"],
        folder, env={**env, "DATABASE_URL": url},
    )
    assert result.returncode == 0, result.stdout + result.stderr
