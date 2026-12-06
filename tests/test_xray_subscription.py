import asyncio
import base64
import json
import sys
from urllib.parse import quote

import httpx
import pytest

from master_kassa.proxy import subscription, xray_config


URL = "https://subscription.example.invalid/sensitive-path?token=subscriptionsecret"
UUID = "ae7a74fb-2282-42c0-94a5-c42131365b16"
PUBLIC_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
SHORT_ID = "decafe17"
PASSWORD = "trojanpasswordsecret"
HOST = "server-secret.example.invalid"


def vless(label, transport="tcp", port=8443, *, encoded=False):
    options = {
        "tcp": "type=tcp&flow=xtls-rprx-vision",
        "grpc": "type=grpc&serviceName=bridge",
        "xhttp": "type=xhttp&mode=stream-one&path=%2Fbridge",
    }
    remark = quote(label, safe="") if encoded else label
    return (f"vless://{UUID}@{HOST}:{port}?security=reality&sni=front.example.invalid&"
            f"pbk={PUBLIC_KEY}&sid={SHORT_ID}&{options[transport]}#{remark}")


@pytest.fixture
def profile_links():
    return [
        vless("🇫🇮 Хельсинки #1", encoded=True),
        vless("🇸🇪 Стокгольм #1", "grpc", 14443),
        vless("🇩🇪 Франкфурт #1", "xhttp", 14443),
        vless("🇳🇱 Амстердам #1"),
        vless("🇨🇿 Прага #1"),
        vless("🇷🇺 Хабаровск #1"),
        vless("🏳️ Мобильный интернет Хельсинки #1"),
        vless("Игровой Амстердам #1"),
        f"hysteria2://hysteriapassword@{HOST}:8443#🇫🇮 Хельсинки #2",
        f"trojan://{PASSWORD}@{HOST}:443#🇨🇿 Прага #2",
        vless("🇸🇪 Стокгольм #2", port=8444),
        f"trojan://badpassword@{HOST}:invalid#Прага",
        "direct",
    ]


@pytest.fixture
def profile(profile_links):
    return ("\ufeff\r\n" + "\r\n".join(profile_links) + "\r\n").encode("utf-8")


def test_subscription_generates_balancer_and_parallel_probes(profile):
    config, report = xray_config.build_subscription_config(profile)
    tags = [f"proxy-{index}" for index in range(1, 7)]
    assert [outbound["tag"] for outbound in config["outbounds"]] == tags
    assert [node[0:2] for node in report.nodes] == [
        ("vless", "tcp"), ("vless", "grpc"), ("vless", "xhttp"),
        ("vless", "tcp"), ("vless", "tcp"), ("trojan", "tcp"),
    ]
    assert report.nodes[0][2] == "🇫🇮 Хельсинки #1"
    assert report.nodes[1][2] == "🇸🇪 Стокгольм #1"
    assert report.counts == "selected=6 skipped_unsupported=1 skipped_invalid=2 filtered=3 over_limit=1"
    [inbound] = config["inbounds"]
    assert inbound["protocol"] == "socks"
    assert inbound["settings"] == {"auth": "noauth", "udp": False}
    assert config["routing"] == {
        "rules": [{"type": "field", "inboundTag": [inbound["tag"]], "balancerTag": "telegram"}],
        "balancers": [{"tag": "telegram", "selector": tags, "strategy": {"type": "leastPing"}, "fallbackTag": tags[0]}],
    }
    assert config["observatory"] == {
        "subjectSelector": tags, "probeURL": "https://api.telegram.org/", "probeInterval": "1m", "enableConcurrency": True,
    }


@pytest.mark.parametrize("encode", [base64.b64encode, base64.urlsafe_b64encode])
def test_subscription_decodes_wrapped_unpadded_base64(profile, encode):
    encoded = encode(profile).rstrip(b"=")
    wrapped = encoded[:61] + b"\n" + encoded[61:]
    assert xray_config.build_subscription_config(wrapped) == xray_config.build_subscription_config(profile)


def test_subscription_filters_case_insensitively_and_limits_in_provider_order(profile):
    config, report = xray_config.build_subscription_config(profile, servers=" ПРАГА, стокгольм  ", max_servers="2")
    assert [node[2] for node in report.nodes] == ["🇸🇪 Стокгольм #1", "🇨🇿 Прага #1"]
    assert report.counts == "selected=2 skipped_unsupported=1 skipped_invalid=2 filtered=6 over_limit=2"
    assert len(config["outbounds"]) == 2


def test_subscription_can_explicitly_select_an_excluded_city_without_balancing(profile):
    config, report = xray_config.build_subscription_config(profile, servers="Хабаровск")
    [outbound] = config["outbounds"]
    assert outbound["tag"] == "proxy-1"
    assert outbound["protocol"] == "vless"
    assert "routing" not in config
    assert "observatory" not in config
    assert report.nodes == [("vless", "tcp", "🇷🇺 Хабаровск #1")]


@pytest.mark.parametrize(("data", "kwargs", "error"), [
    (b"", {}, "No usable subscription server"),
    (b'{"profiles": []}', {}, "plain or base64"),
    (b"\xff", {}, "UTF-8 subscription"),
    (base64.b64encode(b"unexpected text"), {}, "plain or base64"),
    (b"hysteria2://example.invalid#node", {}, "skipped_unsupported=1"),
    (b"vless://invalid-token@host.invalid:443#node", {}, "skipped_invalid=1"),
    (vless("Elsewhere").encode(), {}, "filtered=1"),
    (vless("Прага").encode(), {"servers": " , "}, "XRAY_SERVERS"),
    (vless("Прага").encode(), {"max_servers": "0"}, "XRAY_MAX_SERVERS"),
    (vless("Прага").encode(), {"max_servers": "too-many"}, "XRAY_MAX_SERVERS"),
])
def test_subscription_errors_are_actionable(data, kwargs, error):
    with pytest.raises((xray_config.ConfigError, subscription.SubscriptionError), match=error) as raised:
        xray_config.build_subscription_config(data, **kwargs)
    assert "invalid-token" not in str(raised.value)
    assert "example.invalid" not in str(raised.value)
    assert "too-many" not in str(raised.value)


def setup_cli(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    monkeypatch.setattr(sys, "argv", ["xray_config", "--out", str(path)])
    monkeypatch.setenv("XRAY_SUBSCRIPTION_URL", URL)
    for name in ("XRAY_PROXY_URI", "XRAY_SERVERS", "XRAY_MAX_SERVERS"):
        monkeypatch.delenv(name, raising=False)
    return path


def test_cli_logs_only_safe_subscription_metadata(monkeypatch, tmp_path, capsys, profile_links):
    path = setup_cli(monkeypatch, tmp_path)
    hostile_remarks = [URL, "subscriptionsecret", PASSWORD, HOST, UUID, PUBLIC_KEY, SHORT_ID, "тест\u202eподмена"]
    added = [vless(f"Хельсинки {secret}", encoded=True) for secret in hostile_remarks]

    async def fake_fetch(url):
        assert url == URL
        return "\n".join([profile_links[0], *added, *profile_links[1:]]).encode("utf-8")

    monkeypatch.setattr(xray_config, "fetch_subscription", fake_fetch)
    monkeypatch.setenv("XRAY_MAX_SERVERS", str(1 + len(hostile_remarks)))
    assert xray_config.main() == 0
    output = capsys.readouterr()
    assert "xray_subscription_ready selected=9 skipped_unsupported=1" in output.out
    assert 'scheme=vless transport=tcp remark="🇫🇮 Хельсинки #1"' in output.out
    assert output.out.count('remark="[hidden]"') == len(hostile_remarks)
    assert not output.err
    for secret in (URL, "subscriptionsecret", "sensitive-path", PASSWORD, HOST, UUID, PUBLIC_KEY, SHORT_ID):
        assert secret not in output.out + output.err
    config = json.loads(path.read_text())
    assert len(config["outbounds"]) == 9
    assert config["outbounds"][0]["settings"]["vnext"][0]["address"] == HOST


@pytest.mark.parametrize(("uri", "protocol"), [(vless("Прага"), "vless"), ("direct", "freedom")])
def test_cli_share_link_precedes_subscription(monkeypatch, tmp_path, uri, protocol):
    path = setup_cli(monkeypatch, tmp_path)
    monkeypatch.setenv("XRAY_PROXY_URI", uri)
    monkeypatch.setenv("XRAY_SUBSCRIPTION_URL", "unusable-url")
    assert xray_config.main() == 0
    assert json.loads(path.read_text())["outbounds"][0]["protocol"] == protocol


def test_cli_fails_closed_on_empty_selection(monkeypatch, tmp_path, capsys):
    path = setup_cli(monkeypatch, tmp_path)
    path.write_text("{}")

    async def fake_fetch(url):
        return f"hysteria2://{PASSWORD}@{HOST}:443#Хельсинки\n{vless('Elsewhere')}".encode()

    monkeypatch.setattr(xray_config, "fetch_subscription", fake_fetch)
    assert xray_config.main() == 1
    output = capsys.readouterr()
    assert "No usable subscription server" in output.err
    assert "skipped_unsupported=1" in output.err
    assert "filtered=1" in output.err
    assert not output.out
    assert not any(secret in output.err for secret in (URL, PASSWORD, HOST, UUID, PUBLIC_KEY, SHORT_ID))
    assert path.read_text() == "{}"


@pytest.fixture
def stub_http_server(monkeypatch):
    client = httpx.AsyncClient
    loggers = [subscription.logging.getLogger(name) for name in ("httpx", "httpcore")]
    levels = [logger.level for logger in loggers]

    def install(handler):
        def create_client(**kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False
            assert kwargs["headers"]["User-Agent"] == "v2rayN/7.0"
            return client(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(subscription.httpx, "AsyncClient", create_client)

    yield install
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)


def response(body=b"", *, status=200, headers=None):
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))


async def test_fetch_requests_direct_https_and_retries_two_times(stub_http_server, caplog, profile):
    seen = []

    def handler(request):
        assert request.headers["User-Agent"] == "v2rayN/7.0"
        assert request.headers["accept-encoding"] == "identity"
        seen.append(str(request.url))
        if len(seen) < 3:
            return response(status=503)
        return response(profile)

    caplog.set_level("DEBUG")
    stub_http_server(handler)
    assert await subscription.fetch_subscription(URL) == profile
    assert seen == [URL] * 3
    assert URL not in caplog.text


@pytest.mark.parametrize("content_length", [True, False])
async def test_fetch_enforces_size_limit_before_or_during_read(stub_http_server, content_length):
    size = subscription.MAX_BYTES + 1
    attempts = []

    def handler(request):
        attempts.append(1)
        if content_length:
            return response(headers={"Content-Length": str(size)})
        return response(b"x" * size)

    stub_http_server(handler)
    with pytest.raises(subscription.SubscriptionError, match="exceeds 2 MiB"):
        await subscription.fetch_subscription(URL)
    assert len(attempts) == 1


async def test_fetch_accepts_exact_size_limit(stub_http_server):
    data = b"x" * subscription.MAX_BYTES
    stub_http_server(lambda request: response(data, headers={"Content-Length": str(len(data))}))
    assert await subscription.fetch_subscription(URL) == data


@pytest.mark.parametrize("phase", ["headers", "body"])
async def test_fetch_times_out_and_stops_after_three_attempts(monkeypatch, stub_http_server, caplog, phase):
    attempts = []

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"prefix"
            await asyncio.Future()

    async def handler(request):
        attempts.append(1)
        if phase == "headers":
            await asyncio.Future()
        return httpx.Response(200, stream=SlowBody())

    caplog.set_level("DEBUG")
    monkeypatch.setattr(subscription, "TIMEOUT_SECONDS", 0.02)
    stub_http_server(handler)
    with pytest.raises(subscription.SubscriptionError, match="timed out.*Attempts: 3") as raised:
        await asyncio.wait_for(subscription.fetch_subscription(URL), 2)
    assert len(attempts) == 3
    assert URL not in caplog.text + str(raised.value)


@pytest.mark.parametrize("url", [URL.replace("https:", "http:"), "https://", "https://user:password@example.invalid/"])
async def test_fetch_rejects_invalid_or_non_https_url_before_opening_client(monkeypatch, url):
    def unexpected_client(**kwargs):
        pytest.fail("Invalid URL reached the HTTP client")

    monkeypatch.setattr(subscription.httpx, "AsyncClient", unexpected_client)
    with pytest.raises(subscription.SubscriptionError, match="HTTPS") as raised:
        await subscription.fetch_subscription(url)
    assert url not in str(raised.value)


async def test_fetch_validates_every_https_redirect(stub_http_server):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        location = "/step-two" if len(seen) == 1 else "http://example.invalid/redirect-secret"
        return response(status=302, headers={"Location": location})

    stub_http_server(handler)
    with pytest.raises(subscription.SubscriptionError, match="must use HTTPS") as raised:
        await subscription.fetch_subscription(URL)
    assert seen == [URL, "https://subscription.example.invalid/step-two"]
    assert "redirect-secret" not in str(raised.value)


async def test_fetch_explains_http_errors_without_leaking_url_or_response(stub_http_server, caplog):
    caplog.set_level("DEBUG")
    stub_http_server(lambda request: response(URL.encode(), status=403))
    with pytest.raises(subscription.SubscriptionError, match="HTTP 403") as raised:
        await subscription.fetch_subscription(URL)
    assert URL not in str(raised.value) + caplog.text
