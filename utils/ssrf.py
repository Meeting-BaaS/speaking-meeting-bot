"""Shared SSRF-hardening primitives for outbound HTTP.

Centralizes the DNS-pinning resolver, the private/local IP check, and the
pinned aiohttp connector builder so the two call sites — ``utils/mcp_client.py``
(live MCP tool execution) and ``app/services/prompt_context.py`` (external
prompt data sources) — cannot drift apart on security-critical logic.

Each caller keeps its own URL-validation wrapper: the exception type, HTTP
status code, and allow-private-URL bypass policy differ by feature, so those
stay next to the code that owns them. Only the caller-agnostic mechanics live
here.
"""

from __future__ import annotations

import socket
from ipaddress import ip_address, ip_network
from typing import Any
from urllib.parse import urlparse

# Well-known NAT64 prefix (RFC 6052): the low 32 bits are an IPv4 address.
_NAT64_PREFIX = ip_network("64:ff9b::/96")

# Deprecated or tunneling IPv6 prefixes that embed or translate IPv4 addresses
# and must never be treated as globally routable across Python versions.
_NON_GLOBAL_V6_TRANSITION_PREFIXES = (
    ip_network("::/96"),  # IPv4-compatible (RFC 4291, deprecated)
    ip_network("::ffff:0:0:0/96"),  # IPv4-translated (RFC 2765)
    ip_network("64:ff9b:1::/48"),  # Local-use NAT64 (RFC 8215)
    ip_network("2002::/16"),  # 6to4 (RFC 3056 / RFC 7526)
    ip_network("2001::/32"),  # Teredo (RFC 4380)
    ip_network("fec0::/10"),  # Site-local (RFC 3879, deprecated)
)

# IPv4 ranges that some Python versions still report as global.
_NON_GLOBAL_V4_PREFIXES = (
    ip_network("192.88.99.0/24"),  # 6to4 relay anycast (RFC 7526, deprecated)
)


class PinnedResolver:
    """aiohttp resolver that only returns pre-validated addresses for one host."""

    def __init__(self, addresses_by_host: dict[str, list[str]]) -> None:
        self._addresses_by_host = {
            host.lower(): list(addresses)
            for host, addresses in addresses_by_host.items()
        }

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: int = socket.AF_INET,  # noqa: ARG002 — aiohttp resolver interface
    ) -> list[dict[str, Any]]:
        addresses = self._addresses_by_host.get(host.lower())
        if not addresses:
            raise OSError(f"Host {host} was not pre-validated")
        return [
            {
                "hostname": host,
                "host": address,
                "port": port,
                "family": socket.AF_INET6 if ":" in address else socket.AF_INET,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for address in addresses
        ]

    async def close(self) -> None:
        return None


def is_private_ip(value: str) -> bool:
    """True if the literal IP is private, loopback, link-local, etc.

    Raises ValueError (from ip_address) if value is not a literal IP — callers
    that pass hostnames must handle that.
    """
    parsed = ip_address(value)
    # Any IPv6 address carrying a scope/zone ID (e.g. fe80::1%eth0 or
    # ::ffff:8.8.8.8%eth0) is bound to a local interface, not globally routable.
    if getattr(parsed, "scope_id", None) is not None:
        return True
    # An IPv6 address that embeds an IPv4 one (::ffff:a.b.c.d, well-known NAT64
    # 64:ff9b::/96) reaches that IPv4 address: judge the embedded one.
    mapped = getattr(parsed, "ipv4_mapped", None)
    if mapped is None and getattr(parsed, "version", 4) == 6:
        if parsed in _NAT64_PREFIX:
            mapped = ip_address(int(parsed) & 0xFFFFFFFF)
        elif any(parsed in prefix for prefix in _NON_GLOBAL_V6_TRANSITION_PREFIXES):
            return True
    if mapped is not None:
        parsed = mapped
    if parsed.version == 4 and any(
        parsed in prefix for prefix in _NON_GLOBAL_V4_PREFIXES
    ):
        return True
    return (
        # Not globally routable: also covers 100.64.0.0/10 (shared address
        # space), which is_private misses.
        not parsed.is_global
        or parsed.is_private
        or parsed.is_loopback
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_reserved
        or parsed.is_unspecified
    )


def build_pinned_connector(
    aiohttp_module: Any,
    url: str,
    resolved_ips: list[str] | None,
) -> Any | None:
    """Build an aiohttp TCPConnector pinned to pre-validated IPs.

    Returns None only when there is nothing to pin (``resolved_ips`` is None
    or empty, i.e. private URLs are explicitly allowed). When addresses were
    validated, failing to pin them raises instead of falling back to an
    unpinned connection, which would re-resolve DNS at connect time.
    """
    if not resolved_ips:
        return None
    if not hasattr(aiohttp_module, "TCPConnector"):
        raise RuntimeError("aiohttp TCPConnector unavailable: cannot pin validated addresses")
    parsed = urlparse(url)
    if not parsed.hostname:
        raise ValueError(f"URL has no hostname to pin: {url}")
    return aiohttp_module.TCPConnector(
        resolver=PinnedResolver({parsed.hostname: resolved_ips}),
        ttl_dns_cache=0,
    )
