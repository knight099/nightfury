"""Guard for outbound HTTP to user-supplied URLs (webhooks).

A webhook URL is chosen by a customer, so without a check the backend can be
pointed at its own internals: 127.0.0.1, the VPC, or the cloud metadata
server at 169.254.169.254. Every address the host resolves to must be public.
"""
import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit


class UnsafeURLError(ValueError):
    """The URL is malformed, non-HTTP(S), or resolves to a non-public address."""


def _is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_url_syntax(url: str) -> tuple[str, int]:
    """Validate scheme and host without touching the network."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeURLError("webhook URL must use http or https")
    if not parts.hostname:
        raise UnsafeURLError("webhook URL has no host")
    if parts.username or parts.password:
        raise UnsafeURLError("webhook URL must not contain credentials")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        literal = ipaddress.ip_address(parts.hostname)
    except ValueError:
        literal = None
    if literal is not None and not _is_public(literal):
        raise UnsafeURLError("webhook URL points at a non-public address")
    return parts.hostname, port


async def assert_public_url(url: str) -> None:
    """Raise UnsafeURLError unless every resolved address of the host is public."""
    host, port = check_url_syntax(url)
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeURLError(f"webhook host does not resolve: {exc}") from exc
    if not infos:
        raise UnsafeURLError("webhook host does not resolve")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not _is_public(ip):
            raise UnsafeURLError("webhook URL resolves to a non-public address")
