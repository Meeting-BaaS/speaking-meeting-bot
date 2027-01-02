"""utils.ssrf: address classification and DNS-pinning checks for outbound URLs."""

import asyncio

import pytest

from utils.ssrf import PinnedResolver, is_private_ip


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.32.0.1",
        "172.16.28.9",
        "192.168.1.46",
        "169.254.169.254",
        "100.64.1.5",  # shared address space (100.64.0.0/10)
        "100.127.255.254",
        "0.0.0.0",
        "0.1.2.3",
        "192.0.2.1",
        "198.18.0.1",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "fc00::1",
        "fd00::1",
        "fe80::1",
        "ff02::1",
        "100::1",
        "2001:db8::1",
        "::ffff:127.0.0.1",
        "::ffff:100.64.1.5",
        "::ffff:169.254.169.254",
        "::127.0.0.1",  # IPv4-compatible IPv6 (::/96)
        "::8.8.8.8",  # IPv4-compatible IPv6 (::/96, deprecated)
        "::ffff:0:127.0.0.1",  # IPv4-translated IPv6 (::ffff:0:0:0/96)
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
        "64:ff9b::6440:0105",  # NAT64 of 100.64.1.5
        "64:ff9b:1::8.8.8.8",  # local-use NAT64 (64:ff9b:1::/48)
        "2002:7f00:0001::",  # 6to4 (2002::/16)
        "2001:0000:4136:e378:8000:63bf:3fff:fdd2",  # Teredo (2001::/32)
        "fec0::1",  # site-local (fec0::/10, deprecated)
        "192.88.99.1",  # 6to4 relay anycast (192.88.99.0/24)
        "::ffff:192.88.99.1",
        "fe80::1%eth0",  # zone-qualified link-local
        "::ffff:8.8.8.8%eth0",  # zone-qualified IPv4-mapped
        "64:ff9b::8.8.8.8%eth0",  # zone-qualified NAT64
    ],
)
def test_refuses_non_public_addresses(address: str) -> None:
    assert is_private_ip(address)


@pytest.mark.parametrize(
    "address",
    [
        "8.8.8.8",
        "51.159.0.1",
        "2001:4860:4860::8888",
        "::ffff:8.8.8.8",
        "64:ff9b::808:808",
    ],
)
def test_allows_public_addresses(address: str) -> None:
    assert not is_private_ip(address)


def test_hostname_raises() -> None:
    with pytest.raises(ValueError):
        is_private_ip("example.com")


def test_pinned_resolver_matches_case_insensitively_and_rejects_other_hosts() -> None:
    resolver = PinnedResolver({"Example.COM": ["93.184.216.34"]})
    resolved = asyncio.run(resolver.resolve("example.com", 443))
    assert resolved[0]["host"] == "93.184.216.34"
    with pytest.raises(OSError):
        asyncio.run(resolver.resolve("other.example.com", 443))


def test_pinned_connector_refuses_to_fall_back_unpinned() -> None:
    from utils.ssrf import build_pinned_connector

    class NoConnector:
        pass

    assert build_pinned_connector(NoConnector, "https://example.com/", None) is None
    with pytest.raises(RuntimeError):
        build_pinned_connector(NoConnector, "https://example.com/", ["93.184.216.34"])
