import httpx
from openai import DefaultAsyncHttpxClient
from pydantic import SecretStr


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
