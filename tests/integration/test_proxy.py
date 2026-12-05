import logging
import ssl
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest
from aiohttp import ClientConnectionError
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetMe
from aiohttp_socks import ProxyConnector, ProxyError, ProxyType
from pydantic import SecretStr, ValidationError

from master_kassa.bot.__main__ import build_bot, load_settings
from master_kassa.config import Settings
from master_kassa.llm.client import ChatCompletions
from master_kassa.mcp.real import ENDPOINT, YooKassaMCP
from master_kassa.stt import ApiTranscriber


PROXY_AUTHORITY = "proxy-placeholder-user:proxy-placeholder-p%40ss@proxy.example.invalid:8443"
PROXY_URL = f"https://{PROXY_AUTHORITY}"


def assert_no_proxy_details(text):
    for part in (PROXY_AUTHORITY, "proxy-placeholder-user", "proxy-placeholder-p", "proxy.example.invalid"):
        assert part not in text


@pytest.mark.parametrize("variable", ["TELEGRAM_PROXY", "LLM_PROXY"])
@pytest.mark.parametrize("scheme", ["http", "https", "socks5"])
def test_proxy_setting_is_secret(monkeypatch, variable, scheme):
    proxy_url = f"{scheme}://{PROXY_AUTHORITY}"
    monkeypatch.setenv(variable, proxy_url)
    settings = Settings(_env_file=None)
    value = getattr(settings, variable.lower())
    assert isinstance(value, SecretStr)
    assert value.get_secret_value() == proxy_url
    for representation in (repr(settings), str(settings), settings.model_dump_json()):
        assert_no_proxy_details(representation)


@pytest.mark.parametrize("variable", ["TELEGRAM_PROXY", "LLM_PROXY"])
@pytest.mark.parametrize("proxy_url, hint", [
    (f"ftp://{PROXY_AUTHORITY}", "scheme"),
    (PROXY_URL.replace(":8443", ":invalid"), "host and port"),
    (PROXY_URL.replace(":8443", ""), "host and port"),
    (f"{PROXY_URL}/path", "without a path"),
])
def test_invalid_proxy_stops_startup_safely(monkeypatch, tmp_path, variable, proxy_url, hint):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(variable, proxy_url)
    with pytest.raises(ValidationError) as validation:
        Settings()
    with pytest.raises(SystemExit) as startup:
        load_settings()
    assert variable in str(startup.value)
    assert hint in str(startup.value)
    assert_no_proxy_details(f"{validation.value!r}\n{startup.value}")


@pytest.mark.parametrize("value", [None, ""])
def test_proxy_settings_are_optional(monkeypatch, value):
    for variable in ("TELEGRAM_PROXY", "LLM_PROXY"):
        if value is None:
            monkeypatch.delenv(variable, raising=False)
        else:
            monkeypatch.setenv(variable, value)
    settings = Settings(_env_file=None)
    assert settings.telegram_proxy is settings.llm_proxy is None


@pytest.mark.parametrize("scheme", [None, "http", "https", "socks5"])
async def test_telegram_connector(monkeypatch, scheme):
    monkeypatch.setenv("HTTPS_PROXY", PROXY_URL)
    settings = Settings(
        _env_file=None, telegram_bot_token="123456:placeholder",
        telegram_proxy=f"{scheme}://{PROXY_AUTHORITY}" if scheme else None,
    )
    bot = build_bot(settings)
    async with bot.context():
        session = await bot.session.create_session()
        assert session.trust_env is False
        assert_no_proxy_details(repr(bot.session))
        connector = session.connector
        if scheme is None:
            assert not isinstance(connector, ProxyConnector)
        else:
            assert isinstance(connector, ProxyConnector)
            assert connector._proxy_type is (ProxyType.SOCKS5 if scheme == "socks5" else ProxyType.HTTP)
            assert connector._proxy_host == "proxy.example.invalid"
            assert connector._proxy_port == 8443
            assert connector._proxy_username == "proxy-placeholder-user"
            assert connector._proxy_password == "proxy-placeholder-p@ss"
            if scheme == "https":
                assert connector._proxy_ssl.verify_mode == ssl.CERT_REQUIRED
                assert connector._proxy_ssl.check_hostname
            else:
                assert connector._proxy_ssl is None


@pytest.mark.parametrize("scheme, pool_type", [
    (None, httpcore.AsyncConnectionPool),
    ("http", httpcore.AsyncHTTPProxy),
    ("https", httpcore.AsyncHTTPProxy),
    ("socks5", httpcore.AsyncSOCKSProxy),
])
async def test_llm_and_api_stt_proxy_but_mcp_is_direct(monkeypatch, scheme, pool_type):
    for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(variable, PROXY_URL)
    proxy = SecretStr(f"{scheme}://{PROXY_AUTHORITY}") if scheme else None
    key = SecretStr("placeholder-key")
    base = "https://api.example.invalid/v1"
    chat = ChatCompletions(key, base, "model", proxy=proxy)
    stt = ApiTranscriber(key, base, "model", proxy=proxy)
    try:
        for adapter in (chat, stt):
            client = adapter._client._client
            assert client.trust_env is False
            pool = client._transport_for_url(httpx.URL(base))._pool
            assert type(pool) is pool_type
            assert_no_proxy_details(f"{client!r} {pool!r}")
        async with YooKassaMCP._sse_http() as mcp_client:
            assert mcp_client.trust_env is False
            assert type(mcp_client._transport_for_url(httpx.URL(ENDPOINT))._pool) is httpcore.AsyncConnectionPool
    finally:
        await chat.close()
        await stt.close()


async def test_telegram_proxy_errors_do_not_log_secrets(monkeypatch, caplog):
    monkeypatch.setattr(AiohttpSession, "make_request", AsyncMock(side_effect=ProxyError(PROXY_URL)))

    async def fail_download(*args, **kwargs):
        yield b"partial"
        raise ClientConnectionError(PROXY_URL)

    monkeypatch.setattr(AiohttpSession, "stream_content", fail_download)
    logger = logging.getLogger(__name__)
    bot = build_bot(Settings(_env_file=None, telegram_bot_token="123456:placeholder", telegram_proxy=PROXY_URL))
    async with bot.context():
        try:
            await bot.session.make_request(bot, GetMe())
        except TelegramNetworkError as exc:
            assert exc.__context__ is None
            logger.exception("Request failed")
        else:
            pytest.fail("Proxy error was not propagated")
        try:
            async for chunk in bot.session.stream_content("https://api.example.invalid/file"):
                assert chunk == b"partial"
        except ClientConnectionError as exc:
            assert exc.__context__ is None
            logger.exception("Download failed")
        else:
            pytest.fail("Proxy error was not propagated")
    assert "Telegram transport failed" in caplog.text
    assert "Telegram download failed" in caplog.text
    assert_no_proxy_details(caplog.text)


async def test_openai_sdk_debug_does_not_log_proxy_failure_details(monkeypatch, caplog):
    monkeypatch.setattr(httpx.AsyncClient, "send", AsyncMock(side_effect=httpx.ProxyError(PROXY_URL)))
    caplog.set_level(logging.DEBUG, logger="openai._base_client")
    chat = ChatCompletions(SecretStr("placeholder-key"), "https://api.example.invalid/v1", "model",
                           proxy=SecretStr(PROXY_URL))
    try:
        with pytest.raises(ValueError, match="provider unavailable"):
            await chat.complete("system", "request", {})
    finally:
        await chat.close()
    assert "OpenAI-compatible proxy transport failed" in caplog.text
    assert_no_proxy_details(caplog.text)
