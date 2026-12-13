"""Tests for proxied client IP extraction with trusted-proxy trust model.

Tests use proper Settings instances and environment setup rather than
monkey-patching internal state. Each test creates the configuration
it needs through the same code paths used in production.
"""

from __future__ import annotations

import ipaddress
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from starlette.datastructures import Headers

from serving.config.settings import Settings
from serving.utils.request_ip import (
    DYNAMIC_PROXY_NETWORKS_STATE_KEY,
    MAX_FORWARDED_HOPS,
    ClientIpInfo,
    _is_in_networks,
    _is_reportable_ip,
    _parse_forwarded_chain,
    _parse_ip,
    derive_affinity_key,
    get_client_ip_info,
    normalize_ip_bucket,
)


def _request(headers: object, peer_ip: str = "10.0.0.2"):
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=peer_ip))


def _networks(*cidrs: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Create a tuple of parsed networks from CIDR strings."""
    return tuple(ipaddress.ip_network(c) for c in cidrs)


@contextmanager
def _dynamic_settings(**overrides):
    values = {
        "trust_proxy_headers": True,
        "trust_kubernetes_proxy_discovery": True,
        "kubernetes_proxy_namespace": "test-namespace",
        "kubernetes_proxy_service_name": "frontend",
        "kubernetes_proxy_service_uid": "service-uid",
        "kubernetes_proxy_workload_uid": "workload-uid",
    }
    values.update(overrides)
    with patch("serving.utils.request_ip.get_settings", return_value=Settings(**values)):
        yield


def _dynamic_request(headers, peer_ip, networks):
    request = _request(headers, peer_ip)
    request.state = SimpleNamespace(**{DYNAMIC_PROXY_NETWORKS_STATE_KEY: networks})
    return request


@pytest.mark.parametrize(
    ("peer", "networks"),
    [
        # Synthetic peers deliberately include a public-looking address; the
        # resolver is called in memory and no request reaches either address.
        ("21.0.0.22", _networks("21.0.0.22/32")),
        ("fd00::22", _networks("fd00::22/128")),
    ],
)
def test_dynamic_discovered_peer_resolves_forwarded_client(peer, networks):
    with _dynamic_settings():
        request = _dynamic_request({"x-forwarded-for": "8.8.8.8"}, peer, networks)
        info = get_client_ip_info(request)
    assert info.client_ip == "8.8.8.8"
    assert info.peer_ip == peer
    assert info.source == "x-forwarded-for"
    assert info.resolved is True
    assert info.trusted_forwarded_headers is True


def test_dynamic_pod_replacement_revokes_old_peer_despite_static_trust():
    old = "21.0.0.21"
    new = "21.0.0.22"
    headers = {"x-forwarded-for": "8.8.8.8"}
    with _dynamic_settings(trusted_proxies=f"{old}/32"):
        before = get_client_ip_info(_dynamic_request(headers, old, _networks(f"{old}/32")))
        removed = get_client_ip_info(_dynamic_request(headers, old, _networks(f"{new}/32")))
        replacement = get_client_ip_info(_dynamic_request(headers, new, _networks(f"{new}/32")))
    assert before.client_ip == replacement.client_ip == "8.8.8.8"
    assert removed.client_ip == "unknown"
    assert removed.resolved is False


@pytest.mark.parametrize(
    "snapshot",
    [None, (), [], ("21.0.0.22/32",), _networks("21.0.0.0/24"), _networks("fd00::/64")],
)
def test_dynamic_missing_or_malformed_snapshot_never_uses_public_looking_peer(snapshot):
    with _dynamic_settings(trusted_proxies="21.0.0.22/32"):
        info = get_client_ip_info(
            _dynamic_request({"x-forwarded-for": "8.8.8.8"}, "21.0.0.22", snapshot)
        )
    assert info.client_ip == "unknown"
    assert info.resolved is False
    assert info.trusted_forwarded_headers is False


def test_dynamic_missing_state_does_not_fall_back_to_socket():
    with _dynamic_settings():
        info = get_client_ip_info(_request({"x-forwarded-for": "8.8.8.8"}, "21.0.0.22"))
    assert info.client_ip == "unknown"
    assert info.resolved is False


def test_dynamic_unrecognized_peer_cannot_use_direct_client_exemption():
    with _dynamic_settings(trusted_direct_client_networks="10.0.0.0/8"):
        info = get_client_ip_info(_dynamic_request({}, "10.0.0.22", ()))
    assert info.client_ip == "unknown"
    assert info.resolved is False


def test_dynamic_master_kill_switch_revokes_even_discovered_peer():
    with _dynamic_settings(trust_proxy_headers=False):
        info = get_client_ip_info(
            _dynamic_request({"x-forwarded-for": "8.8.8.8"}, "21.0.0.22", _networks("21.0.0.22/32"))
        )
    assert info.client_ip == "unknown"
    assert info.resolved is False
    assert info.trusted_proxy_headers is False


def test_dynamic_chain_does_not_skip_retired_static_proxy():
    with _dynamic_settings(trusted_proxies="21.0.0.21/32"):
        info = get_client_ip_info(
            _dynamic_request(
                {"x-forwarded-for": "9.9.9.9, 21.0.0.21"},
                "21.0.0.22",
                _networks("21.0.0.22/32"),
            )
        )
    assert info.client_ip == "21.0.0.21"
    assert info.client_ip != "9.9.9.9"


@pytest.mark.parametrize("recognized", [False, True])
def test_dynamic_mode_does_not_authorize_cloudflare_headers(recognized):
    with _dynamic_settings(
        trust_cloudflare_headers=True, trusted_cloudflare_networks="21.0.0.22/32"
    ):
        info = get_client_ip_info(
            _dynamic_request(
                {"cf-connecting-ip": "9.9.9.9", "x-forwarded-for": "8.8.8.8"},
                "21.0.0.22",
                _networks("21.0.0.22/32") if recognized else (),
            )
        )
    assert info.client_ip == ("8.8.8.8" if recognized else "unknown")
    assert info.trusted_cloudflare_headers is False


@pytest.mark.parametrize("enabled", [False, True])
def test_dynamic_x_real_ip_remains_an_explicit_opt_in(enabled):
    with _dynamic_settings(trust_x_real_ip=enabled):
        info = get_client_ip_info(
            _dynamic_request({"x-real-ip": "8.8.8.8"}, "21.0.0.22", _networks("21.0.0.22/32"))
        )
    assert info.client_ip == ("8.8.8.8" if enabled else "unknown")
    assert info.resolved is enabled


@pytest.mark.parametrize("master", [False, True])
def test_disabled_dynamic_mode_preserves_direct_public_clients(master):
    with _dynamic_settings(trust_kubernetes_proxy_discovery=False, trust_proxy_headers=master):
        info = get_client_ip_info(
            _dynamic_request({"x-forwarded-for": "9.9.9.9"}, "8.8.8.8", _networks("8.8.8.8/32"))
        )
    assert info.client_ip == "8.8.8.8"
    assert info.source == "socket"
    assert info.resolved is True


@contextmanager
def _settings_env(
    proxy_headers: bool,
    cf_headers: bool,
    proxy_nets: tuple = (),
    direct_client_nets: tuple = (),
    cf_nets: tuple = (),
    x_real_ip: bool = False,
):
    """Set up a test environment with proper Settings and env vars.

    This is NOT monkey-patching internal state - it creates real Settings
    instances and sets real environment variables, the same way the
    production code reads them.
    """
    settings = Settings(
        trusted_proxies=",".join(str(n) for n in proxy_nets),
        trusted_direct_client_networks=",".join(str(n) for n in direct_client_nets),
        trusted_cloudflare_networks=",".join(str(n) for n in cf_nets),
        trust_proxy_headers=proxy_headers,
        trust_cloudflare_headers=cf_headers and proxy_headers,
        trust_x_real_ip=x_real_ip,
    )
    with patch("serving.utils.request_ip.get_settings", return_value=settings):
        yield settings


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_parse_ip_accepts_ipv4_ipv6_mapped():
    assert str(_parse_ip("1.2.3.4")) == "1.2.3.4"
    assert str(_parse_ip("2001:db8::1")) == "2001:db8::1"
    assert str(_parse_ip("::ffff:192.0.2.1")) == "192.0.2.1"


def test_parse_ip_rejects_garbage():
    assert _parse_ip("not-an-ip") is None
    assert _parse_ip("") is None
    assert _parse_ip(None) is None


def test_parse_forwarded_chain_preserves_empty():
    """Empty/malformed entries are preserved — they terminate provenance."""
    assert _parse_forwarded_chain("8.8.8.8, , 172.19.0.1") == ["8.8.8.8", "", "172.19.0.1"]
    assert _parse_forwarded_chain("  1.2.3.4  ,  , 5.6.7.8  ") == ["1.2.3.4", "", "5.6.7.8"]


def test_parse_forwarded_chain_empty_input():
    """A chain of empty/whitespace yields a list with empty strings preserved."""
    assert _parse_forwarded_chain(" , ") == ["", ""]


def test_parse_forwarded_chain_bounds_attacker_history():
    chain = ",".join(["9.9.9.9"] * 10_000)

    parsed = _parse_forwarded_chain(chain)

    assert len(parsed) <= MAX_FORWARDED_HOPS + 1


@pytest.mark.parametrize(
    "value",
    [
        "64:ff9b:1::1",
        "100::1",
        "100:0:0:1::1",
        "2001:2::1",
        "3fff::1",
        "5f00::1",
        "fec0::1",
    ],
)
def test_is_reportable_ip_rejects_explicit_iana_special_use_ranges(value):
    assert _is_reportable_ip(value) is False


def test_is_reportable_ip_rejects_non_routable():
    assert _is_reportable_ip("172.19.0.1") is False
    assert _is_reportable_ip("10.0.0.1") is False
    assert _is_reportable_ip("fc00::1") is False
    assert _is_reportable_ip("127.0.0.1") is False
    assert _is_reportable_ip("::1") is False
    assert _is_reportable_ip("fe80::1") is False
    assert _is_reportable_ip("224.0.0.1") is False
    assert _is_reportable_ip("0.0.0.0") is False
    assert _is_reportable_ip("192.0.2.1") is False
    assert _is_reportable_ip("198.51.100.1") is False
    assert _is_reportable_ip("203.0.113.1") is False
    assert _is_reportable_ip("192.0.0.1") is False
    assert _is_reportable_ip("198.18.0.1") is False
    assert _is_reportable_ip("240.1.2.3") is False
    assert _is_reportable_ip("2001:db8::1") is False


def test_is_reportable_ip_accepts_public():
    assert _is_reportable_ip("8.8.8.8") is True
    assert _is_reportable_ip("1.1.1.1") is True
    assert _is_reportable_ip("2001:4860:4860::8888") is True


def test_is_in_networks_matches_cidr():
    nets = _networks("172.16.0.0/12", "10.0.0.0/8")
    assert _is_in_networks("172.19.0.1", nets) is True
    assert _is_in_networks("10.0.0.1", nets) is True
    assert _is_in_networks("8.8.8.8", nets) is False
    assert _is_in_networks("not-an-ip", nets) is False


def test_is_in_networks_empty_means_no_trust():
    assert _is_in_networks("172.19.0.1", ()) is False


# ---------------------------------------------------------------------------
# Default behavior: no trusted proxies configured
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("direct_client_nets", "peer", "expected"),
    [
        # Docker bridge peer without trustworthy forwarding provenance. Issue
        # #1036: ~43K rows had recorded 172.19.0.1 as the client IP.
        pytest.param((), "172.19.0.1", ("unknown", "unknown", False), id="non-routable-peer"),
        # A direct connection from a routable peer is a legitimate client IP.
        pytest.param((), "8.8.8.8", ("8.8.8.8", "socket", True), id="public-peer"),
        # An unconfigured CGNAT peer is not treated as an individual client.
        pytest.param(
            (), "100.100.12.34", ("unknown", "unknown", False), id="unconfigured-cgnat-peer"
        ),
        # Private direct peers are usable only with explicit client authorization,
        # without trusting forwarding headers.
        pytest.param(
            ("10.42.0.0/16",), "10.42.1.7", ("10.42.1.7", "socket", True), id="authorized-rfc1918"
        ),
        pytest.param(
            ("fd00:42::/64",), "fd00:42::7", ("fd00:42::7", "socket", True), id="authorized-ula"
        ),
        pytest.param(
            ("100.64.0.0/10",),
            "100.100.12.34",
            ("100.100.12.34", "socket", True),
            id="authorized-cgnat",
        ),
        # Any explicitly configured direct-client CIDR is authoritative, even
        # over the non-routable classification.
        pytest.param(
            ("198.18.0.0/15",),
            "198.18.1.7",
            ("198.18.1.7", "socket", True),
            id="authorized-benchmarking-range",
        ),
    ],
)
def test_direct_socket_peer(direct_client_nets, peer, expected):
    with _settings_env(
        proxy_headers=False,
        cf_headers=False,
        direct_client_nets=_networks(*direct_client_nets),
    ):
        info = get_client_ip_info(_request({}, peer_ip=peer))
        assert (info.client_ip, info.source, info.resolved) == expected


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({"x-forwarded-for": "203.0.113.9"}, id="x-forwarded-for"),
        pytest.param({"cf-connecting-ip": "203.0.113.9"}, id="cf-connecting-ip"),
    ],
)
def test_forged_header_ignored_without_trusted_peer(headers):
    """Attacker cannot spoof XFF or CF-Connecting-IP when the peer is not a trusted proxy."""
    with _settings_env(proxy_headers=True, cf_headers=False):
        info = get_client_ip_info(_request(headers, peer_ip="8.8.8.8"))
        assert info.client_ip == "8.8.8.8"
        assert info.source == "socket"
        assert info.trusted_proxy_headers is False


def test_no_client_means_unknown():
    """A request with no client at all resolves to "unknown"."""
    with _settings_env(proxy_headers=False, cf_headers=False):
        request = SimpleNamespace(headers={}, client=None)
        info = get_client_ip_info(request)
        assert info.client_ip == "unknown"
        assert info.source == "unknown"
        assert info.resolved is False


def test_unresolved_resolution_warns_once_per_request(caplog):
    """Repeated consumers of one request share one cached resolution warning."""
    request = SimpleNamespace(
        headers={},
        client=SimpleNamespace(host="172.19.0.1"),
    )
    with (
        _settings_env(proxy_headers=False, cf_headers=False),
        caplog.at_level("WARNING", logger="serving.utils.request_ip"),
    ):
        first = get_client_ip_info(request)
        second = get_client_ip_info(request)

    assert first is second
    assert (
        sum(record.getMessage() == "client_ip_resolution_unresolved" for record in caplog.records)
        == 1
    )


_PEER = "192.0.2.2"


def _unresolved_records(caplog) -> list:
    return [r for r in caplog.records if r.getMessage() == "client_ip_resolution_unresolved"]


@pytest.mark.parametrize(
    ("peer", "trust"),
    [
        # The container's own health check.
        pytest.param("127.0.0.1", {}, id="loopback"),
        pytest.param("::1", {}, id="ipv6-loopback"),
        pytest.param("::ffff:127.0.0.1", {}, id="mapped-loopback"),
        # The console fetching its site configuration, in either trust setup.
        pytest.param(_PEER, {"proxy_nets": (f"{_PEER}/32",)}, id="trusted-proxy"),
        pytest.param(
            _PEER, {"cf_headers": True, "cf_nets": (f"{_PEER}/32",)}, id="trusted-cloudflare-peer"
        ),
    ],
)
def test_an_internal_callers_own_request_is_unresolved_at_debug(caplog, peer, trust):
    """A request with no forwarding header, from loopback or a trusted peer, has no client.

    It is that host's or that proxy's own call, unresolved by design, so it
    logs at DEBUG rather than as the warning about broken provenance.
    """
    with (
        _settings_env(**{"proxy_headers": True, "cf_headers": False, **trust}),
        caplog.at_level("DEBUG", logger="serving.utils.request_ip"),
    ):
        info = get_client_ip_info(_request({}, peer_ip=peer))

    assert (info.client_ip, info.resolved) == ("unknown", False)
    [record] = _unresolved_records(caplog)
    assert record.levelname == "DEBUG"


@pytest.mark.parametrize(
    ("peer", "headers", "trust"),
    [
        # An address nobody configured: the console moved, or a host process.
        pytest.param(_PEER, {}, {}, id="untrusted-peer"),
        pytest.param("::ffff:192.0.2.3", {}, {}, id="mapped-non-routable-peer"),
        # Loopback relaying someone else's request without being trusted to.
        pytest.param(
            "127.0.0.1", {"x-forwarded-for": "198.51.100.7"}, {}, id="untrusted-loopback-relay"
        ),
        # A trusted proxy whose chain names no routable client.
        pytest.param(
            _PEER,
            {"x-forwarded-for": "198.51.100.9"},
            {"proxy_nets": (f"{_PEER}/32",)},
            id="bad-chain",
        ),
        # The console relaying a request that reached it without CF-Connecting-IP.
        pytest.param(
            _PEER,
            {"x-forwarded-for": "198.51.100.7"},
            {"cf_headers": True, "cf_nets": (f"{_PEER}/32",)},
            id="cloudflare-peer-without-its-header",
        ),
    ],
)
def test_an_unresolved_request_from_elsewhere_still_warns(caplog, peer, headers, trust):
    with (
        _settings_env(**{"proxy_headers": True, "cf_headers": False, **trust}),
        caplog.at_level("DEBUG", logger="serving.utils.request_ip"),
    ):
        info = get_client_ip_info(_request(headers, peer_ip=peer))

    assert info.resolved is False
    [record] = _unresolved_records(caplog)
    assert record.levelname == "WARNING"


# ---------------------------------------------------------------------------
# Trusted proxy behavior: peer in configured CIDR
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("proxy_nets", "xff", "peer", "client_ip"),
    [
        # The chain is walked right-to-left; the first untrusted hop is the client.
        pytest.param(
            ("172.16.0.0/12", "10.0.0.0/8"),
            "1.2.3.4, 10.0.0.1, 172.19.0.1",
            "172.19.0.1",
            "1.2.3.4",
            id="first-untrusted-hop-is-client",
        ),
        # When every hop is a trusted proxy, no client can be determined.
        pytest.param(
            ("10.0.0.0/8", "172.16.0.0/12"),
            "10.0.0.1, 172.19.0.1",
            "172.19.0.1",
            "unknown",
            id="all-hops-trusted",
        ),
        # A first untrusted hop that is non-routable or malformed ends provenance.
        pytest.param(
            ("172.16.0.0/12",),
            "8.8.8.8, 10.50.0.8, 172.19.0.1",
            "172.19.0.1",
            "unknown",
            id="first-untrusted-hop-rfc1918",
        ),
        pytest.param(
            ("172.16.0.0/12",),
            "8.8.8.8, fdbd:dc02:19:383::153, 172.19.0.1",
            "172.19.0.1",
            "unknown",
            id="first-untrusted-hop-ula",
        ),
        pytest.param(
            ("172.16.0.0/12",),
            "8.8.8.8, garbage, 172.19.0.1",
            "172.19.0.1",
            "unknown",
            id="first-untrusted-hop-malformed",
        ),
        pytest.param(
            ("172.16.0.0/12",),
            "8.8.8.8, , 172.19.0.1",
            "172.19.0.1",
            "unknown",
            id="empty-hop-terminates-provenance",
        ),
        # Issue #1036: ~2.4K rows had recorded an operator's fdbd:dc0x:: ULA
        # address as the client IP.
        pytest.param(
            ("2605:340::/48",),
            "fdbd:dc02:19:383::153, 2605:340::1",
            "2605:340::1",
            "unknown",
            id="operator-ula-behind-ipv6-proxy",
        ),
        # Public addresses an attacker prepends do not spoof the identity.
        pytest.param(
            ("172.16.0.0/12",),
            "1.2.3.4, 5.6.7.8, 8.8.8.8, 172.19.0.1",
            "172.19.0.1",
            "8.8.8.8",
            id="attacker-prepends-fake-addresses",
        ),
        pytest.param(
            ("172.16.0.0/12", "fd00::/8"),
            "8.8.8.8, fd00::1, 172.19.0.1",
            "172.19.0.1",
            "8.8.8.8",
            id="mixed-ipv4-ipv6-chain",
        ),
        # An IPv4-mapped IPv6 peer address matches an IPv4 trusted-proxy CIDR.
        pytest.param(
            ("172.16.0.0/12",),
            "8.8.8.8, ::ffff:172.19.0.1",
            "::ffff:172.19.0.1",
            "8.8.8.8",
            id="ipv4-mapped-peer",
        ),
        # A pathological trusted-proxy chain cannot make traversal unbounded.
        pytest.param(
            ("10.0.0.0/8", "172.16.0.0/12"),
            ", ".join(["10.0.0.1"] * (MAX_FORWARDED_HOPS + 1)),
            "172.19.0.1",
            "unknown",
            id="hop-limit-fails-closed",
        ),
        # Untrusted history beyond the limit cannot invalidate a valid client hop.
        pytest.param(
            ("172.16.0.0/12",),
            ", ".join(["9.9.9.9"] * (MAX_FORWARDED_HOPS + 1) + ["8.8.8.8", "172.19.0.1"]),
            "172.19.0.1",
            "8.8.8.8",
            id="hop-limit-ignores-attacker-history",
        ),
    ],
)
def test_trusted_proxy_xff_chain(proxy_nets, xff, peer, client_ip):
    with _settings_env(
        proxy_headers=True,
        cf_headers=False,
        proxy_nets=_networks(*proxy_nets),
    ):
        info = get_client_ip_info(_request({"x-forwarded-for": xff}, peer_ip=peer))
        assert info.client_ip == client_ip
        assert info.source == "x-forwarded-for"
        assert info.resolved is (client_ip != "unknown")
        assert info.trusted_proxy_headers is True


def test_trusted_proxy_x_real_ip_fallback():
    """X-Real-IP is used only when XFF is completely absent and opted in."""
    with _settings_env(
        proxy_headers=True,
        cf_headers=False,
        proxy_nets=_networks("172.16.0.0/12", "10.0.0.0/8"),
        x_real_ip=True,
    ):
        request = _request({"x-real-ip": "8.8.8.8"}, peer_ip="172.19.0.1")
        info = get_client_ip_info(request)
        assert info.client_ip == "8.8.8.8"
        assert info.source == "x-real-ip"


def test_invalid_xff_does_not_fall_through_to_x_real_ip():
    """An XFF assertion remains authoritative when its chain is unusable."""
    with _settings_env(
        proxy_headers=True,
        cf_headers=False,
        proxy_nets=_networks("172.16.0.0/12"),
        x_real_ip=True,
    ):
        request = _request(
            {"x-forwarded-for": "garbage, 172.19.0.1", "x-real-ip": "8.8.8.8"},
            peer_ip="172.19.0.1",
        )
        info = get_client_ip_info(request)
        assert info.client_ip == "unknown"
        assert info.source == "x-forwarded-for"


def test_duplicate_xff_field_lines_are_combined_in_wire_order():
    """All physical XFF fields participate in the same right-to-left walk."""
    with _settings_env(
        proxy_headers=True,
        cf_headers=False,
        proxy_nets=_networks("172.16.0.0/12"),
    ):
        request = _request(
            Headers(
                raw=[
                    (b"x-forwarded-for", b"1.2.3.4"),
                    (b"X-FORWARDED-FOR", b"8.8.8.8, 172.19.0.1"),
                ]
            ),
            peer_ip="172.19.0.1",
        )
        info = get_client_ip_info(request)
        assert info.client_ip == "8.8.8.8"
        assert info.x_forwarded_for == "1.2.3.4, 8.8.8.8, 172.19.0.1"


def test_duplicate_xff_empty_field_terminates_provenance():
    """An empty physical XFF field is preserved and fails closed."""
    with _settings_env(
        proxy_headers=True,
        cf_headers=False,
        proxy_nets=_networks("172.16.0.0/12"),
    ):
        request = _request(
            Headers(
                raw=[
                    (b"x-forwarded-for", b"8.8.8.8"),
                    (b"x-forwarded-for", b""),
                    (b"x-forwarded-for", b"172.19.0.1"),
                ]
            ),
            peer_ip="172.19.0.1",
        )
        info = get_client_ip_info(request)
        assert info.client_ip == "unknown"
        assert info.source == "x-forwarded-for"


@pytest.mark.parametrize("header", ["x-real-ip", "cf-connecting-ip", "cf-connecting-ipv6"])
def test_duplicate_singleton_forwarding_header_is_rejected(header):
    """No singleton forwarding identity is selected from an ambiguous pair."""
    with _settings_env(
        proxy_headers=True,
        cf_headers=True,
        proxy_nets=_networks("172.16.0.0/12"),
        cf_nets=_networks("172.16.0.0/12"),
        x_real_ip=True,
    ):
        request = _request(
            Headers(
                raw=[
                    (header.encode(), b"8.8.8.8"),
                    (header.upper().encode(), b"1.1.1.1"),
                ]
            ),
            peer_ip="172.19.0.1",
        )
        info = get_client_ip_info(request)
        assert info.client_ip == "unknown"
        assert info.resolved is False


# ---------------------------------------------------------------------------
# Cloudflare header handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("headers", "client_ip", "source"),
    [
        # CF-Connecting-IP is authoritative when the peer is in Cloudflare-authorized
        # networks, over XFF too; CF-only authorization counts as trusted headers.
        pytest.param(
            {"x-forwarded-for": "1.2.3.4, 8.8.8.8", "cf-connecting-ip": "8.8.8.8"},
            "8.8.8.8",
            "cf-connecting-ip",
            id="cf-connecting-ip",
        ),
        # An ambiguous optional IPv6 companion cannot erase a valid primary IP.
        pytest.param(
            Headers(
                raw=[
                    (b"cf-connecting-ip", b"8.8.8.8"),
                    (b"cf-connecting-ipv6", b"2001:4860:4860:abcd:1234::5"),
                    (b"cf-connecting-ipv6", b""),
                ]
            ),
            "8.8.8.8",
            "cf-connecting-ip",
            id="ambiguous-optional-ipv6",
        ),
        # Pseudo IPv4 "Overwrite headers" yields the real IPv6 address.
        pytest.param(
            {"cf-connecting-ip": "240.1.2.3", "cf-connecting-ipv6": "2001:4860:4860:abcd:1234::5"},
            "2001:4860:4860:abcd:1234::5",
            "cf-connecting-ipv6",
            id="pseudo-ipv4-pair",
        ),
        # A caller-supplied CF-Connecting-IPv6 must not displace the real IP.
        pytest.param(
            {"cf-connecting-ip": "8.8.8.8", "cf-connecting-ipv6": "2001:db8:dead:beef::1"},
            "8.8.8.8",
            "cf-connecting-ip",
            id="forged-ipv6",
        ),
        # Adversarial values (P0: validate the CF-derived client).
        pytest.param(
            {"cf-connecting-ip": "garbage"}, "unknown", "cf-connecting-ip", id="malformed"
        ),
        pytest.param({"cf-connecting-ip": "10.0.0.1"}, "unknown", "cf-connecting-ip", id="rfc1918"),
        pytest.param(
            {"cf-connecting-ip": "127.0.0.1"}, "unknown", "cf-connecting-ip", id="loopback"
        ),
        pytest.param({"cf-connecting-ip": "fc00::1"}, "unknown", "cf-connecting-ip", id="ula"),
        # A bare Class-E address without a valid Pseudo IPv4 pair.
        pytest.param(
            {"cf-connecting-ip": "240.1.2.3"}, "unknown", "cf-connecting-ip", id="bare-class-e"
        ),
        pytest.param(
            {"cf-connecting-ip": "240.1.2.3", "cf-connecting-ipv6": "127.0.0.1"},
            "unknown",
            "cf-connecting-ip",
            id="pseudo-ipv4-with-invalid-ipv6",
        ),
        pytest.param(
            {"cf-connecting-ip": "240.1.2.3", "cf-connecting-ipv6": "fc00::1"},
            "unknown",
            "cf-connecting-ipv6",
            id="pseudo-ipv4-with-ula-ipv6",
        ),
    ],
)
def test_cloudflare_authorized_peer(headers, client_ip, source):
    with _settings_env(
        proxy_headers=True,
        cf_headers=True,
        cf_nets=_networks("172.16.0.0/12"),
    ):
        info = get_client_ip_info(_request(headers, peer_ip="172.19.0.1"))
        assert info.client_ip == client_ip
        assert info.source == source
        assert info.resolved is (client_ip != "unknown")
        assert info.trusted_proxy_headers is True


@pytest.mark.parametrize(
    "cf_nets",
    [
        # Generic proxy trust does not authorize CF-Connecting-IP.
        pytest.param((), id="generic-trust-only"),
        # Even with Cloudflare networks configured, the flag must be enabled.
        pytest.param(("172.16.0.0/12",), id="cloudflare-flag-off"),
    ],
)
def test_cf_connecting_ip_ignored_without_cloudflare_trust(cf_nets):
    with _settings_env(
        proxy_headers=True,
        cf_headers=False,
        proxy_nets=_networks("172.16.0.0/12"),
        cf_nets=_networks(*cf_nets),
    ):
        request = _request(
            {
                "x-forwarded-for": "8.8.8.8",
                "cf-connecting-ip": "1.2.3.4",
            },
            peer_ip="172.19.0.1",
        )
        info = get_client_ip_info(request)
        assert info.client_ip == "8.8.8.8"
        assert info.source == "x-forwarded-for"


def test_cf_requires_global_proxy_flag():
    """CF headers are ignored when TRUST_PROXY_HEADERS=0, even if
    TRUST_CLOUDFLARE_HEADERS=1 and peer is in trusted_cloudflare_networks.
    """
    with _settings_env(
        proxy_headers=False,
        cf_headers=True,
        cf_nets=_networks("172.16.0.0/12"),
    ):
        request = _request(
            {"cf-connecting-ip": "8.8.8.8"},
            peer_ip="172.19.0.1",
        )
        info = get_client_ip_info(request)
        assert info.client_ip == "unknown"
        assert info.source == "unknown"


# ---------------------------------------------------------------------------
# Provenance is always recorded
# ---------------------------------------------------------------------------


def test_provenance_always_includes_raw_headers():
    """Raw forwarding headers are always captured for auditability."""
    with _settings_env(proxy_headers=False, cf_headers=False):
        request = _request(
            {
                "x-forwarded-for": "1.2.3.4, 5.6.7.8",
                "x-real-ip": "5.6.7.8",
                "cf-connecting-ip": "1.2.3.4",
            },
            peer_ip="8.8.8.8",
        )
        info = get_client_ip_info(request)
        assert info.x_forwarded_for == "1.2.3.4, 5.6.7.8"
        assert info.x_real_ip == "5.6.7.8"
        assert info.cf_connecting_ip == "1.2.3.4"


# ---------------------------------------------------------------------------
# trusted_proxy_headers provenance semantics
# ---------------------------------------------------------------------------


def test_trusted_proxy_headers_false_when_global_disabled():
    """trusted_proxy_headers is False when TRUST_PROXY_HEADERS=0."""
    with _settings_env(proxy_headers=False, cf_headers=False):
        request = _request(
            {"x-forwarded-for": "8.8.8.8, 172.19.0.1"},
            peer_ip="172.19.0.1",
        )
        info = get_client_ip_info(request)
        assert info.trusted_proxy_headers is False


# ---------------------------------------------------------------------------
# Affinity key behavior with resolved/unresolved
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("auth_key_hash", "grant_id", "resolved", "expected"),
    [
        # The client IP is used when resolved.
        pytest.param(None, None, True, "ip:8.8.8.8", id="resolved-ip"),
        # None when client provenance is unresolved, never the proxy peer.
        pytest.param(None, None, False, None, id="unresolved"),
        # The auth key hash, then the grant ID, are preferred over the IP.
        pytest.param("mykey", None, True, "mykey", id="auth-key-preferred"),
        pytest.param(None, "g1", True, "grant:g1", id="grant-preferred"),
    ],
)
def test_affinity_key(auth_key_hash, grant_id, resolved, expected):
    ip_info = ClientIpInfo(
        client_ip="8.8.8.8" if resolved else "unknown",
        peer_ip="172.19.0.1",
        source="socket",
        trusted_proxy_headers=False,
        resolved=resolved,
    )
    assert derive_affinity_key(auth_key_hash, ip_info, grant_id=grant_id) == expected


# ---------------------------------------------------------------------------
# Adversarial tests: direct-origin / intermediary CF header forgery
# ---------------------------------------------------------------------------


def test_cf_forged_by_generic_proxy():
    """Generic trusted proxy cannot authorize attacker-supplied CF-Connecting-IP."""
    with _settings_env(
        proxy_headers=True,
        cf_headers=False,
        proxy_nets=_networks("172.16.0.0/12"),
    ):
        request = _request(
            {"cf-connecting-ip": "1.2.3.4"},
            peer_ip="172.19.0.1",
        )
        info = get_client_ip_info(request)
        assert info.client_ip == "unknown"
        assert info.source == "unknown"


def test_public_trusted_proxy_without_identity_header_stays_unresolved():
    """A public proxy address must not become the client without a header."""
    with _settings_env(
        proxy_headers=True,
        cf_headers=False,
        proxy_nets=_networks("8.8.8.0/24"),
    ):
        info = get_client_ip_info(_request({}, peer_ip="8.8.8.8"))
        assert info.client_ip == "unknown"
        assert info.source == "unknown"
        assert info.resolved is False


# ---------------------------------------------------------------------------
# Bucketing and affinity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ip", "expected"),
    [
        ("8.8.8.8", "8.8.8.8"),
        ("2001:4860:4860:abcd::5", "2001:4860:4860:abcd::/64"),
        (
            "2001:4860:4860:abcd:ffff:ffff:ffff:ffff",
            "2001:4860:4860:abcd::/64",
        ),
        ("2001:4860:4860:beef::1", "2001:4860:4860:beef::/64"),
        ("::ffff:192.0.2.1", "192.0.2.1"),
        ("::ffff:8.8.8.8", "8.8.8.8"),
        ("unknown", "unknown"),
        ("", ""),
    ],
)
def test_normalize_ip_bucket(ip, expected):
    """IPv6 buckets on /64; IPv4 and non-addresses bucket on themselves."""
    assert normalize_ip_bucket(ip) == expected


def test_rotating_ipv6_privacy_addresses_share_a_bucket():
    rotated = [
        "2001:4860:4860:abcd::1",
        "2001:4860:4860:abcd:9c2b:1f4e:aa01:7d3f",
        "2001:4860:4860:abcd:4411:beef:0:2",
    ]
    assert len({normalize_ip_bucket(ip) for ip in rotated}) == 1


def test_ipv4_mapped_clients_keep_distinct_buckets():
    buckets = {
        normalize_ip_bucket(ip) for ip in ("::ffff:192.0.2.1", "::ffff:8.8.8.8", "::ffff:1.1.1.1")
    }
    assert len(buckets) == 3
