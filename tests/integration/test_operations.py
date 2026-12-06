import asyncio
import os
import re
import signal
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetMe, GetUpdates
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from alembic import command
from alembic.config import Config
from aiohttp_socks import ProxyConnectionError
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from master_kassa.bot import __main__ as bot_app
from master_kassa.bot import polling as telegram_polling
from master_kassa.config import Settings
from master_kassa.db.session import connect
from master_kassa.rules.guard import RulesGuard

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("mode, token", [(None, "test"), ("", "test"), ("fake", "test"), ("real", ""), ("real", " ")])
def test_production_rejects_unsafe_mcp_settings(monkeypatch, mode, token):
    monkeypatch.setenv("PRODUCTION", "true")
    monkeypatch.setenv("YOOKASSA_MCP_TOKEN", token)
    monkeypatch.delenv("MCP_MODE", raising=False)
    if mode is not None:
        monkeypatch.setenv("MCP_MODE", mode)
    with pytest.raises(ValidationError, match="MCP_MODE|YOOKASSA_MCP_TOKEN"):
        Settings(_env_file=None)


def test_production_accepts_real_mcp_settings():
    settings = Settings(_env_file=None, production=True, mcp_mode="real", yookassa_mcp_token="test", owner_tg_ids="303")
    assert settings.production and settings.mcp_mode == "real"


async def test_sigterm_drains_update_before_acknowledging_it(monkeypatch):
    bot = Bot("999:test")
    dispatcher = Dispatcher()
    stopping = asyncio.Event()
    entered, finish = asyncio.Event(), asyncio.Event()
    received = []
    requests = []
    queued = [Update(update_id=1000), Update(update_id=1001)]

    async def telegram(bot, method, timeout=None):
        if isinstance(method, GetMe):
            return User(id=999, is_bot=True, first_name="Test", username="test_bot")
        assert isinstance(method, GetUpdates)
        requests.append(method.offset)
        queued[:] = [update for update in queued if method.offset is None or update.update_id >= method.offset]
        return queued[:method.limit]

    async def handler(bot, update):
        entered.set()
        await finish.wait()
        received.append(update.update_id)

    monkeypatch.setattr(bot.session, "make_request", telegram)
    monkeypatch.setattr(dispatcher, "feed_update", handler)
    guard = RulesGuard(None, None)
    with bot_app.shutdown_signals(stopping):
        async with bot:
            polling = asyncio.create_task(bot_app.poll_telegram(bot, dispatcher, guard, stopping))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                signal.raise_signal(signal.SIGTERM)
                await asyncio.wait_for(stopping.wait(), 1)
                assert received == []
                assert requests == [None]
                assert not polling.done()
            finally:
                finish.set()
                stopping.set()
                await asyncio.wait_for(polling, 2)
    assert guard.return_url == "https://t.me/test_bot"
    assert received == [1000]
    assert requests == [None, 1001]
    assert [update.update_id for update in queued] == [1001]


async def test_shutdown_leaves_queued_updates_and_does_not_ack_past_them(monkeypatch):
    bot = Bot("999:test")
    dispatcher = Dispatcher()
    stopping = asyncio.Event()
    started = asyncio.Queue()
    first_done, second_done = asyncio.Event(), asyncio.Event()
    actor = User(id=10, is_bot=False, first_name="Test")

    def message(chat_id):
        return Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=chat_id, type="private"), from_user=actor)

    queued = [
        Update(update_id=1000, message=message(10)),
        Update(update_id=1002, callback_query=CallbackQuery(
            id="callback", chat_instance="10", from_user=actor, message=message(10),
        )),
        Update(update_id=1003, message=message(20)),
        Update(update_id=1004, message=message(30)),
    ]
    offsets = []

    async def telegram(bot, method, timeout=None):
        if isinstance(method, GetMe):
            return User(id=999, is_bot=True, first_name="Test", username="test_bot")
        offsets.append(method.offset)
        return [update for update in queued if method.offset is None or update.update_id >= method.offset]

    async def handler(bot, update):
        started.put_nowait(update.update_id)
        gate = {1000: first_done, 1003: second_done}.get(update.update_id)
        if gate is not None:
            await gate.wait()

    monkeypatch.setattr(bot.session, "make_request", telegram)
    monkeypatch.setattr(dispatcher, "feed_update", handler)
    monkeypatch.setattr(telegram_polling, "MAX_ACTIVE_CHATS", 2)
    async with bot:
        polling = asyncio.create_task(telegram_polling.poll_telegram(bot, dispatcher, RulesGuard(None, None), stopping))
        try:
            assert [await asyncio.wait_for(started.get(), 2) for _ in range(2)] == [1000, 1003]
            assert started.empty()
            second_done.set()
            assert await asyncio.wait_for(started.get(), 2) == 1004
            assert all(offset is None for offset in offsets)
        finally:
            stopping.set()
            first_done.set()
            second_done.set()
            await asyncio.wait_for(polling, 2)
    assert started.empty()
    assert offsets[-1] == 1001


async def test_getme_failure_does_not_prevent_financial_polling(monkeypatch, core_catalog):
    stopping = asyncio.Event()
    telegram_called = asyncio.Event()
    finance = asyncio.Event()
    warmed = asyncio.Event()
    bot = Bot("999:test")
    settings = Settings(_env_file=None, database_url="sqlite+aiosqlite://",
                        master_tg_ids=[1], telegram_bot_token="999:test", mcp_mode="fake")

    async def offline(bot, method, timeout=None):
        assert isinstance(method, GetMe)
        telegram_called.set()
        raise TelegramNetworkError(method=method, message="offline")

    async def financial_polling():
        await telegram_called.wait()
        finance.set()
        await asyncio.Future()

    async def warm_up(stt):
        warmed.set()

    @contextmanager
    def capture_shutdown(stop_event):
        async def forward_stop():
            await stopping.wait()
            stop_event.set()

        task = asyncio.create_task(forward_stop())
        try:
            yield
        finally:
            task.cancel()

    async def build_runtime(settings, sessions, catalog, transport, chat, stt, bot):
        return SimpleNamespace(billing=SimpleNamespace(guard=RulesGuard(None, None))), Dispatcher(), None

    monkeypatch.setattr(bot.session, "make_request", offline)
    monkeypatch.setattr(bot_app, "load_settings", lambda: settings)
    monkeypatch.setattr(bot_app, "load_catalog", lambda path: core_catalog)
    monkeypatch.setattr(bot_app, "build_bot", lambda settings: bot)
    monkeypatch.setattr(bot_app, "build_runtime", build_runtime)
    monkeypatch.setattr(bot_app, "shutdown_signals", capture_shutdown)
    monkeypatch.setattr(bot_app, "start_runtime_tasks", lambda *args: [asyncio.create_task(financial_polling())])
    monkeypatch.setattr(bot_app.LocalWhisper, "warm_up", warm_up)
    main = asyncio.create_task(bot_app.main())
    try:
        await asyncio.wait_for(finance.wait(), 2)
        await asyncio.wait_for(warmed.wait(), 2)
        assert not main.done()
    finally:
        stopping.set()
        await asyncio.wait_for(main, 2)


async def test_proxy_startup_retries_getme_without_logging_secrets(monkeypatch, caplog):
    token = "999:placeholder-token"
    proxy_url = "socks5://test-user:test-password@telegram-proxy:1080"
    settings = Settings(_env_file=None, telegram_bot_token=token, telegram_proxy=proxy_url)
    stopping = asyncio.Event()
    requests = []

    async def telegram(self, bot, method, timeout=None):
        requests.append(type(method))
        if requests == [GetMe]:
            raise ProxyConnectionError(f"Cannot connect using {proxy_url} for {token}")
        if isinstance(method, GetMe):
            return User(id=999, is_bot=True, first_name="Test", username="test_bot")
        assert isinstance(method, GetUpdates)
        stopping.set()
        return []

    monkeypatch.setattr(AiohttpSession, "make_request", telegram)
    async with bot_app.build_bot(settings) as bot:
        await asyncio.wait_for(
            telegram_polling.poll_telegram(bot, Dispatcher(), RulesGuard(None, None), stopping), 5,
        )
    assert requests == [GetMe, GetMe, GetUpdates]
    assert "telegram_poll_retry type=TelegramNotSent" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    assert all(secret not in caplog.text for secret in (token, proxy_url, "test-user", "test-password"))


@pytest.fixture
async def postgres_url(monkeypatch):
    url = os.getenv("OPS_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("OPS_TEST_POSTGRES_URL is required for real PostgreSQL operations tests")
    database = f"master_kassa_ops_{uuid4().hex}"
    admin, _ = connect(url)
    try:
        async with admin.connect() as connection:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.execute(text(f"CREATE DATABASE {database}"))
        test_url = make_url(url).set(database=database).render_as_string(hide_password=False)
        monkeypatch.setenv("DATABASE_URL", test_url)
        yield test_url
    finally:
        async with admin.connect() as connection:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.execute(text(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)"))
        await admin.dispose()


async def test_second_instance_cannot_acquire_lock_until_first_exits(postgres_url):
    first, _ = connect(postgres_url)
    second, _ = connect(postgres_url)
    try:
        async with bot_app.runtime_lock(first):
            with pytest.raises(SystemExit, match="уже запущен"):
                async with bot_app.runtime_lock(second):
                    pytest.fail("Another instance started polling and background jobs")
        async with bot_app.runtime_lock(second):
            pass
    finally:
        await first.dispose()
        await second.dispose()


async def test_runtime_lock_detects_disconnected_session(postgres_url):
    engine, _ = connect(postgres_url)
    try:
        async with bot_app.runtime_lock(engine) as locked:
            pid = await locked.scalar(text("SELECT pg_backend_pid()"))
            async with engine.connect() as connection:
                assert await connection.scalar(text("SELECT pg_terminate_backend(:pid, 1000)"), {"pid": pid})
            with pytest.raises(DBAPIError):
                await asyncio.wait_for(bot_app.watch_runtime_lock(locked), 2)
        async with bot_app.runtime_lock(engine):
            pass
    finally:
        await engine.dispose()


async def test_downgrade_preserves_unverified_invoice_id(postgres_url):
    config = Config(str(ROOT / "alembic.ini"))
    previous = "20261205_owner_qa"
    await asyncio.to_thread(command.upgrade, config, previous)
    engine, _ = connect(postgres_url)
    try:
        async with engine.begin() as connection:
            # Populate the migration's legacy table shape without application-side defaults.
            await connection.exec_driver_sql("SET LOCAL session_replication_role = replica")
            await connection.exec_driver_sql("""
                INSERT INTO payment_ops
                    (id, work_order_id, purpose, approval_id, amount, status, idempotency_key,
                     receipt, created_at, invoice_id, master_approval_id, mode)
                VALUES (1, 1, 'final', 1, 10, 'unknown', 'test', '{}', now(), 'invoice-42', 1, 'invoice')
            """)
        await asyncio.to_thread(command.upgrade, config, "head")
        with pytest.raises(Exception, match="candidate_provider_id"):
            await asyncio.to_thread(command.downgrade, config, previous)
        async with engine.begin() as connection:
            row = (await connection.execute(text(
                "SELECT invoice_id, candidate_provider_id FROM payment_ops"
            ))).one()
            assert row == (None, "invoice-42")
            await connection.execute(text("UPDATE payment_ops SET candidate_provider_id = NULL"))
        await asyncio.to_thread(command.downgrade, config, previous)
        await asyncio.to_thread(command.upgrade, config, "head")
    finally:
        await engine.dispose()


def test_dokploy_compose_hardens_app_and_requires_production_mode():
    services = yaml.safe_load((ROOT / "compose.dokploy.yaml").read_text(encoding="utf-8"))["services"]
    bot = services["bot"]
    assert bot["environment"]["PRODUCTION"] == "true"
    assert bot["environment"]["MCP_MODE"].startswith("${MCP_MODE:?")
    assert bot["stop_grace_period"] == "2m"
    assert bot["volumes"] == ["whisper_models:/var/cache/master-kassa/huggingface"]
    for service in (bot, services["migrations"], services["xray-config"], services["telegram-proxy"]):
        assert service["read_only"]
        assert service["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in service["security_opt"]
        assert any(mount.startswith("/tmp:") for mount in service["tmpfs"])
    for service in (bot, services["migrations"], services["xray-config"]):
        assert service["build"] == "."


def test_dokploy_xray_sidecar_uses_a_private_config_volume_and_pinned_image():
    compose = yaml.safe_load((ROOT / "compose.dokploy.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    init, proxy = services["xray-config"], services["telegram-proxy"]
    xray_keys = ("XRAY_PROXY_URI", "XRAY_SUBSCRIPTION_URL", "XRAY_SERVERS", "XRAY_MAX_SERVERS")
    assert init["environment"] == {key: "${" + key + ":-}" for key in xray_keys}
    assert init["networks"] == ["xray_config_egress"]
    assert "xray_config_egress" in compose["networks"]
    assert all("xray_config_egress" not in service.get("networks", []) for name, service in services.items()
               if name != "xray-config")
    assert "env_file" not in init
    for app in ("bot", "migrations"):
        assert all(services[app]["environment"][key] == "" for key in xray_keys)
    assert "xray_config" in compose["volumes"]
    [writer_mount] = init["volumes"]
    volume, target = writer_mount.split(":")
    assert volume == "xray_config"
    assert init["command"] == ["python", "-m", "master_kassa.proxy.xray_config", "--out", f"{target}/config.json"]
    assert re.fullmatch(r"ghcr\.io/xtls/xray-core:[^@]+@sha256:[0-9a-f]{64}", proxy["image"])
    assert proxy["command"] == ["run", "-c", "/etc/xray/config.json"]
    assert proxy["volumes"] == [
        {"type": "volume", "source": "xray_config", "target": "/etc/xray",
         "read_only": True, "volume": {"nocopy": True}},
    ]
    assert "ports" not in proxy and "network_mode" not in proxy
    assert proxy["logging"]["driver"] == "none"
    assert proxy["restart"] == "unless-stopped"
    assert proxy["depends_on"]["xray-config"]["condition"] == "service_completed_successfully"
    assert services["bot"]["depends_on"]["telegram-proxy"]["condition"] == "service_started"


def test_all_external_github_actions_are_pinned():
    for workflow in (ROOT / ".github" / "workflows").glob("*.y*ml"):
        for ref in re.findall(r"^\s*(?:-\s*)?uses:\s+(\S+)", workflow.read_text(encoding="utf-8"), re.M):
            if ref.startswith("./"):
                continue
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", ref), f"{workflow.name}: {ref}"


def test_dokploy_ci_serializes_production_webhooks():
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    deploy = workflow["jobs"]["deploy"]
    assert deploy["environment"] == "prod"
    assert deploy["concurrency"]["group"] != workflow["concurrency"]["group"]
    assert deploy["concurrency"]["cancel-in-progress"] is False
    webhook_step = next(step for step in deploy["steps"] if "WEBHOOK_URL" in step.get("env", {}))
    assert webhook_step["env"]["WEBHOOK_URL"] == "${{ secrets.DOKPLOY_WEBHOOK_BOT }}"
    assert workflow["permissions"] == {"contents": "read"}
