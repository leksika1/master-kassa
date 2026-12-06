"""Build an Xray configuration from a proxy share link or a v2rayN subscription."""

import argparse
import asyncio
import base64
import binascii
import ipaddress
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qsl, unquote

from .subscription import SubscriptionError, decode_links, fetch_subscription


class ConfigError(ValueError):
    """A configuration error with a message safe to log."""


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_DNS_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_PRIVATE_SUFFIXES = {"lan", "localdomain", "example", "invalid", "localhost", "test", "local", "home.arpa", "internal"}
_PRIVATE_NETWORKS = tuple(ipaddress.ip_network(network) for network in
                          ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
_TRANSPORTS = {"tcp", "ws", "grpc", "httpupgrade", "xhttp"}
_SHARE_SCHEMES = {"vless", "vmess", "trojan", "ss"}
_FINGERPRINTS = {"chrome", "firefox", "safari", "ios", "android", "edge", "360", "qq", "random", "randomized", "unsafe"}
_SS_CIPHERS = {"aes-128-gcm", "aes-256-gcm", "chacha20-ietf-poly1305", "xchacha20-ietf-poly1305"}
_SS_2022_KEY_BYTES = {"2022-blake3-aes-128-gcm": 16, "2022-blake3-aes-256-gcm": 32,
                      "2022-blake3-chacha20-poly1305": 32}
_DEFAULT_SERVERS = ("хельсинки", "стокгольм", "франкфурт", "амстердам", "прага")
_DEFAULT_EXCLUSIONS = ("хабаровск", "мобильный", "игровой")
_DEFAULT_MAX_SERVERS = 6
_LOG_REMARK = re.compile(r"(?:[🇦-🇿]{2} |🏳️? )?[^\W\d_]+(?:[ -][^\W\d_]+)*(?: #[0-9]{1,4})?")


@dataclass(frozen=True)
class SubscriptionReport:
    nodes: list[tuple[str, str, str]]
    counts: str


def _text(value: object, error: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not allow_empty) or _CONTROL.search(value):
        raise ConfigError(error)
    return value


def _port(value: object) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}", value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 65535:
        raise ConfigError("A server port from 1 to 65535 is required.")
    return value


def _hostname(value: object, error: str) -> str:
    name = _text(value, error)
    if "%" not in name:
        try:
            return str(ipaddress.ip_address(name))
        except ValueError:
            pass
    dns_name = name.removesuffix(".")
    labels = dns_name.split(".")
    if len(dns_name) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in labels) or labels[-1].isdigit():
        raise ConfigError(error)
    return name


def _uuid(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
        raise ConfigError("A valid UUID is required.")
    return value.lower()


def _private_server(address: str) -> bool:
    # Match the private endpoints accepted by the pinned Xray core for plain VLESS.
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        name = address.lower().removesuffix(".")
        return (bool(re.fullmatch(r"[a-z][a-z0-9-]*", name)) or
                any(name == suffix or name.endswith("." + suffix) for suffix in _PRIVATE_SUFFIXES))
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_link_local or any(ip in network for network in _PRIVATE_NETWORKS)


def _base64(value: str, error: str) -> bytes:
    if not re.fullmatch(r"(?:[A-Za-z0-9+/]+|[A-Za-z0-9_-]+)={0,2}", value):
        raise ConfigError(error)
    if "=" in value and len(value) % 4:
        raise ConfigError(error)
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except binascii.Error:
        raise ConfigError(error) from None


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ConfigError("Duplicate fields in the share link.")
    return fields


def _authority(body: str, *, shadowsocks: bool = False) -> tuple[str, dict, dict]:
    authority, separator, query = body.partition("?")
    if shadowsocks:
        authority = authority.removesuffix("/")
    userinfo, at, endpoint = authority.rpartition("@")
    server = re.fullmatch(r"(\[[0-9a-fA-F:.]+\]|[^:\[\]]+):([0-9]{1,5})", endpoint)
    if not at or not userinfo or "@" in userinfo or not server:
        raise ConfigError("The link must contain credentials and a server with an explicit port.")
    host, port = server.groups()
    address = _hostname(host.removeprefix("[").removesuffix("]"), "Invalid server address.")
    if host.startswith("[") and ":" not in address:
        raise ConfigError("Invalid IPv6 server address.")
    try:
        fields = _unique_fields(parse_qsl(query, keep_blank_values=True, strict_parsing=True, errors="strict"))
        credential = _text(unquote(userinfo, errors="strict"), "Invalid credentials.")
    except ConfigError:
        raise
    except ValueError:
        raise ConfigError("Invalid encoding or query in the share link.") from None
    if separator and not query:
        raise ConfigError("Empty query in the share link.")
    return credential, {"address": address, "port": _port(port)}, fields


def _path(value: str, error: str) -> str:
    if not value.startswith("/") or _BAD_ESCAPE.search(value):
        raise ConfigError(error)
    return value


def _stream_settings(network: str, security: str, address: str, fields: dict) -> dict:
    network = {"raw": "tcp", "splithttp": "xhttp"}.get(network, network)
    if network not in _TRANSPORTS:
        raise ConfigError("Unsupported transport. Use tcp, ws, grpc, httpupgrade or xhttp.")
    if fields.pop("headerType", "none") not in {"none", ""}:
        raise ConfigError("Custom TCP headers are unsupported.")

    stream = {"network": network, "security": security}
    if network == "grpc":
        grpc = {"serviceName": fields.pop("serviceName", "")}
        if authority := fields.pop("authority", ""):
            grpc["authority"] = authority
        mode = fields.pop("mode", "gun")
        if mode not in {"gun", "multi"}:
            raise ConfigError("Unsupported gRPC mode. Use gun or multi.")
        grpc["multiMode"] = mode == "multi"
        stream["grpcSettings"] = grpc
    elif network in {"ws", "httpupgrade", "xhttp"}:
        settings = {"path": _path(fields.pop("path", "/"), "Invalid transport path.")}
        if host := fields.pop("host", ""):
            if not re.fullmatch(r"[a-zA-Z0-9.\-:\[\]]+", host):
                raise ConfigError("Invalid transport host.")
            settings["host"] = host
        if network == "xhttp":
            mode = fields.pop("mode", "auto")
            if mode not in {"auto", "packet-up", "stream-up", "stream-one"}:
                raise ConfigError("Unsupported XHTTP mode.")
            settings["mode"] = mode
        stream[f"{network}Settings"] = settings

    if security in {"tls", "reality"}:
        sni = _hostname(fields.pop("sni", address), "Invalid TLS or REALITY server name.")
        fingerprint = fields.pop("fp", "chrome")
        if fingerprint not in _FINGERPRINTS:
            raise ConfigError("Unsupported TLS or REALITY fingerprint.")
        if security == "tls":
            tls = {"serverName": sni, "fingerprint": fingerprint}
            if "alpn" in fields:
                alpn = fields.pop("alpn").split(",")
                if any(not re.fullmatch(r"[!-~]{1,255}", protocol) for protocol in alpn):
                    raise ConfigError("Invalid TLS ALPN list.")
                tls["alpn"] = alpn
            stream["tlsSettings"] = tls
        else:
            stream["realitySettings"] = _reality_settings(network, sni, fingerprint, fields)
    if fields:
        raise ConfigError("The link contains unsupported options for this protocol, transport or security mode.")
    return stream


def _reality_settings(network: str, sni: str, fingerprint: str, fields: dict) -> dict:
    if network not in {"tcp", "grpc", "xhttp"}:
        raise ConfigError("REALITY requires tcp, grpc or xhttp.")
    if fingerprint == "unsafe":
        raise ConfigError("REALITY requires a browser fingerprint.")
    public_key = fields.pop("pbk", "")
    error = "REALITY requires a valid 32-byte public key (pbk)."
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", public_key) or len(_base64(public_key, error)) != 32:
        raise ConfigError(error)
    short_id = fields.pop("sid", "")
    if not re.fullmatch(r"(?:[0-9a-fA-F]{2}){0,8}", short_id):
        raise ConfigError("The REALITY short ID must have at most 16 hex digits in pairs.")
    spider_path = fields.pop("spx", "") or "/"
    if spider_path.startswith("//"):
        raise ConfigError("Invalid REALITY spider path.")
    return {"serverName": sni, "fingerprint": fingerprint, "publicKey": public_key,
            "shortId": short_id, "spiderX": _path(spider_path, "Invalid REALITY spider path.")}


def _vless_or_trojan(protocol: str, body: str) -> dict:
    credential, server, fields = _authority(body)
    for value in fields.values():
        _text(value, "Invalid option value in the share link.", allow_empty=True)
    security = fields.pop("security", "tls" if protocol == "trojan" else "none")
    network = fields.pop("type", "tcp")
    if protocol == "vless":
        if security not in {"none", "tls", "reality"}:
            raise ConfigError("Unsupported VLESS security. Use none, tls or reality.")
        if security == "none" and not _private_server(server["address"]):
            raise ConfigError("Plain VLESS requires a private server address. Use TLS or REALITY for a public server.")
        if fields.pop("encryption", "none") != "none":
            raise ConfigError("This generator supports only encryption=none for VLESS.")
        flow = fields.pop("flow", "")
        if flow and (flow not in {"xtls-rprx-vision", "xtls-rprx-vision-udp443"} or
                     network not in {"tcp", "raw"} or security == "none"):
            raise ConfigError("VLESS flow must be XTLS Vision over tcp with TLS or REALITY.")
        user = {"id": _uuid(credential), "encryption": "none"}
        if flow:
            user["flow"] = flow
        settings = {"vnext": [{**server, "users": [user]}]}
    else:
        if security not in {"tls", "reality"} or network not in {"tcp", "raw", "ws", "grpc"}:
            raise ConfigError("Trojan requires TLS or REALITY with tcp, ws or grpc.")
        settings = {"servers": [{**server, "password": credential}]}
    return {"protocol": protocol, "settings": settings,
            "streamSettings": _stream_settings(network, security, server["address"], fields)}


def _vmess(body: str) -> dict:
    error = "VMess requires a v2rayN base64-encoded JSON profile."
    try:
        profile = json.loads(_base64(body, error).decode("utf-8"), object_pairs_hook=_unique_fields)
    except ConfigError:
        raise
    except (ValueError, RecursionError):
        raise ConfigError(error) from None
    if not isinstance(profile, dict):
        raise ConfigError(error)
    if str(profile.pop("v", "2")) != "2" or str(profile.pop("aid", "0")) != "0":
        raise ConfigError("VMess requires a version 2 profile with alterId 0.")
    if str(profile.pop("insecure", "0")) != "0":
        raise ConfigError("Disabling VMess TLS certificate verification is unsupported.")
    address = _hostname(profile.pop("add", None), "Invalid VMess server address.")
    port = _port(profile.pop("port", None))
    user_id = _uuid(profile.pop("id", None))
    cipher = _text(profile.pop("scy", "auto"), "Invalid VMess cipher.", allow_empty=True) or "auto"
    if cipher not in {"auto", "aes-128-gcm", "chacha20-poly1305"}:
        raise ConfigError("Unsupported VMess cipher.")
    security = _text(profile.pop("tls", ""), "Invalid VMess TLS mode.", allow_empty=True) or "none"
    if security not in {"none", "tls"}:
        raise ConfigError("Unsupported VMess TLS mode. Use none or tls.")
    network = _text(profile.pop("net", "tcp"), "Invalid VMess transport.")
    header_type = _text(profile.pop("type", ""), "Invalid VMess header type.", allow_empty=True)
    profile.pop("ps", None)
    fields = {key: _text(value, "Invalid VMess option value.", allow_empty=True) for key, value in profile.items()}
    fields = {key: value for key, value in fields.items() if value}
    if network == "grpc":
        if "path" in fields and "serviceName" in fields:
            raise ConfigError("Duplicate VMess gRPC service name.")
        if "path" in fields:
            fields["serviceName"] = fields.pop("path")
        if header_type in {"gun", "multi"}:
            fields.setdefault("mode", header_type)
            header_type = ""
    if network in {"tcp", "raw"} and fields.get("path") == "/":
        fields.pop("path")
    fields["headerType"] = header_type
    stream = _stream_settings(network, security, address, fields)
    user = {"id": user_id, "security": cipher}
    return {"protocol": "vmess", "settings": {"vnext": [{"address": address, "port": port, "users": [user]}]},
            "streamSettings": stream}


def _shadowsocks(body: str) -> dict:
    credential, server, fields = _authority(body, shadowsocks=True)
    if fields:
        raise ConfigError("Shadowsocks SIP002 plugins and query options are unsupported.")
    encoded = ":" not in credential
    if encoded:
        error = "Invalid Shadowsocks SIP002 base64 credentials."
        try:
            credential = _base64(credential, error).decode("utf-8")
        except UnicodeDecodeError:
            raise ConfigError(error) from None
    method, _, password = credential.partition(":")
    _text(password, "A Shadowsocks password is required.")
    if method in _SS_2022_KEY_BYTES:
        if encoded:
            raise ConfigError("Shadowsocks 2022 requires percent-encoded userinfo.")
        error = "Invalid Shadowsocks 2022 key."
        for key in password.split(":"):
            if not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", key) or len(key) % 4:
                raise ConfigError(error)
            if len(_base64(key, error)) != _SS_2022_KEY_BYTES[method]:
                raise ConfigError(error)
    elif method not in _SS_CIPHERS:
        raise ConfigError("Unsupported Shadowsocks cipher.")
    return {"protocol": "shadowsocks", "settings": {"servers": [{**server, "method": method, "password": password}]}}


def _outbound_from_link(link: str) -> dict:
    scheme, separator, body = link.partition("://")
    scheme = scheme.lower()
    if not separator or scheme not in _SHARE_SCHEMES:
        raise ConfigError("Expected a vless://, vmess://, trojan:// or ss:// share link, or the exact value direct.")
    if not body or re.search(r"\s", link) or _CONTROL.search(link) or _BAD_ESCAPE.search(link):
        raise ConfigError("Invalid characters or percent encoding in the share link.")
    if scheme == "vmess":
        return _vmess(body)
    if scheme == "ss":
        return _shadowsocks(body)
    return _vless_or_trojan(scheme, body)


def _config(outbounds: list[dict]) -> dict:
    return {
        "log": {"loglevel": "none", "access": "none", "dnsLog": False},
        "inbounds": [{"listen": "0.0.0.0", "port": 1080, "protocol": "socks",
                      "settings": {"auth": "noauth", "udp": False}}],
        "outbounds": outbounds,
    }


def build_config(uri: str) -> dict:
    if uri == "":
        outbound = {"protocol": "blackhole"}
    elif uri == "direct":
        outbound = {"protocol": "freedom"}
    else:
        outbound = _outbound_from_link(uri.partition("#")[0])
    return _config([outbound])


def _server_limit(value: str) -> int:
    if not value:
        return _DEFAULT_MAX_SERVERS
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise ConfigError("XRAY_MAX_SERVERS must be a positive integer.")
    try:
        return int(value)
    except ValueError:
        raise ConfigError("XRAY_MAX_SERVERS is too large.") from None


def _private_link_values(url: str) -> set[str]:
    authority, _, query = url.partition("://")[2].partition("?")
    userinfo, _, host_path = authority.rpartition("@")
    host, _, path = host_path.partition("/")
    # Include URL path tokens and all option values, including those in skipped links.
    values = {userinfo, host, host.rsplit(":", 1)[0], *userinfo.split(":"), *path.split("/")}
    values.update(value for _, value in parse_qsl(query))
    return {unquote(value).casefold() for value in values if value}


def _private_outbound_values(outbound: dict) -> set[str]:
    settings = outbound["settings"]
    server = (settings.get("vnext") or settings["servers"])[0]
    user = server.get("users", [server])[0]
    stream = outbound.get("streamSettings", {})
    reality = stream.get("realitySettings", {})
    return {value.casefold() for value in (
        server["address"], user.get("id"), user.get("password"),
        reality.get("publicKey"), reality.get("shortId"),
    ) if value}


def _remark_for_log(remark: str, private_values: set[str]) -> str:
    # A label comes from the provider. Hide unexpected characters and copied credentials.
    folded = remark.casefold()
    if len(remark) > 120 or not _LOG_REMARK.fullmatch(remark) or any(value in folded for value in private_values):
        return "[hidden]"
    return remark


def build_subscription_config(
    data: bytes, *, servers: str = "", max_servers: str = "", subscription_url: str = "",
) -> tuple[dict, SubscriptionReport]:
    limit = _server_limit(max_servers)
    filters = tuple(part.strip().casefold() for part in servers.split(",") if part.strip()) if servers else _DEFAULT_SERVERS
    if not filters:
        raise ConfigError("XRAY_SERVERS must contain at least one server name substring.")
    selected = []
    unsupported = invalid = filtered = over_limit = 0
    private_values = _private_link_values(subscription_url)
    for line in decode_links(data):
        link, _, fragment = line.partition("#")
        private_values.update(_private_link_values(link))
        scheme, separator, _ = link.partition("://")
        if not separator:
            invalid += 1
            continue
        if scheme.lower() not in _SHARE_SCHEMES:
            unsupported += 1
            continue
        try:
            outbound = _outbound_from_link(link)
            remark = unquote(fragment, errors="strict").strip()
        except (ConfigError, UnicodeDecodeError):
            invalid += 1
            continue
        private_values.update(_private_outbound_values(outbound))
        folded = remark.casefold()
        if (not any(text in folded for text in filters)
                or (not servers and any(text in folded for text in _DEFAULT_EXCLUSIONS))):
            filtered += 1
            continue
        if len(selected) == limit:
            over_limit += 1
            continue
        selected.append((outbound, remark))

    counts = (f"selected={len(selected)} skipped_unsupported={unsupported} skipped_invalid={invalid} "
              f"filtered={filtered} over_limit={over_limit}")
    if not selected:
        raise ConfigError(f"No usable subscription server matched XRAY_SERVERS. {counts}")
    tags = [f"proxy-{index}" for index in range(1, len(selected) + 1)]
    config = _config([dict(outbound, tag=tag) for (outbound, _), tag in zip(selected, tags, strict=True)])
    if len(tags) > 1:
        config["inbounds"][0]["tag"] = "telegram-socks"
        config["routing"] = {
            "rules": [{"type": "field", "inboundTag": ["telegram-socks"], "balancerTag": "telegram"}],
            "balancers": [{"tag": "telegram", "selector": tags, "strategy": {"type": "leastPing"},
                           "fallbackTag": tags[0]}],
        }
        config["observatory"] = {"subjectSelector": tags, "probeURL": "https://api.telegram.org/",
                                 "probeInterval": "1m", "enableConcurrency": True}
    nodes = [(outbound["protocol"], outbound.get("streamSettings", {}).get("network", "tcp"),
              _remark_for_log(remark, private_values)) for outbound, remark in selected]
    return config, SubscriptionReport(nodes, counts)


def _write_config(path: Path, config: dict) -> None:
    # Replace atomically and keep the config owner-only, including during a rewrite.
    temporary_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(config, temporary, indent=2)
            temporary.write("\n")
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="Output path for the Xray JSON configuration")
    args = parser.parse_args()
    uri = os.environ.get("XRAY_PROXY_URI", "")
    subscription_url = os.environ.get("XRAY_SUBSCRIPTION_URL", "")
    use_subscription = bool(subscription_url and not uri)
    report = None
    try:
        if use_subscription:
            data = asyncio.run(fetch_subscription(subscription_url))
            config, report = build_subscription_config(
                data, servers=os.environ.get("XRAY_SERVERS", ""), max_servers=os.environ.get("XRAY_MAX_SERVERS", ""),
                subscription_url=subscription_url,
            )
        else:
            config = build_config(uri)
        _write_config(args.out, config)
    except (ConfigError, SubscriptionError) as exc:
        source = "XRAY_SUBSCRIPTION_URL" if use_subscription else "XRAY_PROXY_URI"
        print(f"xray_config_failed: {source}: {exc}", file=sys.stderr)
        return 1
    except OSError:
        print("xray_config_failed: cannot write the Xray config. Check the output directory and permissions.",
              file=sys.stderr)
        return 1
    if report:
        print(f"xray_subscription_ready {report.counts}")
        encoding = sys.stdout.encoding or "utf-8"
        for scheme, transport, remark in report.nodes:
            label = json.dumps(remark, ensure_ascii=False).encode(encoding, errors="backslashreplace").decode(encoding)
            print(f"xray_subscription_node scheme={scheme} transport={transport} remark={label}")
    else:
        print(f"xray_config_ready outbound={config['outbounds'][0]['protocol']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
