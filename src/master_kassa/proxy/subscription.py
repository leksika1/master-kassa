"""Download and decode a v2rayN-format subscription."""

import asyncio
import base64
import binascii
import logging
import re

import httpx


MAX_BYTES = 2 * 1024 * 1024
TIMEOUT_SECONDS = 20
ATTEMPTS = 3
MAX_REDIRECTS = 5
_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


class SubscriptionError(ValueError):
    """A subscription error with a message safe to log."""


class _RetryableStatus(SubscriptionError):
    pass


def _https_url(value: str | httpx.URL) -> httpx.URL:
    if isinstance(value, str) and (not _URL_RE.match(value) or any(char.isspace() for char in value)):
        raise SubscriptionError("Expected a valid HTTPS subscription URL.")
    try:
        url = httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        raise SubscriptionError("Invalid subscription URL.") from None
    if url.scheme != "https" or not url.host or url.userinfo or url.fragment:
        raise SubscriptionError("Subscription and redirect URLs must use HTTPS with a host, without userinfo or a fragment.")
    return url


async def _download(client: httpx.AsyncClient, url: httpx.URL) -> bytes:
    for _ in range(MAX_REDIRECTS + 1):
        async with client.stream("GET", url) as response:
            status = response.status_code
            if response.is_redirect and response.next_request is not None:
                url = _https_url(response.next_request.url)
                continue
            if status != 200:
                error_type = _RetryableStatus if status in {408, 429} or 500 <= status <= 599 else SubscriptionError
                raise error_type(f"Subscription server returned HTTP {status}.")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise SubscriptionError("Subscription response uses an unsupported content encoding.")
            length = response.headers.get("content-length", "")
            if re.fullmatch(r"[0-9]+", length):
                length = length.lstrip("0") or "0"
                if len(length) > len(str(MAX_BYTES)) or int(length) > MAX_BYTES:
                    raise SubscriptionError("Subscription response exceeds 2 MiB.")
            data = bytearray()
            async for chunk in response.aiter_raw(chunk_size=65536):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise SubscriptionError("Subscription response exceeds 2 MiB.")
                data.extend(chunk)
            return bytes(data)
    raise SubscriptionError("Too many subscription redirects.")


async def fetch_subscription(value: str) -> bytes:
    url = _https_url(value)
    # This one-shot command owns the process. HTTP client logs include request URLs.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    headers = {"User-Agent": "v2rayN/7.0", "Accept-Encoding": "identity"}
    async with httpx.AsyncClient(headers=headers, trust_env=False, follow_redirects=False, timeout=TIMEOUT_SECONDS) as client:
        for _ in range(ATTEMPTS):
            try:
                async with asyncio.timeout(TIMEOUT_SECONDS):
                    return await _download(client, url)
            except _RetryableStatus as exc:
                reason = str(exc)
            except (TimeoutError, httpx.TimeoutException):
                reason = "Subscription request timed out."
            except httpx.TransportError:
                reason = "Could not connect to or read from the subscription server."
            except SubscriptionError:
                raise
            except (ValueError, httpx.InvalidURL):
                raise SubscriptionError("Invalid subscription URL or redirect.") from None
    raise SubscriptionError(f"{reason} Attempts: {ATTEMPTS}.")


def decode_links(data: bytes) -> list[str]:
    error = "Expected a UTF-8 subscription containing plain or base64-encoded share links."
    try:
        decoded = data.decode("utf-8-sig").strip()
        if not decoded:
            return []
        if not any(_URL_RE.match(line.strip()) for line in decoded.splitlines()):
            compact = "".join(decoded.split()).encode("ascii")
            decoded = base64.b64decode(compact + b"=" * (-len(compact) % 4), altchars=b"-_", validate=True)
            decoded = decoded.decode("utf-8-sig").strip()
    except (UnicodeError, binascii.Error):
        raise SubscriptionError(error) from None
    if decoded and not any(_URL_RE.match(line.strip()) for line in decoded.splitlines()):
        raise SubscriptionError(error)
    return [line.strip() for line in decoded.splitlines() if line.strip()]
