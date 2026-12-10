from __future__ import annotations

import pytest

from serving.utils.request_ip import ClientIpInfo, derive_affinity_key


def _derive_affinity_key(
    auth_key_hash: str | None,
    client_ip: str,
    *,
    grant_id: str | None = None,
) -> str | None:
    """Thin wrapper over the shared helper every request surface derives its key with."""
    # For backward compat in tests, treat string IP as resolved (unless "unknown")
    ip_info = ClientIpInfo(
        client_ip=client_ip,
        peer_ip="unknown",
        source="test",
        trusted_proxy_headers=False,
        resolved=(client_ip != "unknown"),
    )
    return derive_affinity_key(auth_key_hash, ip_info, grant_id=grant_id)


@pytest.mark.unit
def test_grant_id_never_outranks_a_presented_key():
    assert _derive_affinity_key("abc123", "1.2.3.4", grant_id="grn_7") == "abc123"


@pytest.mark.unit
def test_two_sandboxes_on_one_ip_get_distinct_keys():
    keys = {_derive_affinity_key(None, "1.2.3.4", grant_id=g) for g in ("grn_a", "grn_b")}
    assert len(keys) == 2


@pytest.mark.unit
def test_anonymous_ipv6_uses_slash_64_prefix():
    """IPv6 anonymous clients key on the /64 rather than the exact address."""
    assert _derive_affinity_key(None, "2001:db8:abcd:1234::5") == "ip:2001:db8:abcd:1234::/64"


@pytest.mark.unit
def test_anonymous_ipv6_rotation_keeps_one_affinity_key():
    """Rotating privacy addresses within a /64 must not re-shard sticky routing."""
    keys = {
        _derive_affinity_key(None, ip)
        for ip in (
            "2001:db8:abcd:1234::1",
            "2001:db8:abcd:1234:9c2b:1f4e:aa01:7d3f",
        )
    }
    assert len(keys) == 1


@pytest.mark.unit
def test_affinity_key_unresolved_with_auth_uses_auth():
    """Auth key hash is preferred even when client IP is unresolved."""
    ip_info = ClientIpInfo(
        client_ip="unknown",
        peer_ip="172.19.0.1",
        source="unknown",
        trusted_proxy_headers=False,
        resolved=False,
    )
    assert derive_affinity_key("mykey", ip_info) == "mykey"
