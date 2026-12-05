import ssl
from collections.abc import AsyncIterator

from aiohttp import ClientConnectionError, ClientError
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods.base import TelegramMethod, TelegramType
from aiohttp_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError
from pydantic import SecretStr


PROXY_ERRORS = (ProxyConnectionError, ProxyError, ProxyTimeoutError, ClientError, OSError)


class ProxiedTelegramSession(AiohttpSession):
    def __init__(self, proxy: SecretStr):
        scheme, _, authority = proxy.get_secret_value().partition("://")
        if scheme.lower() == "https":
            super().__init__(proxy=f"http://{authority}")
            self._connector_init["proxy_ssl"] = ssl.create_default_context()
        else:
            super().__init__(proxy=proxy.get_secret_value())

    async def make_request(
        self, bot: Bot, method: TelegramMethod[TelegramType], timeout: int | None = None,
    ) -> TelegramType:
        try:
            return await super().make_request(bot, method, timeout)
        except (TelegramNetworkError, *PROXY_ERRORS) as exc:
            message = f"Telegram transport failed ({type(exc).__name__})"
        raise TelegramNetworkError(method=method, message=message)

    async def stream_content(
        self, url: str, headers: dict[str, str] | None = None, timeout: int = 30,
        chunk_size: int = 65536, raise_for_status: bool = True,
    ) -> AsyncIterator[bytes]:
        try:
            async for chunk in super().stream_content(url, headers, timeout, chunk_size, raise_for_status):
                yield chunk
            return
        except PROXY_ERRORS as exc:
            message = f"Telegram download failed ({type(exc).__name__})"
        raise ClientConnectionError(message)
