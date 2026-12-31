"""utils.ssrf.is_private_ip: every address a caller-supplied URL must not reach."""

import pytest

from utils.ssrf import is_private_ip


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
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "::ffff:100.64.1.5",
        "::ffff:169.254.169.254",
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
        "64:ff9b::6440:0105",  # NAT64 of 100.64.1.5
    ],
)
def test_refuses_non_public_addresses(address: str) -> None:
    assert is_private_ip(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "51.159.0.1", "2001:4860:4860::8888"])
def test_allows_public_addresses(address: str) -> None:
    assert not is_private_ip(address)


def test_hostname_raises() -> None:
    with pytest.raises(ValueError):
        is_private_ip("example.com")
