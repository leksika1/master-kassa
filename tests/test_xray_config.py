import base64
import json
import os
import stat
import subprocess
import sys
from urllib.parse import quote

import pytest

from master_kassa.proxy.xray_config import ConfigError, build_config


USER_ID = "12345678-1234-4321-abcd-123456780000"
HOST = "proxy.example.invalid"
PUBLIC_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
SHORT_ID = "0123aBcD"
PASSWORD = "test:p@ss#+"
REALITY = f"security=reality&sni=front.example.invalid&fp=chrome&pbk={PUBLIC_KEY}&sid={SHORT_ID}&spx=%2Fhealth%3Fa%3Db"
VLESS = f"vless://{USER_ID}@{HOST}:443"
TROJAN = f"trojan://{quote(PASSWORD, safe='')}@{HOST}:443"


def vmess_link(**overrides):
    profile = {"v": "2", "ps": "Synthetic profile", "add": HOST, "port": "443", "id": USER_ID,
               "aid": "0", "scy": "aes-128-gcm", "net": "ws", "type": "none", "host": "ws.example.invalid",
               "path": "/proxy", "tls": "tls", "sni": "front.example.invalid", "alpn": "http/1.1", "fp": "firefox"}
    encoded = base64.b64encode(json.dumps(profile | overrides).encode()).decode()
    return f"vmess://{encoded}#test"


def outbound(link):
    config = build_config(link)
    assert config["inbounds"] == [{"listen": "0.0.0.0", "port": 1080, "protocol": "socks",
                                   "settings": {"auth": "noauth", "udp": False}}]
    [result] = config["outbounds"]
    return result


@pytest.mark.parametrize(("value", "protocol"), [("", "blackhole"), ("direct", "freedom")])
def test_only_explicit_direct_enables_freedom(value, protocol):
    assert outbound(value) == {"protocol": protocol}


def test_vless_tcp_reality_vision():
    result = outbound(f"{VLESS}?{REALITY}&type=tcp&encryption=none&flow=xtls-rprx-vision#fake")
    assert result["protocol"] == "vless"
    assert result["settings"] == {"vnext": [{"address": HOST, "port": 443, "users": [
        {"id": USER_ID, "encryption": "none", "flow": "xtls-rprx-vision"},
    ]}]}
    assert result["streamSettings"] == {"network": "tcp", "security": "reality", "realitySettings": {
        "serverName": "front.example.invalid", "fingerprint": "chrome", "publicKey": PUBLIC_KEY,
        "shortId": SHORT_ID, "spiderX": "/health?a=b",
    }}


def test_vless_tcp_none_with_ipv6():
    result = outbound(f"vless://{USER_ID}@[fd00::1234]:8080")
    assert result["settings"]["vnext"][0]["address"] == "fd00::1234"
    assert result["streamSettings"] == {"network": "tcp", "security": "none"}


@pytest.mark.parametrize(("transport", "options", "expected"), [
    ("ws", "path=%2Fws%3Fed%3D32&host=ws.example.invalid", {"path": "/ws?ed=32", "host": "ws.example.invalid"}),
    ("grpc", "serviceName=service%2Ftest&mode=multi&authority=grpc.example.invalid",
     {"serviceName": "service/test", "multiMode": True, "authority": "grpc.example.invalid"}),
    ("httpupgrade", "path=%2Fupgrade&host=up.example.invalid", {"path": "/upgrade", "host": "up.example.invalid"}),
    ("xhttp", "path=%2Fx&mode=stream-up&host=x.example.invalid",
     {"path": "/x", "mode": "stream-up", "host": "x.example.invalid"}),
])
def test_vless_tls_transports(transport, options, expected):
    result = outbound(f"{VLESS}?security=tls&sni=front.example.invalid&alpn=h2%2Chttp%2F1.1&fp=firefox"
                      f"&type={transport}&{options}")
    assert result["streamSettings"] == {
        "security": "tls", "network": transport, f"{transport}Settings": expected,
        "tlsSettings": {"serverName": "front.example.invalid", "fingerprint": "firefox", "alpn": ["h2", "http/1.1"]},
    }


def test_vless_xhttp_reality():
    stream = outbound(f"{VLESS}?{REALITY}&type=xhttp&mode=stream-one")["streamSettings"]
    assert stream["realitySettings"]["publicKey"] == PUBLIC_KEY
    assert stream["xhttpSettings"] == {"path": "/", "mode": "stream-one"}


def test_vmess_v2rayn_tls_websocket():
    assert outbound(vmess_link()) == {
        "protocol": "vmess",
        "settings": {"vnext": [{"address": HOST, "port": 443, "users": [{"id": USER_ID, "security": "aes-128-gcm"}]}]},
        "streamSettings": {
            "network": "ws", "security": "tls", "wsSettings": {"path": "/proxy", "host": "ws.example.invalid"},
            "tlsSettings": {"serverName": "front.example.invalid", "fingerprint": "firefox", "alpn": ["http/1.1"]},
        },
    }


@pytest.mark.parametrize(("transport", "path", "expected"), [
    ("tcp", "/", {"network": "tcp", "security": "none"}),
    ("grpc", "test-service", {"network": "grpc", "security": "none",
                             "grpcSettings": {"serviceName": "test-service", "multiMode": False}}),
])
def test_vmess_plain_transports(transport, path, expected):
    result = outbound(vmess_link(port=443, aid=0, net=transport, path=path, host="", tls="", sni="", fp="", alpn=""))
    assert result["streamSettings"] == expected


@pytest.mark.parametrize(("query", "network", "security", "settings"), [
    ("", "tcp", "tls", {}),
    ("?type=ws&path=%2Ftrojan", "ws", "tls", {"wsSettings": {"path": "/trojan"}}),
    ("?type=grpc&serviceName=bridge", "grpc", "tls",
     {"grpcSettings": {"serviceName": "bridge", "multiMode": False}}),
    (f"?{REALITY}", "tcp", "reality", {}),
    (f"?{REALITY}&type=grpc", "grpc", "reality", {"grpcSettings": {"serviceName": "", "multiMode": False}}),
])
def test_trojan(query, network, security, settings):
    result = outbound(TROJAN + query)
    assert result["protocol"] == "trojan"
    assert result["settings"] == {"servers": [{"address": HOST, "port": 443, "password": PASSWORD}]}
    stream = result["streamSettings"]
    assert (stream["network"], stream["security"]) == (network, security)
    assert all(stream[key] == value for key, value in settings.items())
    if security == "reality":
        assert stream["realitySettings"]["publicKey"] == PUBLIC_KEY
    else:
        assert stream["tlsSettings"] == {"serverName": HOST, "fingerprint": "chrome"}


@pytest.mark.parametrize("encoded", [False, True])
def test_shadowsocks_sip002(encoded):
    method = "chacha20-ietf-poly1305"
    userinfo = (base64.urlsafe_b64encode(f"{method}:{PASSWORD}".encode()).decode().rstrip("=")
                if encoded else f"{method}:{quote(PASSWORD, safe='')}")
    assert outbound(f"ss://{userinfo}@[fd00::2]:8388/#fake") == {
        "protocol": "shadowsocks", "settings": {"servers": [
            {"address": "fd00::2", "port": 8388, "method": method, "password": PASSWORD},
        ]},
    }


def test_shadowsocks_2022():
    key = base64.b64encode(bytes(range(16))).decode()
    method = "2022-blake3-aes-128-gcm"
    assert outbound(f"ss://{method}:{quote(key, safe='')}@{HOST}:8388")["settings"] == {
        "servers": [{"address": HOST, "port": 8388, "method": method, "password": key}],
    }


@pytest.mark.parametrize(("uri", "error"), [
    (" ", "Expected"),
    ("DIRECT", "Expected"),
    ("socks5://example.invalid:1080", "Expected"),
    (f"vless://{USER_ID}@{HOST}", "explicit port"),
    (f"vless://{USER_ID}@{HOST}:65536", "server port"),
    (f"vless://{USER_ID}@999.0.0.2:443", "server address"),
    (f"vless://{USER_ID}@[127.0.0.1]:443", "IPv6"),
    (f"vless://wrong@{HOST}:443", "UUID"),
    (f"{VLESS}?security=tls&security=reality", "Duplicate"),
    (f"{VLESS}?security=xtls", "VLESS security"),
    (f"vless://{USER_ID}@proxy.example.com:443", "private server address"),
    (f"vless://{USER_ID}@192.0.2.1:443", "private server address"),
    (f"{VLESS}?type=quic", "Unsupported transport"),
    (f"{VLESS}?security=tls&type=ws&flow=xtls-rprx-vision", "VLESS flow"),
    (f"{VLESS}?security=tls&alpn=h2,,http%2F1.1", "ALPN"),
    (f"{VLESS}?security=tls&allowInsecure=1", "unsupported options"),
    (f"{VLESS}?type=ws&path=%QZ", "percent encoding"),
    (f"{VLESS}?type=ws&path=%FF", "Invalid encoding"),
    (f"{VLESS}?security=reality&pbk=invalid-key", "public key"),
    (f"{VLESS}?security=reality&pbk={PUBLIC_KEY}&sid=123", "short ID"),
    (f"{VLESS}?{REALITY}&type=ws", "REALITY requires"),
    (f"{VLESS}?{REALITY}&type=xhttp&mode=invalid", "XHTTP mode"),
    (f"{TROJAN}?security=none", "Trojan requires"),
    (f"trojan://@{HOST}:443", "credentials"),
    (f"trojan://abc%0d%0a@{HOST}:443", "credentials"),
    ("vmess://invalid%20profile", "base64"),
    (vmess_link(port=True), "server port"),
    (vmess_link(aid=1), "alterId"),
    (vmess_link(insecure=1), "certificate verification"),
    (vmess_link(path=[]), "VMess option"),
    (f"ss://aes-256-cfb:fake@{HOST}:443", "Shadowsocks cipher"),
    (f"ss://aes-256-gcm:fake@{HOST}:443/?plugin=obfs-local", "SIP002 plugins"),
    (f"ss://2022-blake3-aes-128-gcm:fake@{HOST}:443", "Shadowsocks 2022 key"),
])
def test_rejects_invalid_profile(uri, error):
    with pytest.raises(ConfigError, match=error) as exc:
        outbound(uri)
    if "://" in uri:
        assert uri not in str(exc.value)


def invoke_cli(uri, output):
    env = dict(os.environ)
    for name in ("XRAY_PROXY_URI", "XRAY_SUBSCRIPTION_URL", "XRAY_SERVERS", "XRAY_MAX_SERVERS"):
        env.pop(name, None)
    if uri is not None:
        env["XRAY_PROXY_URI"] = uri
    return subprocess.run([sys.executable, "-m", "master_kassa.proxy.xray_config", "--out", str(output)],
                          env=env, capture_output=True, text=True, timeout=10)


@pytest.mark.parametrize(("uri", "protocol"), [(None, "blackhole"), ("", "blackhole"), ("direct", "freedom")])
def test_cli_writes_safe_default_or_explicit_direct(tmp_path, uri, protocol):
    output = tmp_path / "config.json"
    output.write_text("{}")
    result = invoke_cli(uri, output)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"xray_config_ready outbound={protocol}"
    assert not result.stderr
    assert json.loads(output.read_text())["outbounds"] == [{"protocol": protocol}]
    assert list(tmp_path.iterdir()) == [output]
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600


@pytest.mark.parametrize("uri", [
    f"{VLESS}?{REALITY}&unexpected-parameter=secret-value",
    f"{TROJAN}?{REALITY}&unexpected-parameter=secret-value",
    vmess_link(port="invalid"),
])
def test_cli_errors_hide_secrets_and_preserve_output(tmp_path, uri):
    output = tmp_path / "config.json"
    output.write_text("{}")
    result = invoke_cli(uri, output)
    assert result.returncode == 1
    assert result.stderr.startswith("xray_config_failed: XRAY_PROXY_URI:")
    for secret in (uri, USER_ID, PASSWORD, quote(PASSWORD, safe=""), PUBLIC_KEY, SHORT_ID, "secret-value", "Traceback"):
        assert secret not in result.stderr + result.stdout
    assert output.read_text() == "{}"


def test_cli_write_error_hides_path_and_configuration(tmp_path):
    result = invoke_cli(f"{VLESS}?{REALITY}", tmp_path / "private-directory" / "config.json")
    assert result.returncode == 1
    assert result.stderr.startswith("xray_config_failed: cannot write")
    for secret in ("private-directory", USER_ID, PUBLIC_KEY, SHORT_ID, "Traceback"):
        assert secret not in result.stderr + result.stdout
