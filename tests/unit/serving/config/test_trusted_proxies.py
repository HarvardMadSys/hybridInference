"""Tests for trusted_proxies and trusted_cloudflare_networks configuration."""

from __future__ import annotations

import ipaddress

import pytest

from serving.config.settings import Settings


def test_trusted_proxies_valid_cidrs_from_string():
    """Comma-separated string is parsed into networks."""
    s = Settings(trusted_proxies="172.16.0.0/12,10.0.0.0/8,fd00::/8")
    assert len(s.trusted_proxies_parsed) == 3


def test_trusted_proxies_empty_by_default():
    s = Settings()
    assert s.trusted_proxies == ""
    assert s.trusted_proxies_parsed == ()
    assert s.trusted_direct_client_parsed == ()
    assert s.trusted_cloudflare_networks == ""
    assert s.trusted_cloudflare_parsed == ()
    assert s.trust_proxy_headers is False
    assert s.trust_cloudflare_headers is False
    assert s.trust_x_real_ip is False


def test_trusted_direct_client_networks_parse():
    s = Settings(trusted_direct_client_networks="10.42.0.0/16,fd00:42::/64")
    assert s.trusted_direct_client_parsed == (
        ipaddress.ip_network("10.42.0.0/16"),
        ipaddress.ip_network("fd00:42::/64"),
    )


def test_forwarding_trust_flags_are_typed_settings():
    s = Settings(
        trust_proxy_headers=True,
        trust_cloudflare_headers=True,
        trusted_cloudflare_networks="172.16.0.0/12",
        trust_x_real_ip=True,
    )
    assert s.trust_proxy_headers is True
    assert s.trust_cloudflare_headers is True
    assert s.trust_x_real_ip is True


@pytest.mark.parametrize(
    ("flags", "match"),
    [
        pytest.param(
            {"trust_cloudflare_headers": True, "trusted_cloudflare_networks": "172.16.0.0/12"},
            "TRUST_CLOUDFLARE_HEADERS requires TRUST_PROXY_HEADERS",
            id="cloudflare-requires-master-switch",
        ),
        pytest.param(
            {"trust_proxy_headers": True, "trust_cloudflare_headers": True},
            "TRUST_CLOUDFLARE_HEADERS requires TRUSTED_CLOUDFLARE_NETWORKS",
            id="cloudflare-requires-authorized-networks",
        ),
        pytest.param(
            {"trust_x_real_ip": True},
            "TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS",
            id="x-real-ip-requires-master-switch",
        ),
    ],
)
def test_a_trust_flag_without_what_it_requires_fails(flags, match):
    with pytest.raises(ValueError, match=match):
        Settings(**flags)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("trusted_proxies", "not-a-cidr", id="proxies-invalid-cidr"),
        # A host address must not silently widen an authorized proxy range.
        pytest.param("trusted_proxies", "172.19.0.2/24", id="proxies-unaligned-network"),
        pytest.param("trusted_cloudflare_networks", "not-a-cidr", id="cloudflare-invalid-cidr"),
        # A host address must not silently widen Cloudflare authorization.
        pytest.param(
            "trusted_cloudflare_networks", "172.19.0.2/24", id="cloudflare-unaligned-network"
        ),
        pytest.param(
            "trusted_direct_client_networks", "not-a-cidr", id="direct-client-invalid-cidr"
        ),
    ],
)
def test_an_invalid_network_entry_fails(field, value):
    with pytest.raises(ValueError, match=f"{field} entry"):
        Settings(**{field: value})


@pytest.mark.parametrize(
    ("value", "networks"),
    [
        # An empty TRUSTED_PROXIES env var, as operators write it in .env,
        # produces no trusted networks.
        pytest.param("", 0, id="empty"),
        # Whitespace is handled in env var parsing.
        pytest.param(" 172.16.0.0/12 , 10.0.0.0/8 ", 2, id="whitespace"),
    ],
)
def test_trusted_proxies_env_var(monkeypatch, value, networks):
    monkeypatch.setenv("TRUSTED_PROXIES", value)
    s = Settings()
    assert len(s.trusted_proxies_parsed) == networks


def test_both_settings_from_env(monkeypatch):
    """Both trusted_proxies and trusted_cloudflare_networks from env."""
    monkeypatch.setenv("TRUSTED_PROXIES", "172.16.0.0/12")
    monkeypatch.setenv("TRUSTED_CLOUDFLARE_NETWORKS", "10.0.0.0/8")
    s = Settings()
    assert len(s.trusted_proxies_parsed) == 1
    assert len(s.trusted_cloudflare_parsed) == 1
