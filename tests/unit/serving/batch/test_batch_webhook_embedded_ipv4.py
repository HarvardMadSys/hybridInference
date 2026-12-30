"""Batch webhooks refuse IPv4 carried in IPv6 exactly as they refuse the IPv4 address.

``::169.254.169.254``, ``64:ff9b::10.0.0.5`` (NAT64) and their kin are "global"
to ``ipaddress`` and have no ``ipv4_mapped``. Each of the three checks -- the
URL when it is saved, its resolution, every redirect hop and every socket --
must still see the address they reach. Names resolve through a stand-in and no
socket is opened for a refused address.
"""

from __future__ import annotations

import socket

import pytest

from serving.batch import webhooks

#: IPv6 spellings of an internal or metadata IPv4 address.
EMBEDDED_INSIDE = [
    "::169.254.169.254",  # IPv4-compatible, to metadata
    "::10.0.0.5",
    "::ffff:0:10.0.0.5",  # IPv4-translated
    "64:ff9b::169.254.169.254",  # NAT64 well-known prefix
    "64:ff9b::169.254.0.23",
    "64:ff9b::10.0.0.5",
    "64:ff9b:1::a00:5",  # RFC 8215 local-use NAT64
    "2002:a9fe:a9fe::1",  # 6to4 of 169.254.169.254
    "2002:a00:5::1",  # 6to4 of 10.0.0.5
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
]

#: The checks share one address predicate, which the saved-URL test tries on every
#: spelling; the others need only show that they ask it.
ONE_PER_CHECK = ["::169.254.169.254", "64:ff9b::10.0.0.5"]

PUBLIC_IPV6 = ["2606:4700::6810:84e5", "64:ff9b::808:808", "2002:808:808::1"]


def _addr_info(address: str) -> tuple:
    if ":" in address:
        return (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 443, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))


@pytest.mark.parametrize("address", EMBEDDED_INSIDE)
def test_an_embedded_internal_literal_is_refused_when_saved(address):
    with pytest.raises(webhooks.WebhookTargetRefused):
        webhooks.check_url(f"https://[{address}]/hook", allow_private=False)


@pytest.mark.parametrize("address", ["fec0::1", "fec0::10.0.0.5", "5f00::1"])
def test_a_site_local_or_special_purpose_literal_is_refused_when_saved(address):
    """``ipaddress`` counts these IPv6 ranges as global; the webhook guard does not."""
    with pytest.raises(webhooks.WebhookTargetRefused):
        webhooks.check_url(f"https://[{address}]/hook", allow_private=False)


@pytest.mark.parametrize("address", ["::169.254.169.254", "64:ff9b::169.254.169.254"])
def test_embedded_metadata_stays_refused_with_private_targets_allowed(address):
    with pytest.raises(webhooks.WebhookTargetRefused):
        webhooks.check_url(f"http://[{address}]/hook", allow_private=True)


@pytest.mark.parametrize("address", PUBLIC_IPV6)
def test_a_public_ipv6_literal_is_accepted(address):
    assert webhooks.check_url(f"https://[{address}]/hook", allow_private=False)


def test_a_metadata_host_name_is_refused():
    with pytest.raises(webhooks.WebhookTargetRefused):
        webhooks.check_url("https://metadata.tencentyun.com/latest", allow_private=False)


@pytest.mark.parametrize("address", ONE_PER_CHECK)
async def test_a_name_resolving_to_an_embedded_internal_address_is_refused(monkeypatch, address):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [_addr_info(address)])
    with pytest.raises(webhooks.WebhookTargetRefused):
        await webhooks.check_resolves_public("https://inside.example.com/h", allow_private=False)


@pytest.mark.parametrize("address", ONE_PER_CHECK)
def test_the_socket_guard_refuses_an_embedded_internal_address(monkeypatch, address):
    def no_socket(*args, **kwargs):
        raise AssertionError("a socket must not be created for a refused address")

    monkeypatch.setattr(socket, "socket", no_socket)
    guard = webhooks.guarded_socket(allow_private=False)
    with pytest.raises(OSError):
        guard(_addr_info(address))


@pytest.mark.parametrize("address", ["::169.254.169.254", "64:ff9b::a9fe:a9fe", "::ffff:0.0.0.0"])
def test_the_socket_guard_refuses_metadata_and_unspecified_with_private_allowed(
    monkeypatch, address
):
    def no_socket(*args, **kwargs):
        raise AssertionError("a socket must not be created for a refused address")

    monkeypatch.setattr(socket, "socket", no_socket)
    with pytest.raises(OSError):
        webhooks.guarded_socket(allow_private=True)(_addr_info(address))


@pytest.mark.parametrize("address", PUBLIC_IPV6)
def test_the_socket_guard_lets_a_public_ipv6_address_through(monkeypatch, address):
    # Asked for, not opened: a machine without IPv6 has no such socket.
    monkeypatch.setattr(socket, "socket", lambda **wanted: wanted)

    sock = webhooks.guarded_socket(allow_private=False)(_addr_info(address))

    assert sock == {"family": socket.AF_INET6, "type": socket.SOCK_STREAM, "proto": 6}
