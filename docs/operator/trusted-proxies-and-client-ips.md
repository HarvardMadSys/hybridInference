# Trusted Proxies and Client IPs

Behind a CDN, reverse proxy, tunnel or load balancer, the gateway's socket peer
is the proxy and the caller's address arrives in a header anyone can forge, so
the gateway believes forwarded addresses only from peers you authorize. That's
what makes rate limits, sign-in protection and logs work per client.

| In front of the gateway | Set |
|---|---|
| Nothing: clients connect directly | Nothing. Forwarding headers are ignored by default |
| A reverse proxy or load balancer at a known address | `TRUST_PROXY_HEADERS=1` and `TRUSTED_PROXIES=<that proxy's address>/32` |
| Cloudflare, connecting straight to the gateway | `TRUST_PROXY_HEADERS=1`, `TRUST_CLOUDFLARE_HEADERS=1` and `TRUSTED_CLOUDFLARE_NETWORKS=<Cloudflare's published ranges>` |
| Cloudflare, then your own proxy, then the gateway | As above, but `TRUSTED_CLOUDFLARE_NETWORKS=<your proxy's address>/32`, and only if that proxy accepts connections from Cloudflare alone and handles the header correctly |
| Clients on a private network (such as `10.x`) connecting directly | `TRUSTED_DIRECT_CLIENT_NETWORKS=<those client ranges>` |
| The bundled Compose file's console, and your edge in front of it | Trust the console only for the header your edge sets; see [Behind the console](#behind-the-console) |

Change these on the **Network** tab of **Admin → Settings** or with
`python -m serving.config.manage set`. The environment (the `NAME=value` forms
here) seeds them only at a new deployment's first start, so later edits to
`.env` don't count. The bundled Compose file seeds `TRUST_PROXY_HEADERS` and
`TRUST_CLOUDFLARE_HEADERS` as `0` unless `.env` sets them, so if every client
shows your proxy's address, check Admin first.

## The server underneath

By default, uvicorn rewrites the socket peer and URL scheme from
`X-Forwarded-For` and `X-Forwarded-Proto` for peers in `--forwarded-allow-ips`
(default `127.0.0.1`, or `FORWARDED_ALLOW_IPS`), bypassing every rule on this
page. Every launch configuration in this repository
(`deploy/docker/Dockerfile.backend` and the systemd unit in `deploy/systemd/`)
passes `--no-proxy-headers`, and a test enforces it. Pass it under your own
process manager too; leaving out `--proxy-headers` isn't enough. As a result
`peer_ip` is always the real TCP peer and `request.url.scheme` is `http` behind
a TLS-terminating proxy. Set `BASE_URL` and `FRONTEND_URL` (**General** tab of
**Admin → Settings**) to the public `https` addresses: links in emails start
with `FRONTEND_URL`.

## Behind the console

With the bundled Compose file, every request through the console reaches the
gateway from the console's address. The console passes on the caller's
`X-Forwarded-For`, `X-Real-IP`, `CF-Connecting-IP` and `CF-Connecting-IPv6`
unchanged and adds no address of its own. (Next.js adds `X-Forwarded-For` only
when the caller sent none, and not on the rewritten `/health`,
`/site-updates`, `/site-config` and `/public-stats`.) So trusting the console
means trusting whatever reached it, which is safe only if every request comes
through one edge that sets the header the gateway reads:

| In front of the console | What to trust | Why it holds |
|---|---|---|
| Cloudflare, as a proxy or a tunnel | `CF-Connecting-IP`: `TRUST_PROXY_HEADERS=1`, `TRUST_CLOUDFLARE_HEADERS=1`, `TRUSTED_CLOUDFLARE_NETWORKS=<the console's address>/32` | Cloudflare overwrites that header on every request |
| A reverse proxy that writes `X-Forwarded-For` (nginx's `$proxy_add_x_forwarded_for` or `$remote_addr`) | `X-Forwarded-For`: `TRUST_PROXY_HEADERS=1`, `TRUSTED_PROXIES=<the console's address>/32` | The right-most entry, which the gateway reads, is the one that proxy wrote |
| Nothing: clients reach the console directly | Nothing | A client chooses every header the console relays |

Make the console's port reachable from that edge only. Loopback publishing
(`FRONTEND_HOST=127.0.0.1`) isn't enough: any process on the host or container
on its network could reach the console and claim any address. Without such an
edge, leave the console untrusted, and every browser resolves to `"unknown"`
(see [The "unknown" outcome](#the-unknown-outcome)). An entry that sends `/v1`
and `/anthropic` straight to the gateway is a second peer; trust it by exact
address, never a range (see
[Splitting inference traffic at the entry](deployment.md#splitting-inference-traffic-at-the-entry)).

## Trust configuration

Each source of forwarding headers needs your explicit authorization:

| Setting | Effect |
|---|---|
| `TRUST_PROXY_HEADERS` | Master switch (default `0`). When on, `X-Forwarded-For` is read from peers in `TRUSTED_PROXIES` |
| `TRUSTED_PROXIES` | Comma-separated CIDRs of the proxies that forward to the gateway |
| `TRUST_CLOUDFLARE_HEADERS` | Reads `CF-Connecting-IP` from peers in `TRUSTED_CLOUDFLARE_NETWORKS`; needs `TRUST_PROXY_HEADERS` |
| `TRUSTED_CLOUDFLARE_NETWORKS` | The immediate peers allowed to send Cloudflare's header |
| `TRUST_X_REAL_IP` | Also reads `X-Real-IP` from trusted proxies, only when no `X-Forwarded-For` is present; needs `TRUST_PROXY_HEADERS` |
| `TRUSTED_DIRECT_CLIENT_NETWORKS` | Private client ranges whose socket peers count as clients; authorizes no headers |

A flag with an empty network list does nothing, so the default fails closed.
Admin refuses invalid CIDRs and combinations that break these rules. At
startup, an environment value that conflicts with a stored one is ignored with
a warning; a combination the environment breaks on its own, or an invalid CIDR
with no valid stored value, stops the gateway.

Trust only the proxies that accept internet connections, by their narrowest
addresses: with a broad internal subnet, any host on it could claim any client
address.

```bash
# Example: a single nginx reverse proxy at a known internal address
TRUSTED_PROXIES=172.19.0.2/32
```

`TRUSTED_CLOUDFLARE_NETWORKS` lists socket peers, kept apart from
`TRUSTED_PROXIES` because a generic trusted proxy never makes a client-supplied
`CF-Connecting-IP` safe. With Cloudflare → nginx → gateway, list only nginx's
exact address, and only if nginx is reachable from Cloudflare alone and
overwrites the header.

```bash
# Example: Cloudflare → application directly
# These are Cloudflare's origin-facing IP ranges (the socket peer),
# NOT the visitor addresses in CF-Connecting-IP.
# See: https://developers.cloudflare.com/fundamentals/concepts/cloudflare-ip-addresses/
TRUSTED_CLOUDFLARE_NETWORKS=173.245.48.0/20  # example Cloudflare origin range
```

Private (RFC 1918, CGNAT, ULA) socket peers stay unresolved by default, since a
container bridge or shared proxy isn't a client. For clients that really
connect directly over such a network, list only their ranges, never a shared
proxy network:

```bash
TRUSTED_DIRECT_CLIENT_NETWORKS=10.42.0.0/16,100.64.0.0/10,fd00:42::/64
```

### Kubernetes proxy discovery (optional)

For a proxy in Kubernetes whose Pod addresses change, set
`TRUST_KUBERNETES_PROXY_DISCOVERY=true`. It and the `KUBERNETES_PROXY_*`
settings come only from the environment and need a restart;
`TRUST_PROXY_HEADERS` stays the master switch. Discovery pins a Service by UID
and replaces the static proxy list with the exact addresses of Pods owned by
the pinned controller. Anything else, including stale or failed discovery, an
unknown peer or the master switch off, resolves to `unknown` with no fallback.
Cloudflare trust and entry splits aren't available in this mode. Each worker
refreshes its own snapshot with three API GETs, valid for one second by default
(`KUBERNETES_PROXY_MAX_AGE_SECONDS`, at most five). More than 500 matching Pods,
or a response over 2,000,000 bytes, fails closed. With `TRUST_PROXY_HEADERS`
on, `/health/ready` fails until a fresh, nonempty set exists.

Before enabling it, check that the gateway sees the proxy Pods' real addresses,
protect Service selectors and Pod ownership with RBAC, isolate the network, and
keep auth-failure blocking off during acceptance. The deployment guide {download}`README.md <../../deploy/kubernetes/proxy-discovery/README.md>`
and the RBAC example
{download}`rbac.example.yaml <../../deploy/kubernetes/proxy-discovery/rbac.example.yaml>`
cover identity, TLS, tokens, limits and rollout.

## Resolution order

`apps/backend/serving/utils/request_ip.py` decides every client address. In
static mode it tries these rules in order and records the winner as
`ip_source`:

1. Peer not authorized: forwarding headers are ignored. The socket peer is the
   client if it's routable; otherwise the result is `"unknown"`.
2. `CF-Connecting-IP`, when the peer is in `TRUSTED_CLOUDFLARE_NETWORKS` and
   `TRUST_CLOUDFLARE_HEADERS=1` (see
   [Cloudflare Pseudo IPv4](#cloudflare-pseudo-ipv4) for `CF-Connecting-IPv6`).
3. `X-Forwarded-For`, when the peer is in `TRUSTED_PROXIES` and
   `TRUST_PROXY_HEADERS=1`. The chain is read right to left, skipping trusted
   proxies. The first untrusted hop ends the walk: it's the client if routable,
   and `"unknown"` otherwise. The walk never continues further left, where the
   caller wrote the values.
4. `X-Real-IP`, when `TRUST_X_REAL_IP=1` and no `X-Forwarded-For` is present at
   all. A malformed or overlong `X-Forwarded-For` never falls through to it.
5. The socket peer, if routable; otherwise `"unknown"`.

A caller who prepends fake addresses gains nothing:

```
XFF: "8.8.8.8, 1.2.3.4, 8.8.4.4, 172.16.0.5"
trusted_proxies: 172.16.0.5 (peer)
```

Reading from the right, `172.16.0.5` is trusted and skipped, so `8.8.4.4` is
the client, and `8.8.8.8` and `1.2.3.4` are never read.

Repeated `X-Forwarded-For` lines are joined in order; a repeated `X-Real-IP`
or `CF-Connecting-*` header is rejected. A chain longer than 32 hops fails
closed. Watch for the `client_ip_resolution_unresolved` warning, which
signals malformed headers or missing trust settings. It's logged at `DEBUG`
instead for a request with no forwarding header from loopback or a trusted
proxy, such as the container's health check or the console fetching its site
configuration.

### What counts as routable

The resolver rejects unparseable, loopback, link-local, multicast and
unspecified addresses, and these networks:

```text
0.0.0.0/8         (this network)   192.0.0.0/24      (IETF protocol assignments)
10.0.0.0/8        172.16.0.0/12     192.168.0.0/16    (RFC 1918)
100.64.0.0/10     (CGNAT, RFC 6598)
192.0.2.0/24      198.51.100.0/24  203.0.113.0/24    (TEST-NET)
198.18.0.0/15     (benchmarking)   240.0.0.0/4       (reserved Class E)
fc00::/7          (IPv6 unique local)
2001:db8::/32     (IPv6 documentation)
64:ff9b:1::/48    100::/64        100:0:0:1::/64     (IPv6 special-use)
2001:2::/48       3fff::/20       5f00::/16          (IPv6 special-use)
fec0::/10         (deprecated IPv6 site-local)
```

An IPv4-mapped IPv6 address is judged by its IPv4 part. The list is a snapshot
of the IANA registry rather than Python's `is_private`, which changes between
releases; update it when the registry changes.

## The "unknown" outcome

Without a trustworthy routable address the result is `"unknown"` with
`resolved=False`, never an internal address. Rate limits, the auth-failure
blocklist and routing affinity must check `resolved`, because an unresolved
result passed to `normalize_ip_bucket()` would merge unrelated callers into
one key.

Unresolved sign-ins are limited per account only: five attempts per username in
15 minutes across all unresolved browsers, plus the account-wide limit. So one
source can't lock unresolved browsers out of other accounts, but guessing
across many accounts is bounded only per account and by password-hashing
capacity. A browser with the account's device cookie keeps its own attempts
(see [The first admin account](deployment.md#the-first-admin-account)). Phone
codes to unresolved clients share a budget of
`SMS_OTP_SEND_UNRESOLVED_PER_HOUR` (200) and `SMS_OTP_SEND_UNRESOLVED_PER_DAY`
(1000). The gateway can't tell these users apart, so behind the bundled
console, set up trust as [Behind the console](#behind-the-console) describes.

## Cloudflare Pseudo IPv4

With Cloudflare's [Pseudo IPv4](https://developers.cloudflare.com/network/pseudo-ipv4/)
set to "Overwrite headers", `CF-Connecting-IP` has a synthetic `240.0.0.0/4`
address and the real one is in `CF-Connecting-IPv6`. The gateway uses
`CF-Connecting-IPv6` only if it parses as IPv6 and `CF-Connecting-IP` is in
`240.0.0.0/4`, a range no real client comes from, so callers can't forge the
pair. Otherwise `CF-Connecting-IP` wins.

## Bucketing: why IPv6 folds to a /64

An IPv6 client usually rotates privacy addresses within its own `/64`, so
signup and login rate limits, the auth-failure blocklist and routing affinity
group IPv6 addresses by `/64` (`normalize_ip_bucket()`). IPv4 addresses and
IPv4-mapped literals such as `::ffff:192.0.2.1` stay whole; logs keep the full
address. Sticky routing keys on the API key's hash, then an inference grant
(`grant:<id>`), then `ip:<bucket>`. IPv6 clients on an IPv4-only origin are
normal: the CDN accepts IPv6 and reaches the origin over IPv4.

## What is logged

Each request logs one `http_request` line with the verdict and its inputs:
`remote_ip`, `peer_ip`, `ip_source`, `x_forwarded_for`, `x_real_ip`,
`cf_connecting_ip`, `cf_connecting_ipv6`, `user_agent`, `host`, `origin`,
`referer`, `request_id` and `session_id`. Values are cut to 256 characters (the
path to 512) with control characters escaped, and `origin` and `referer` lose
their query strings. At `DEBUG`, an `http_request_headers` line lists every
header, with `***` in place of credentials: `authorization`, `cookie`,
`x-api-key` and any header whose name mentions a key, token, secret, password,
session, signature or auth.

## What is persisted

`api_logs.metadata` stores `ip`, `user_agent` and `referer` for
`/v1/chat/completions`, adds `peer_ip` and `ip_source` for `/v1/embeddings`,
and adds `x_forwarded_for` and `x_real_ip` as well for `/v1/messages` and
`/anthropic/v1/messages`. Rejected requests store only `ip`, when rejection
logging is on. The `CF-Connecting-*` headers are logged but not stored.
`login_events` stores `ip` and `user_agent` for each sign-in attempt.

### Retention is yours to set

Nothing expires these tables on a timer, and the project ships no retention
policy. If a data-protection regime applies, or you don't want to keep client
addresses forever, set one and run it with these calls:

- `DELETE /admin/login-events?older_than_days=N` purges `login_events` by age;
- `DELETE /admin/login-events?user_id=...` purges one user's login events;
- `POST /admin/users/{user_id}/hard-delete` deletes the user and their
  `api_logs` and `login_events` rows once permanent deletion is on (see
  [Secrets for deleting accounts](database.md#secrets-for-deleting-accounts));
- `POST /admin/recent-requests/clear-errors` drops recent error rows.

No call deletes `api_logs` rows by age. If you do it with your own SQL, delete
every row older than one point in time. Each account's usage totals, the growth
chart and the request volume then keep what they counted before, also for the
day that is deleted only in part.

Prompts and responses are stored only with `DB_STORE_FULL_CONTENT` on; see
[Request logging and privacy](database.md#request-logging-and-privacy).

## Testing your setup

```bash
uv run pytest tests/unit/serving/utils/test_request_ip.py tests/unit/serving/config/test_trusted_proxies.py tests/unit/serving/servers/middleware/test_request_log.py
```

These cover resolution, Pseudo IPv4, bucketing, spoofing, CIDR validation and
the log fields. On a live gateway, send a request with an absurd forwarded
header and check `ip_source` in its log line.
