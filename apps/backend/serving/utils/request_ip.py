"""Helpers for extracting a stable client IP from proxied requests.

The single decision point for client identity. Everything downstream — request
logs, per-IP rate limits, the auth-failure blocklist, sticky routing affinity,
and the rows written to ``api_logs`` — reads its answer. See
``docs/operator/trusted-proxies-and-client-ips.md`` for the full trust model.

Security model
--------------

1. **The socket peer is the only initially trustworthy network fact.**
   Forwarding headers (``CF-Connecting-IP``, ``X-Forwarded-For``, etc.) are
   usable only when the immediate peer is in an explicitly configured
   trusted-proxy CIDR set.

2. **Explicit trust only.** Forwarding headers from untrusted peers are
   *never* used — they may be attacker-supplied. The trusted-proxy CIDR set
   defaults to empty, so forwarding headers are never trusted unless the
   operator explicitly opts in.

3. **First untrusted hop terminates provenance.** Within a trusted chain, walk
   right-to-left. Discard only hops explicitly in the trusted-proxy set. The
   first hop that is *not* a trusted proxy **is where provenance terminates**:
   * if it is routable, it is the real client;
   * if it is non-routable or malformed, provenance is **unresolved**.
   Never continue farther left — that would cross the trust boundary and
   consume attacker-controlled values.

4. **Separate Cloudflare trust.** A generic trusted reverse proxy does NOT
   make a client-supplied ``CF-Connecting-IP`` safe. ``CF-Connecting-IP`` is
   trusted only when the immediate peer is in an *additional* explicitly
   configured Cloudflare-authorized network. This network must be configured
   separately from generic trusted proxies.

5. **``"unknown"`` is a legitimate outcome.** If the socket peer is
   non-routable and there is no trustworthy forwarding provenance, the result
   is ``"unknown"`` rather than masquerading an internal address as a client.

6. **Unresolved identity is not recoverable.** When client provenance fails,
   there is no information to distinguish clients behind a shared proxy. The
   proxy IP is useful for diagnosing *where a connection came from*, but it is
   NOT a substitute for *who the client was*. Consumers must handle unresolved
   identity explicitly rather than silently falling back to the proxy address.

``trusted_proxies`` and ``trusted_cloudflare_networks`` are validated at
startup as comma-separated CIDR lists; invalid entries fail configuration.

An opt-in Kubernetes discovery mode replaces static proxy trust with a fresh
per-request tuple of exact Pod addresses supplied by middleware. That mode is
proxy-only: an absent snapshot or unrecognized peer is unresolved, even when
the peer looks public. It never authorizes Cloudflare headers or falls back to
the static proxy list or direct socket identity. The master trust switch still
disables all forwarded identity.
"""

from __future__ import annotations

import functools
import ipaddress
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from serving.config.settings import get_settings
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from fastapi import Request

logger = get_logger(__name__)

# IPv6 clients are routinely delegated a /64 (frequently a /56 or /48), and
# RFC 4941 privacy addresses rotate within it, so a single client can present
# effectively unlimited distinct addresses. Abuse-control and affinity buckets
# therefore collapse IPv6 to its /64 network. IPv4 keeps full-address buckets.
IPV6_BUCKET_PREFIXLEN = 64

# Bound parsing work independently of the server's header-size settings. A
# longer chain is not more trustworthy; it is more likely to contain malformed
# or attacker-controlled history, so provenance fails closed.
MAX_FORWARDED_HOPS = 32

# Cloudflare's Pseudo IPv4 synthetics live in the reserved Class E space. A real
# client address is never drawn from it, so its presence in CF-Connecting-IP is
# what distinguishes a genuine Pseudo IPv4 rewrite from a forged pairing.
PSEUDO_IPV4_NETWORK = ipaddress.ip_network("240.0.0.0/4")

# Non-routable ranges that can never identify a remote client. This is an
# explicit IANA-derived snapshot rather than ``ipaddress.is_private`` /
# ``is_global``: those reclassify special-use ranges across CPython releases,
# so relying on them would make IP resolution depend on the interpreter
# version. Keep this explicit deny set maintained as the registry changes.
_NON_ROUTABLE_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("64:ff9b:1::/48"),
    ipaddress.ip_network("100::/64"),
    ipaddress.ip_network("100:0:0:1::/64"),
    ipaddress.ip_network("2001:2::/48"),
    ipaddress.ip_network("3fff::/20"),
    ipaddress.ip_network("5f00::/16"),
    ipaddress.ip_network("fec0::/10"),
)

_IP_INFO_STATE_KEY = "_hybrid_inference_client_ip_info"
DYNAMIC_PROXY_NETWORKS_STATE_KEY = "_hybrid_inference_dynamic_proxy_networks"


def _dynamic_proxy_networks(
    state: object,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Accept only middleware-provided tuples of exact, discovered Pod addresses.

    A missing or malformed snapshot grants no trust. In particular, a CIDR
    accidentally placed in request state must never authorize a whole subnet.
    Snapshot freshness and Kubernetes identities are checked by the middleware.
    """
    networks = getattr(state, DYNAMIC_PROXY_NETWORKS_STATE_KEY, None)
    if not isinstance(networks, tuple):
        return ()
    if any(
        not isinstance(network, (ipaddress.IPv4Network, ipaddress.IPv6Network))
        or network.prefixlen != network.max_prefixlen
        for network in networks
    ):
        return ()
    return networks


def _header_value(value: object) -> str | None:
    """Return a stripped header value when the request provides a real string."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _header_values(request: Request, name: str) -> list[str]:
    """Return all physical field lines for *name*, preserving empty values.

    Starlette's ``Headers`` is a multidict. Mapping-style ``get`` selects one
    physical field line, which is not sufficient for list-valued forwarding
    headers and makes duplicate singleton headers ambiguous. The fallback keeps
    the resolver usable with the small request doubles used by older callers.
    """
    headers = request.headers
    raw_headers = getattr(headers, "raw", None)
    if raw_headers is not None:
        wanted = name.lower().encode("latin-1")
        values: list[object] = []
        for raw_name, raw_value in raw_headers:
            if (isinstance(raw_name, bytes) and raw_name.lower() == wanted) or (
                isinstance(raw_name, str) and raw_name.lower() == name.lower()
            ):
                values.append(raw_value)
        normalized: list[str] = []
        for value in values:
            if isinstance(value, bytes):
                normalized.append(value.decode("latin-1").strip())
            elif isinstance(value, str):
                normalized.append(value.strip())
        return normalized
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        values = getlist(name)
    else:
        value = headers.get(name)
        values = [] if value is None else [value]
    return [value.strip() for value in values if isinstance(value, str)]


def _singleton_header(request: Request, name: str) -> tuple[bool, str | None]:
    """Return ``(present, value)`` for a singleton header.

    More than one physical field line is ambiguous, including when one line is
    empty. Callers must not choose first/last based on framework ordering.
    """
    values = _header_values(request, name)
    if len(values) != 1:
        return bool(values), None
    return True, _header_value(values[0])


@functools.lru_cache(maxsize=4096)
def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse a string into an IP address, returning None on failure.

    IPv4-mapped IPv6 literals (``::ffff:192.0.2.1``) are unwrapped to their
    embedded IPv4 address for uniform handling — the caller sees one address
    type and the routability check below works for both families.
    """
    if not value:
        return None
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_reportable_parsed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None) -> bool:
    """True when an already-parsed IP address is routable for a remote client."""
    if ip is None:
        return False
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    return not any(ip in net for net in _NON_ROUTABLE_NETWORKS)


def _is_reportable_ip(value: str | None) -> bool:
    """True when *value* could plausibly identify a real remote client.

    Rejects anything unparseable plus loopback, link-local, multicast,
    unspecified, RFC 1918 / CGNAT, IPv6 ULA, documentation, benchmarking,
    and reserved ranges. IPv4-mapped IPv6 literals are judged by their
    embedded IPv4 address so a mapped private peer is still rejected.
    """
    if not value:
        return False
    return _is_reportable_parsed_ip(_parse_ip(value))


@dataclass(frozen=True, slots=True)
class ClientIpInfo:
    """Client IP plus enough provenance to debug proxy hops.

    ``trusted_proxy_headers`` describes whether any forwarding identity header
    was actually trusted for this request. It is **True** only when the global
    ``TRUST_PROXY_HEADERS`` configuration flag is enabled and the immediate
    peer is authorized either by the configured proxy CIDRs, by a discovered
    exact Pod address, or, in static mode, by the separately configured
    Cloudflare CIDRs with ``TRUST_CLOUDFLARE_HEADERS``.

    ``client_ip`` is the best-effort originating client address, or the literal
    ``"unknown"`` when no trustworthy address could be determined. Forwarded
    client addresses must be routable; explicitly authorized direct private
    socket peers may be RFC 1918 or ULA addresses.

    ``resolved`` is ``True`` when ``client_ip`` is a real routable address that
    can be attributed to a specific client. It is ``False`` when the result is
    ``"unknown"`` — meaning client provenance could not be established. This
    distinction is critical for downstream consumers: when ``resolved`` is
    ``False``, there is no information to distinguish clients behind a shared
    proxy, and the proxy IP must NOT be used as a substitute for client
    identity.
    """

    client_ip: str
    peer_ip: str
    source: str
    trusted_proxy_headers: bool
    resolved: bool
    x_forwarded_for: str | None = None
    x_real_ip: str | None = None
    cf_connecting_ip: str | None = None
    cf_connecting_ipv6: str | None = None
    trusted_forwarded_headers: bool = False
    trusted_cloudflare_headers: bool = False


def _is_in_networks_parsed(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
    networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    if ip is None or not networks:
        return False
    return any(ip in net for net in networks)


def _is_in_networks(
    peer_ip: str, networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
) -> bool:
    """True when *peer_ip* falls inside one of the given networks."""
    if not networks:
        return False
    return _is_in_networks_parsed(_parse_ip(peer_ip), networks)


def _extract_forwarding_headers(
    request: Request,
) -> tuple[list[str], tuple[bool, str | None], tuple[bool, str | None], tuple[bool, str | None]]:
    """Extract all four forwarding headers in one scan over raw ASGI headers when present."""
    scope = getattr(request, "scope", None)
    raw_headers = scope.get("headers") if isinstance(scope, dict) else None
    if raw_headers is None:
        raw_headers = getattr(request.headers, "raw", None)
    if raw_headers is None:
        return (
            _header_values(request, "x-forwarded-for"),
            _singleton_header(request, "x-real-ip"),
            _singleton_header(request, "cf-connecting-ip"),
            _singleton_header(request, "cf-connecting-ipv6"),
        )
    xff: list[str] = []
    x_real: list[str] = []
    cf_ip: list[str] = []
    cf_ipv6: list[str] = []
    for raw_name, raw_value in raw_headers:
        if isinstance(raw_name, bytes):
            name_b = raw_name.lower()
            if name_b == b"x-forwarded-for":
                bucket = xff
            elif name_b == b"x-real-ip":
                bucket = x_real
            elif name_b == b"cf-connecting-ip":
                bucket = cf_ip
            elif name_b == b"cf-connecting-ipv6":
                bucket = cf_ipv6
            else:
                continue
        elif isinstance(raw_name, str):
            name_s = raw_name.lower()
            if name_s == "x-forwarded-for":
                bucket = xff
            elif name_s == "x-real-ip":
                bucket = x_real
            elif name_s == "cf-connecting-ip":
                bucket = cf_ip
            elif name_s == "cf-connecting-ipv6":
                bucket = cf_ipv6
            else:
                continue
        else:
            continue
        if isinstance(raw_value, bytes):
            bucket.append(raw_value.decode("latin-1").strip())
        elif isinstance(raw_value, str):
            bucket.append(raw_value.strip())

    def _singleton(vals: list[str]) -> tuple[bool, str | None]:
        if len(vals) != 1:
            return bool(vals), None
        return True, _header_value(vals[0])

    return xff, _singleton(x_real), _singleton(cf_ip), _singleton(cf_ipv6)


def _pseudo_ipv4_origin(cf_connecting_ip: str | None, cf_connecting_ipv6: str | None) -> str | None:
    """Return the visitor's real IPv6 only for a genuine Pseudo IPv4 rewrite.

    Cloudflare overwrites ``CF-Connecting-IP`` on every request, but it emits
    ``CF-Connecting-IPv6`` *only* under Pseudo IPv4 "Overwrite headers" — when
    that setting is off the header is absent rather than cleared, so a caller
    can supply their own. Preferring it unconditionally would therefore hand an
    attacker the client identity on any ordinary Cloudflare request.

    Both halves of the pair must corroborate each other: the IPv6 header must
    parse as IPv6, and ``CF-Connecting-IP`` must hold the accompanying Class E
    synthetic. Cloudflare controls that second value and a real client address
    is never in ``240.0.0.0/4``, so the pairing cannot be forged from outside.
    """
    if not cf_connecting_ip or not cf_connecting_ipv6:
        return None
    try:
        synthetic = ipaddress.ip_address(cf_connecting_ip)
        original = ipaddress.ip_address(cf_connecting_ipv6)
    except ValueError:
        return None
    if original.version != 6 or synthetic.version != 4:
        return None
    if synthetic not in PSEUDO_IPV4_NETWORK:
        return None
    return str(original)


def _parse_forwarded_chain(raw: str) -> list[str]:
    """Split an X-Forwarded-For header value into ordered hops.

    The leftmost entry is the originally-reported client; each subsequent entry
    is a proxy that appended its address. We trim whitespace around each hop
    and preserve **all** entries including empty/malformed ones — the caller
    treats them as a provenance-terminating condition (returns "unknown").

    Silently dropping empty elements would be inconsistent with the fail-closed
    design: a malformed empty hop must terminate the chain, not disappear.
    To bound parsing work independently of server header-size settings, retain
    only the rightmost ``MAX_FORWARDED_HOPS + 1`` chunks. The extra leading
    chunk acts as a sentinel: if traversal needs it, the resolver fails closed;
    if an untrusted boundary appears sooner, attacker-controlled history farther
    left is irrelevant and is never tokenized.
    """
    return [hop.strip() for hop in raw.rsplit(",", MAX_FORWARDED_HOPS)] if raw else []


def normalize_ip_bucket(ip: str) -> str:
    """Return the grouping key used for per-client rate limits and affinity.

    IPv4 addresses (and anything unparseable, such as ``"unknown"`` or a
    scoped literal) bucket on the value itself. IPv6 addresses bucket on
    their ``/64`` network so a client cannot escape a limit by rotating
    through the prefix it was delegated.

    IPv4-mapped literals (``::ffff:192.0.2.1``, which a dual-stack listener
    reports for IPv4 peers) bucket on the embedded IPv4 address. Folding them
    by prefix would collapse every IPv4 client into a single ``::/64``.
    """
    try:
        parsed = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if parsed.version == 4:
        return str(parsed)
    mapped_v4 = parsed.ipv4_mapped
    if mapped_v4 is not None:
        return str(mapped_v4)
    network = ipaddress.ip_network(f"{parsed}/{IPV6_BUCKET_PREFIXLEN}", strict=False)
    return str(network)


def derive_affinity_key(
    auth_key_hash: str | None,
    client_ip_info: ClientIpInfo,
    *,
    grant_id: str | None = None,
) -> str | None:
    """Compute the affinity key used for sticky multi-key routing.

    Falls through the caller identities in order of how precisely each names one
    caller:

    1. ``auth_key_hash`` — the hyi-xxx key presented. The ordinary case.
    2. ``grant_id`` — an inference-grant token carries no key hash, so without
       this a sandbox would key on its IP and every sandbox behind one NAT or
       relay address would collapse onto a single binding.
    3. The client IP bucket, for traffic with no credential at all **and**
       resolved client provenance.

    When client provenance is unresolved (``resolved=False``), there is no
    information to distinguish clients behind a shared proxy. Returns ``None``
    so the caller can use non-sticky routing rather than collapsing all
    unrelated clients onto a single backend.

    Anonymous IPv6 clients key on their ``/64`` so rotating privacy addresses
    within the delegated prefix keeps landing on the same backend.

    Lives here rather than on a router so every request surface that dispatches
    to a pooled adapter (``/v1/chat/completions``, ``/v1/messages``,
    ``/v1/embeddings``) derives the caller identity the same way.
    """
    if auth_key_hash:
        return auth_key_hash
    if grant_id:
        return f"grant:{grant_id}"
    if not client_ip_info.resolved:
        return None
    return f"ip:{normalize_ip_bucket(client_ip_info.client_ip)}"


def _trusted_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Return parsed trusted-proxy networks from settings, validated at startup."""
    return get_settings().trusted_proxies_parsed


def _trusted_direct_client_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Return explicitly authorized networks for direct socket peers."""
    return get_settings().trusted_direct_client_parsed


def _trusted_cloudflare_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Return parsed Cloudflare-authorized networks from settings."""
    return get_settings().trusted_cloudflare_parsed


def get_client_ip_info(request: Request) -> ClientIpInfo:
    """Return the originating client IP and the socket/proxy peer that supplied it.

    Resolution walks the trust boundary correctly:

    1. ``CF-Connecting-IP`` — only when ``TRUST_PROXY_HEADERS=1`` **and**
       ``TRUST_CLOUDFLARE_HEADERS=1`` **and** the socket peer is in
       ``trusted_cloudflare_networks``. The operator must explicitly
       configure which networks are Cloudflare-authorized; a generic reverse
       proxy does not make this header safe. A corroborated Pseudo IPv4 pair
       yields the real IPv6 address from ``CF-Connecting-IPv6`` instead.
    2. The **first untrusted hop** in ``X-Forwarded-For`` — only when the
       socket peer is a configured trusted proxy **and**
       ``TRUST_PROXY_HEADERS=1``. The chain is walked from the server side
       (rightmost) toward the origin (leftmost); hops that fall inside the
       trusted-proxy set are skipped. The first hop that is *not* a trusted
       proxy terminates provenance: if it is routable, it is the client; if it
       is non-routable or malformed, provenance is **unresolved**. We never
       continue leftward past the first untrusted hop.
    3. ``X-Real-IP`` — only when explicitly enabled, trusted, and routable;
       it is considered only when XFF is completely absent.
    4. The socket peer — a direct connection when no trusted proxy is
       authorized. A trusted proxy without usable provenance is unresolved.

    When ``trusted_proxies`` is empty (the default), forwarding headers are
    never trusted, and the socket peer is the only network fact used. This is
    the fail-closed default — an operator must explicitly configure which CIDR
    ranges are allowed to assert forwarding provenance.

    In Kubernetes discovery mode the middleware snapshot replaces that static
    list. Only a peer in the exact-address snapshot may assert XFF (or X-Real-IP
    when explicitly enabled). Missing or invalid snapshots and other peers
    return unresolved; Cloudflare and direct-socket fallbacks are disabled.
    """
    settings = get_settings()
    state = getattr(request, "state", None)
    # Starlette requests have ``state``; small request doubles and a few
    # middleware-level callers do not. Keep the same per-request cache in both
    # cases so every consumer observes one identity and one warning.
    cache_owner = state if state is not None else request
    cached = getattr(cache_owner, _IP_INFO_STATE_KEY, None)
    if isinstance(cached, ClientIpInfo):
        return cached

    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and "client" in scope:
        raw_client = scope["client"]
        peer_ip = raw_client[0] if raw_client else "unknown"
    else:
        peer_ip = request.client.host if request.client else "unknown"
    global_trust_enabled = settings.trust_proxy_headers
    cf_trust_enabled = settings.trust_cloudflare_headers
    dynamic_proxy_mode = settings.trust_kubernetes_proxy_discovery

    # XFF is list-valued and must preserve every physical field line in wire
    # order. The other forwarding identities are singleton assertions: a
    # duplicate is ambiguous and cannot be made safe by choosing one value.
    (
        xff_values,
        (x_real_ip_present, x_real_ip),
        (cf_connecting_ip_present, cf_connecting_ip),
        (cf_connecting_ipv6_present, cf_connecting_ipv6),
    ) = _extract_forwarding_headers(request)
    xff_present = bool(xff_values)
    x_forwarded_for = ", ".join(xff_values) if xff_present else None
    cf_primary_header_ambiguous = cf_connecting_ip_present and cf_connecting_ip is None

    parsed_peer = _parse_ip(peer_ip)

    # Determine whether the immediate peer is a configured trusted proxy.
    # This is the gate for ALL forwarding-header trust. Without this, any
    # caller can spoof its identity via X-Forwarded-For / CF-Connecting-IP.
    # Dynamic mode replaces the static proxy list for both the immediate peer
    # and chain traversal. An old frontend address must not remain a trusted
    # hop merely because it is still present in TRUSTED_PROXIES.
    proxy_networks = _dynamic_proxy_networks(state) if dynamic_proxy_mode else _trusted_networks()
    cf_networks = _trusted_cloudflare_networks()
    peer_is_trusted_proxy = global_trust_enabled and _is_in_networks_parsed(
        parsed_peer, proxy_networks
    )
    # Cloudflare trust requires BOTH the global proxy flag AND the Cloudflare flag.
    # This preserves the master kill-switch semantics: TRUST_PROXY_HEADERS=0 means
    # no forwarded headers can influence identity, regardless of other flags.
    peer_is_cloudflare = (
        not dynamic_proxy_mode
        and global_trust_enabled
        and cf_trust_enabled
        and _is_in_networks_parsed(parsed_peer, cf_networks)
    )

    # Request-level trust: headers are trusted only if the peer is authorized
    # by either forwarding trust model. CF-only requests must not be recorded
    # as though their authoritative header was untrusted.
    headers_trusted = peer_is_trusted_proxy or peer_is_cloudflare

    # A request with no forwarding header at all, from loopback or from a peer
    # trusted to forward, is that host's or that proxy's own call: the
    # container's health check, the console fetching its site configuration.
    # It has no client address to find, so its unresolved result is DEBUG. Any
    # other peer, or a forwarded identity that could not be used, still warns:
    # that is the sign of missing trust settings or bad headers.
    forwarded = any(
        (xff_present, x_real_ip_present, cf_connecting_ip_present, cf_connecting_ipv6_present)
    )
    own_call = not forwarded and (
        headers_trusted or (parsed_peer is not None and parsed_peer.is_loopback)
    )

    def _info(client_ip: str, source: str, resolved: bool) -> ClientIpInfo:
        if not resolved:
            (logger.debug if own_call else logger.warning)(
                "client_ip_resolution_unresolved",
                extra={
                    "event": "client_ip_resolution",
                    "result": "unresolved",
                    "source": source,
                    "peer_ip": peer_ip,
                },
            )
        info = ClientIpInfo(
            client_ip=client_ip,
            peer_ip=peer_ip,
            source=source,
            trusted_proxy_headers=headers_trusted,
            resolved=resolved,
            x_forwarded_for=x_forwarded_for,
            x_real_ip=x_real_ip,
            cf_connecting_ip=cf_connecting_ip,
            cf_connecting_ipv6=cf_connecting_ipv6,
            trusted_forwarded_headers=peer_is_trusted_proxy,
            trusted_cloudflare_headers=peer_is_cloudflare,
        )
        with suppress(AttributeError, TypeError):
            setattr(cache_owner, _IP_INFO_STATE_KEY, info)
        return info

    if dynamic_proxy_mode and not peer_is_trusted_proxy:
        # This deployment expects every client to arrive through its discovered
        # proxy. A missing snapshot, disabled master switch, removed Pod, or
        # unrelated peer cannot fall back to a public-looking container IP,
        # static proxy entry, Cloudflare assertion, or direct-client exemption.
        return _info("unknown", "unknown", False)

    if peer_is_cloudflare and cf_primary_header_ambiguous and not peer_is_trusted_proxy:
        # An ambiguous primary Cloudflare assertion must not become a client
        # identity. An ambiguous optional IPv6 companion is handled below: it
        # prevents Pseudo IPv4 reconstruction but does not invalidate an
        # otherwise valid ordinary CF-Connecting-IP.
        # If this peer is also a generic trusted proxy, the independent XFF
        # contract below may still be used; otherwise no other authority exists.
        return _info("unknown", "cf-connecting-ip", False)

    if peer_is_cloudflare and cf_connecting_ip:
        # CF-Connecting-IP is authoritative only from a Cloudflare-authorized hop.
        # Validate the derived client address before returning it — never return
        # a private/loopback/ULA/multicast/unspecified address as the client.
        pseudo_origin = _pseudo_ipv4_origin(cf_connecting_ip, cf_connecting_ipv6)
        if pseudo_origin is not None:
            # Genuine Pseudo IPv4 pair: use the corroborated IPv6 address.
            if _is_reportable_ip(pseudo_origin):
                return _info(pseudo_origin, "cf-connecting-ipv6", True)
            return _info("unknown", "cf-connecting-ipv6", False)
        # No valid Pseudo IPv4 pair. Parse the CF-Connecting-IP directly.
        parsed_cf = _parse_ip(cf_connecting_ip)
        if parsed_cf is not None and parsed_cf in PSEUDO_IPV4_NETWORK:
            # A bare Class-E value without a valid Pseudo IPv4 pair is not a
            # real client address (Cloudflare puts the synthetic in
            # CF-Connecting-IP and the real IPv6 in CF-Connecting-IPv6).
            return _info("unknown", "cf-connecting-ip", False)
        if _is_reportable_ip(cf_connecting_ip):
            return _info(cf_connecting_ip, "cf-connecting-ip", True)
        return _info("unknown", "cf-connecting-ip", False)

    if peer_is_trusted_proxy:
        # Walk the XFF chain right-to-left, skipping explicitly trusted hops.
        # The rightmost hop is the one our trusted proxy appended (the address
        # *it* saw as the incoming peer). Each hop further left was added by an
        # earlier proxy in the chain. We trust only hops inside our configured
        # proxy set — the first hop that is *not* a trusted proxy is the trust
        # boundary, and provenance terminates there.
        #
        # Example:  XFF = "1.2.3.4, 10.0.0.1, 172.16.0.5"
        #   172.16.0.5 is trusted (our peer proxy) → skip
        #   10.0.0.1 is also trusted → skip
        #   1.2.3.4 is NOT trusted → provenance terminates here
        #     If routable: it is the client
        #     If non-routable / malformed: unresolved
        #     NEVER continue farther left
        if xff_present:
            hops = _parse_forwarded_chain(x_forwarded_for)
            inspected = 0
            for hop in reversed(hops):
                inspected += 1
                if inspected > MAX_FORWARDED_HOPS:
                    return _info("unknown", "x-forwarded-for", False)
                if _is_in_networks(hop, proxy_networks):
                    continue
                # First untrusted hop: provenance terminates here.
                if _is_reportable_ip(hop):
                    return _info(hop, "x-forwarded-for", True)
                # Non-routable or malformed untrusted hop: unresolved.
                # Do NOT continue leftward — that would cross the trust
                # boundary and consume attacker-controlled values.
                return _info("unknown", "x-forwarded-for", False)

            # Every hop was trusted, or the chain was otherwise unusable. Do
            # not fall through to a second assertion scheme: the presence of
            # XFF makes its failure authoritative for this request.
            return _info("unknown", "x-forwarded-for", False)

        if settings.trust_x_real_ip and x_real_ip_present and _is_reportable_ip(x_real_ip):
            return _info(x_real_ip, "x-real-ip", True)  # type: ignore[arg-type]
        if settings.trust_x_real_ip and x_real_ip_present:
            return _info("unknown", "x-real-ip", False)

    if peer_is_trusted_proxy or peer_is_cloudflare:
        # A configured identity-bearing proxy is not itself the client. If it
        # supplied no usable identity header, keep provenance unresolved rather
        # than turning the shared proxy address into an enforcement identity.
        return _info("unknown", "unknown", False)

    # No trustworthy forwarded hop: fall back to the socket peer. A direct
    # public connection is a real client; an internal peer (docker bridge,
    # etc.) is unresolved — it cannot represent a real remote client, and
    # logging it as one is the pollution this fix eliminates.
    if _is_reportable_parsed_ip(parsed_peer):
        return _info(peer_ip, "socket", True)
    direct_networks = _trusted_direct_client_networks()
    if _is_in_networks_parsed(parsed_peer, direct_networks):
        return _info(peer_ip, "socket", True)
    return _info("unknown", "unknown", False)


def get_client_ip(request: Request) -> str:
    """Return the best-effort originating client IP for a request.

    This is the **provenance identity** — it may be ``"unknown"`` when no
    trustworthy client address could be determined. Use this for logging,
    audit, and display.

    .. note::
        For rate-limiting, auth-blocking, and affinity, do **not** use this
        function directly. Use :func:`get_client_ip_info` and inspect
        ``resolved`` to determine the appropriate identity for the operation.
        When ``resolved`` is ``False``, there is no information to distinguish
        clients behind a shared proxy.
    """
    return get_client_ip_info(request).client_ip
