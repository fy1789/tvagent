"""Helpers for building adb shell command strings safely.

Every user-supplied value that ends up inside a ``shell`` command must go
through :func:`quote_arg`. The device-side shell is a real ``sh``: an unquoted
``;`` or ``"`` turns a read-only command into arbitrary execution as the
``shell`` user.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from shlex import quote
from urllib.parse import urlparse

# Android package names: at least two segments, letters first, no separators
# that a shell would interpret.
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
# package/Activity or package/.Activity (leading dot is a common shorthand).
COMPONENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.]*/[A-Za-z0-9_.$]+$")


def valid_package(value: str) -> str:
    value = value.strip()
    if not PACKAGE_RE.match(value):
        raise ValueError(f"invalid package name: {value!r}")
    return value


def valid_component(value: str) -> str:
    value = value.strip()
    if not COMPONENT_RE.match(value):
        raise ValueError("component must look like package/Activity")
    return value


def quote_arg(value: str) -> str:
    """Single-quote a value so the device shell treats it as one literal word."""
    return quote(str(value))


# RFC 2544 benchmarking range, commonly used by transparent proxies (OpenClash /
# Mihomo / Surge) as the Fake-IP pool for proxied public domains.
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _ip_is_blocked(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool,
    allow_fake_ip: bool = False,
) -> bool:
    target = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
    if allow_fake_ip and isinstance(target, ipaddress.IPv4Address) and target in _FAKE_IP_NET:
        return False
    if target.is_loopback or target.is_link_local or target.is_unspecified or target.is_multicast:
        return True
    if not allow_private and target.is_private:
        return True
    return False


def validate_source_url(url: str, *, allow_private: bool = False, resolve_dns: bool = False) -> str:
    """Validate an http(s) URL for update sources and guard against SSRF."""
    value = url.strip()
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("source URL must use http or https with a valid host")

    host = parsed.hostname.strip().lower().rstrip(".")
    if not host:
        raise ValueError("source URL host is empty")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("loopback source URLs are not allowed")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if _ip_is_blocked(ip, allow_private=allow_private, allow_fake_ip=False):
            raise ValueError(f"source URL host is not allowed: {host}")
    elif resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except OSError:
            infos = []
        for info in infos:
            addr = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(addr.split("%", 1)[0])
            except ValueError:
                continue
            if _ip_is_blocked(resolved_ip, allow_private=allow_private, allow_fake_ip=True):
                raise ValueError(f"source URL resolves to a blocked address: {addr}")

    return value
