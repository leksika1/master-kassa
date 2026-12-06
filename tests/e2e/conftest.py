import asyncio
import json
import os
import shlex
import subprocess
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio

from .mcp_server import MCP, serve_mcp
from .openai_server import OpenAI
from .postgres import ROOT, database, local_cluster, migrate
from .support import MASTER, OWNER, serve_http
from .telegram import Telegram

TG_TOKEN = "123456789:TelegramFixtureCredential_XYZ"
MCP_TOKEN = "mcp-fixture-credential-fd127"
LLM_KEY = "llm-fixture-credential-87da1"
STT_KEY = "stt-fixture-credential-e6c54"
PROXY_USER = "proxy-fixture-user-abe12"
PROXY_PASSWORD = "proxy-fixture-password-ec421"
SECRETS = (TG_TOKEN, TG_TOKEN.partition(":")[2], MCP_TOKEN, LLM_KEY, STT_KEY, PROXY_USER, PROXY_PASSWORD)
OS_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
          "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"}


def process_env():
    # Keep the parent runtime, but do not pass real provider keys, proxies or database settings.
    inherited = {key: value for key, value in os.environ.items()
                 if key.upper() in OS_ENV or key.startswith(("COVERAGE_", "COV_CORE_"))}
    return {**inherited, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}


def bot_command():
    command = os.environ.get("E2E_BOT_CMD")
    if not command:
        return [sys.executable, "-m", "master_kassa.bot"]
    if command.lstrip().startswith("["):
        args = json.loads(command)
        assert isinstance(args, list) and args and all(isinstance(arg, str) and arg for arg in args)
        return args
    if os.name != "nt":
        return shlex.split(command)
    # Windows CreateProcess parses its own quoting rules.
    return command


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def postgres_template(tmp_path_factory):
    folder = tmp_path_factory.mktemp("postgres")
    async with AsyncExitStack() as stack:
        admin_url = os.environ.get("E2E_DATABASE_URL")
        if admin_url is None:
            admin_url = await stack.enter_async_context(local_cluster(folder))
        url, template = await stack.enter_async_context(database(admin_url))
        await migrate(url, folder, process_env())
        yield admin_url, template


@pytest.fixture
async def database_url(postgres_template):
    admin_url, template = postgres_template
    async with database(admin_url, template=template) as (url, _):
        yield url


@dataclass
class Scenario:
    tg: Telegram
    mcp: MCP
    llm: OpenAI
    folder: Path
    env: dict
    process: subprocess.Popen | None = None
    executions: int = 0

    @property
    def log_file(self):
        return self.folder / f"bot-{self.executions}.log"

    @property
    def llm_proxy_url(self):
        address = self.env["LLM_BASE_URL"].removesuffix("/v1").removeprefix("http://")
        return f"http://{PROXY_USER}:{PROXY_PASSWORD}@{address}"

    def logs(self):
        return self.log_file.read_text(encoding="utf-8", errors="replace")

    def assert_clean_logs(self):
        logs = self.logs()
        assert not any(secret in logs for secret in (*SECRETS, self.llm.proxy_auth)), "Bot logs leaked a credential"
        assert "Traceback (most recent call last)" not in logs, logs

    async def start(self, **overrides):
        assert self.process is None
        self.executions += 1
        env = {**self.env, **overrides}
        if os.name == "nt" and not os.environ.get("E2E_BOT_CMD"):
            site = Path(__file__).parent / "windows"
            env["PYTHONPATH"] = os.pathsep.join((str(site), env["PYTHONPATH"]))
            env["E2E_WINDOWS_STOP_STDIN"] = "1"
        mark = len(self.tg.calls.entries)
        with self.log_file.open("wb") as output:
            self.process = subprocess.Popen(bot_command(), cwd=self.folder, env=env, stdin=subprocess.PIPE,
                                            stdout=output, stderr=subprocess.STDOUT)
        try:
            await self.tg.calls.wait(lambda call: call.method == "getUpdates", after=mark, label="bot startup polling")
        except AssertionError:
            self.assert_clean_logs()
            raise AssertionError(f"Bot did not start polling. Exit: {self.process.poll()}\n{self.logs()}") from None

    async def stop(self, *, crash=False):
        if self.process is None:
            return
        process, self.process = self.process, None
        alive = process.poll() is None
        try:
            if alive:
                if crash:
                    process.kill()
                elif os.name == "nt" and not os.environ.get("E2E_BOT_CMD"):
                    process.stdin.write(b"stop\n")
                    process.stdin.flush()
                else:
                    process.terminate()
            try:
                await asyncio.to_thread(process.wait, 8)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait, 5)
                pytest.fail("Bot subprocess did not stop within eight seconds")
        finally:
            process.stdin.close()
        self.assert_clean_logs()
        assert alive, f"Bot subprocess exited before teardown with code {process.returncode}\n{self.logs()}"

    async def restart(self, *, crash=False, **overrides):
        await self.stop(crash=crash)
        await self.start(**overrides)


@pytest.fixture
async def harness(tmp_path, database_url):
    tg, mcp = Telegram(TG_TOKEN), MCP(MCP_TOKEN)
    llm = OpenAI(LLM_KEY, STT_KEY, PROXY_USER, PROXY_PASSWORD)
    async with AsyncExitStack() as stack:
        telegram_url = await stack.enter_async_context(serve_http(tg.app))
        mcp_url = await stack.enter_async_context(serve_mcp(mcp))
        llm_url = await stack.enter_async_context(serve_http(llm.app))
        env = {
            **process_env(), "DATABASE_URL": database_url,
            "CODIFIER_PATH": str(ROOT / "codifiers/auto_service.yaml"), "BUSINESS_KEY": "e2e",
            "TELEGRAM_API_BASE": telegram_url, "TELEGRAM_BOT_TOKEN": TG_TOKEN,
            "MASTER_TG_IDS": str(MASTER), "OWNER_TG_IDS": str(OWNER),
            "MCP_MODE": "real", "MCP_URL": mcp_url, "YOOKASSA_MCP_TOKEN": MCP_TOKEN,
            "MCP_TIMEOUT_SECONDS": "2", "MCP_READ_ATTEMPTS": "1",
            "LLM_BASE_URL": llm_url + "/v1", "LLM_API_KEY": LLM_KEY, "LLM_MODEL": "e2e-chat",
            "STT_MODE": "api", "STT_BASE_URL": llm_url + "/v1", "STT_API_KEY": STT_KEY,
            "STT_MODEL": "e2e-audio", "POLL_SECONDS": "0.2", "QUIET_HOURS": "00:00-00:00",
        }
        scenario = Scenario(tg, mcp, llm, tmp_path, env)
        try:
            yield scenario
        finally:
            await scenario.stop()
            assert not any(secret in json.dumps(llm.prompts.entries, ensure_ascii=False) for secret in SECRETS), (
                "An LLM prompt contained a credential"
            )
            assert not (tg.errors or mcp.errors or llm.errors), (tg.errors, mcp.errors, llm.errors)
            assert not llm.scripts and not llm.transcripts, "A scripted OpenAI response was not exercised"
            assert not tg.faults and not mcp.drop_next and not mcp.before_execution, "A transport fault was not exercised"


@pytest.fixture
async def bot(harness):
    await harness.start()
    return harness
