import logging

import httpx
from openai import DefaultAsyncHttpxClient
from pydantic import SecretStr


class OpenAIRequestLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # The SDK includes the entire request body in this record at DEBUG level.
        return not str(record.msg).startswith("Request options:")


logging.getLogger("openai._base_client").addFilter(OpenAIRequestLogFilter())


class ProxiedOpenAIHttpClient(DefaultAsyncHttpxClient):
    async def send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        try:
            return await super().send(request, **kwargs)
        except httpx.TimeoutException:
            error = httpx.TimeoutException("OpenAI-compatible proxy request timed out")
        except httpx.TransportError:
            error = httpx.TransportError("OpenAI-compatible proxy transport failed")
        raise error


def openai_http_client(proxy: SecretStr | None) -> DefaultAsyncHttpxClient:
    if proxy is None:
        return DefaultAsyncHttpxClient(trust_env=False)
    return ProxiedOpenAIHttpClient(proxy=proxy.get_secret_value(), trust_env=False)
