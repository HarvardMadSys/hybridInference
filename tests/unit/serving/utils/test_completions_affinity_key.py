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
def test_anonymous_ipv6_uses_slash_64_prefix():
    """IPv6 anonymous clients key on the /64 rather than the exact address."""
    assert _derive_affinity_key(None, "2001:db8:abcd:1234::5") == "ip:2001:db8:abcd:1234::/64"
