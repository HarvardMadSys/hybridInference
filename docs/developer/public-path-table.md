# The Public Path Table

Only the Next.js console (`apps/frontend`) needs to face the internet; the
FastAPI gateway (`apps/backend`) sits behind it. `deploy/public-paths.json`, the
public path table, lists every public path that isn't a console page and what
serves it. Read this page before you add a path or change how the console
forwards one.

```text
client ──▶ (your edge: CDN / tunnel / reverse proxy)
              │   └── optional: /v1, /anthropic ──────────▶ FastAPI gateway
              ▼
        Next.js console ──┬──▶ FastAPI gateway   (route handlers; rewrites for a few GETs)
                          ├──▶ cloud agent       (runtime route handler)
                          ├──▶ pgAdmin           (runtime route handler, admin-gated)
                          └──▶ its own pages     (everything else)
```

Exposing the console's port exposes every gateway path in the table, and
publishing a path means changing the manifest and the console, never the
reverse proxy or tunnel. A path the console lacks gets its HTML 404 page, which
an API client reads as "the gateway is down".

A deployment's entry (CDN, tunnel or load balancer) may send the `entry_split`
paths, `/v1` and `/anthropic`, straight to the gateway so a console release or
restart doesn't interrupt inference. This repository ships no entry
configuration; see
[Splitting inference traffic at the entry](../operator/deployment.md#splitting-inference-traffic-at-the-entry)
for the conditions. The console forwards those prefixes too, so removing the
entry's rules sends traffic back through it.

A new route under a split prefix needs no entry change. Adding or moving a split
prefix does, and the
[probe](../operator/deployment.md#checking-an-entry-split-with-the-probe)
must run again.

## The manifest

Each entry of `deploy/public-paths.json` has four fields:

| Field | Meaning |
|---|---|
| `path` | The public path. A segment written `:name` stands for any one segment: `/internal/users/:userId/status` |
| `match` | `prefix`: the path itself or anything below it, so `/v1` covers `/v1` and `/v1/...` but not `/v10`. `exact`: the path alone. Both are judged after dot segments are resolved, as the console's `isUnder()` judges them |
| `owner` | What serves it: `gateway`, `console` (a route handler of the console's own, such as `/healthz` and `/site-assets`), `cloud-agent` or `pgadmin` |
| `entry_split` | `true` when a deployment's entry may send the path straight to the gateway. Only `/v1` and `/anthropic` are |

A gateway path missing from the manifest must never be reachable from the
internet: FastAPI's `/docs`, `/redoc` and `/openapi.json`, `/health/deep`,
`/health/ready`, `/health/model-activity`, and every unlisted `/internal`
route. The console forwards none of them, and an entry that splits off a prefix
must keep them out too (rules E1 and E7 in the deployment guide).

The console's routing can't read the manifest (route handlers are files,
`rewrites()` and `redirects()` compile at build time, the middleware's
`matcher` must be a literal), so tests check each against it:

- `apps/frontend/next.config.public-paths.test.ts`: each gateway entry has one
  route handler or one rewrite, the middleware's `matcher` leaves out the
  manifest's first segments, and the trailing-slash rule in `redirects()`
  covers the right segments. `/healthz` is the one manifest path the
  middleware still sees.
- `apps/frontend/src/lib/server/gatewayRoutes.test.ts`: the gateway route files
  match the manifest.
- `tests/unit/serving/servers/middleware/test_trailing_slash.py`: the gateway's
  own trailing-slash redirect covers the `entry_split` prefixes.

The rewrites, redirect rule and matcher work per first segment (`internal`,
not `/internal/verify-admin`); the route files decide which `/internal` paths
are published.

## The path table

Two manifest paths are the console's own and reach nothing behind it:

- `/healthz` (`src/app/healthz/route.ts`), the container health check, returns
  `200 ok` without asking the gateway. `/health` is the gateway's check,
  forwarded.
- `/site-assets` (`src/app/site-assets/[[...path]]/route.ts`) serves the Site
  UI module's images.

Rewrites live in `apps/frontend/next.config.js` and resolve at build time,
into `.next/routes-manifest.json`. Route handlers (each `route.ts`) read their
server-only environment per request, so changing their targets needs a
recreated container, not a new image.

| Variable | Default | Resolution | Points at |
|---|---|---|---|
| `BACKEND_INTERNAL_URL` | `http://backend:8080` | build time for rewrites and server-side backend calls | the FastAPI gateway |
| `AGENT_WEB_INTERNAL_URL` | *(unset)* | runtime | the standalone cloud agent's web app |
| `AGENT_CONTROL_PLANE_INTERNAL_URL` | *(unset)* | runtime | that agent's control-plane API |
| `PGADMIN_INTERNAL_URL` | `http://pgadmin:80` | runtime | pgAdmin |

`BACKEND_INTERNAL_URL` is fixed when the console image is built. It also sets
the server-only `BUILT_BACKEND_INTERNAL_URL` that the gateway's route handlers,
`/site-config` and pgAdmin's admin check use, so a runtime override can't send
only some backend requests elsewhere. The published image
uses `http://backend:8080`: give the backend that network name, or rebuild the
console.

### The cloud agent proxy

`apps/frontend/src/app/agents/[[...path]]/route.ts` reads both agent targets on
every request. `/agents` returns 404 if either is unset, and 502 for an invalid
target or an unreachable service.

We recommend serving the agent on its own hostname instead: set
`AGENT_PUBLIC_URL` to its public HTTPS URL (without credentials) and leave both
proxy targets unset. Under `/agents` the agent shares the console's origin, so
any script it serves, in a page or a stored file, can act as the signed-in
console user, minting their access tokens and creating API keys. The proxy's
limits don't remove that. The dashboard's Agents tile (shown only to internal
users) links to `AGENT_PUBLIC_URL` when it's set, otherwise to `/agents` when
both proxy targets are set. The public URL reaches the browser in the site
configuration; the private targets don't.

| Source | Destination | Note |
|---|---|---|
| `/agents/api/:path*` | `${AGENT_CONTROL_PLANE_INTERNAL_URL}/:path*` | prefix **stripped**: the control plane serves its routes at its own root |
| `/agents/:path*` | `${AGENT_WEB_INTERNAL_URL}/agents/:path*` | prefix **kept**: that app is built with `basePath=/agents` and generates links carrying it |
| `/agents` | `${AGENT_WEB_INTERNAL_URL}/agents` | bare prefix |

- `/agents/api/:path*` is matched before `/agents/:path*`. In the other order,
  every API call would get the web app's HTML.
- Request and response bodies stream, SSE included, but a WebSocket gets `404`:
  it would need an upgrade-aware proxy in front of Next.js.
- Hop-by-hop headers are removed. A redirect naming either internal service
  folds back under the public prefix or, outside it, becomes a path on the
  console's origin, as for pgAdmin (below). A relative redirect that leaves the
  prefix is relayed unchanged.
- The agent's cookies pass both ways, but the console's session cookie never
  reaches the agent. An agent cookie using one of the console's names is
  dropped, and the rest are confined to `/agents` (a `__Host-` cookie keeps the
  `Path=/` that browsers require of it).
- Responses get pgAdmin's header guards
  ([below](#why-pgadmin-is-a-route-handler-and-not-a-rewrite)), with
  `Service-Worker-Allowed` never above `/agents/` (`/agents/api/` for the
  control plane), so no agent service worker can claim console pages, even
  from the bare `/agents`, whose own directory is `/`.

### Gateway route handlers

Gateway paths that take a request body use route handlers. Next keeps a copy of
every rewritten request body in memory until the request ends, up to
`middlewareClientMaxBodySize`, so a rewrite would cut a large body short or let
any caller pin that much console memory per request. A route handler streams
the body and keeps none of it.

| Source | Handler | Serves |
|---|---|---|
| `/v1/:path*` | `src/app/v1/[[...path]]/route.ts` | the OpenAI-compatible API surface |
| `/anthropic/:path*` | `src/app/anthropic/[[...path]]/route.ts` | the Anthropic Messages surface |
| `/auth/:path*` | `src/app/auth/[[...path]]/route.ts` | authentication routes |
| `/user/:path*` | `src/app/user/[[...path]]/route.ts` | the user dashboard API, batch input file uploads and downloads included |
| `/admin/:path*` | `src/app/admin/[[...path]]/route.ts` | the admin API |
| `/internal/playground/:path*` | `src/app/internal/playground/[[...path]]/route.ts` | the admin-only model playground the console's dashboard calls |
| `/internal/verify-admin` | `src/app/internal/verify-admin/route.ts` | cookie-session admin check (used by the pgAdmin handler) |
| `/internal/model-catalog` | `src/app/internal/model-catalog/route.ts` | model catalog read |
| `/internal/users/:userId/status` | `src/app/internal/users/[userId]/status/route.ts` | single-user status read |
| `/internal/users/:userId/agent-access` | `src/app/internal/users/[userId]/agent-access/route.ts` | whether one user may use the Cloud Agent, read by the standalone agent (see [Backend Extensions](backend-extensions.md#cloud-agent-access)) |
| `/internal/agent-grants` | `src/app/internal/agent-grants/[[...path]]/route.ts` | mint an inference grant (`POST`) |
| `/internal/agent-grants/:path*` | `src/app/internal/agent-grants/[[...path]]/route.ts` | renew / usage / revoke for one grant |
| `/internal/research/:path*` | `src/app/internal/research/[[...path]]/route.ts` | the research API the research platform (openEval) calls (research credential, `404` while none is configured; see [Research Platform](../operator/research-platform.md)) |
| `/internal/alert-history/events` | `src/app/internal/alert-history/events/route.ts` | alert-history ingestion from external sources (`POST`; scoped writer token, `404` while off; see [Alert history](../operator/alert-history.md)) |
| `/internal/openinfra/ingest` | `src/app/internal/openinfra/ingest/route.ts` | OpenInfra snapshots from the reporters on the deployment's GPU servers (`POST`; ingest token, `404` while none is configured; see [OpenInfra](../operator/openinfra.md)) |

Each published `/internal` path has its own route file: the prefix also holds
`/internal/verify-admin`, a cookie-session check, and a catch-all would publish
whatever lands under `/internal` next. Only `/internal/agent-grants` and
`/internal/research` are published whole, because every route on them requires
a credential (the dispatch token, the research platform's credential).

Each handler forwards to `${BACKEND_INTERNAL_URL}` plus the same path if that
path, with dot segments resolved, is still under the handler's prefix, and
returns 404 otherwise. The code is in `src/lib/server/gatewayProxy.ts`.
Compared with a rewrite, the handler:

- ends the caller's response when the gateway drops the connection
  mid-response (a crash, restart or deploy), where a rewrite leaves the caller
  waiting until something in front of the console gives up.
- sets no deadline, where a rewrite ends a response after 30 seconds without
  data. The gateway limits every request and streams send a keepalive every 15
  seconds; the handler only closes a connection idle in both directions for an
  hour.
- returns a JSON 502 for a gateway it can't reach, instead of Next's plain-text
  500.

The gateway receives every request header except hop-by-hop ones, with `Host`
set to the gateway and the caller's host in `X-Forwarded-Host`, and the
handler frames the body. A caller hang-up cancels the gateway request at once.
The caller's own `X-Forwarded-For` arrives unchanged, with no address added;
Next fills in `X-Forwarded-For`, `-Proto` and `-Port` from the connection only
when the caller sent none. Read
[Behind the console](../operator/trusted-proxies-and-client-ips.md#behind-the-console)
before you trust them.

### Gateway rewrites (`afterFiles`)

These paths only answer `GET`, so there's no body to copy (Next keeps at most
`middlewareClientMaxBodySize`, 16 KiB, of anything a caller sends anyway). Each
destination is `${BACKEND_INTERNAL_URL}` plus the same path.

| Source | Serves |
|---|---|
| `/health` | health check |
| `/site-updates` | the public site banner |
| `/site-config` | public deployment identity, consumed by the console's `SiteConfigProvider` |
| `/public-stats` | the daily usage snapshot behind the public `/stats` page |
| `/public-openinfra` | the live GPU, host and engine snapshot behind the public `/openinfra` page |
| `/public-openinfra/history` | that page's charts, for the range it asks for |
| `/public-openinfra/requests` | every request kept for one engine, for that page's request list |

## Why `/pgadmin` is a route handler and not a rewrite

pgAdmin must be reachable by admins only, and a rewrite, a static mapping
applied before any of your code runs, can't authenticate. So `/pgadmin` is an
app route, `apps/frontend/src/app/pgadmin/[[...path]]/route.ts`, which wins
over `afterFiles` rewrites and checks the caller before proxying. Any
authenticated proxy you write as a route handler should do the same:

- Fail closed. `verifyAdmin()` calls `GET /internal/verify-admin` with the
  caller's cookie and a 5-second timeout, and admits only an explicit `200`.
  The handler is the only guard, because pgAdmin may run without its own login
  (`PGADMIN_CONFIG_SERVER_MODE` set to `False`).
- Strip the console's session cookie before forwarding.
- Drop hop-by-hop headers (RFC 9110 §7.6.1), plus `host` and `content-length`,
  which `fetch` derives itself. On the way back, drop `content-encoding`
  (`fetch` already decompressed the body) and re-split `Set-Cookie` with
  `getSetCookie()`, because `Headers.forEach` folds repeated values together.
- Keep the app's cookies to the app. `scopeProxiedSetCookie()` drops a cookie
  named like the console's and confines the rest to `/pgadmin`, without a
  `Domain`.
- Guard the app's headers, because what pgAdmin serves runs with the console
  session's authority. `guardProxiedAppHeaders()`:
  - always sets `X-Content-Type-Options: nosniff`, since any other value leaves
    MIME sniffing on;
  - keeps `X-Frame-Options` only when it is `DENY` or `SAMEORIGIN` (pgAdmin's
    default), the two values a browser enforces, and otherwise sets
    `SAMEORIGIN`;
  - appends a matching `frame-ancestors` policy after the app's own
    `Content-Security-Policy`. Browsers obey it in place of `X-Frame-Options`
    and enforce every policy a response sends, so the app's policy can't let
    another site frame the response;
  - sets `Service-Worker-Allowed` to the requested path's directory, never
    above `/pgadmin/`, so a service worker at the bare `/pgadmin` can't claim
    `/` and every console page;
  - drops headers that act on the whole origin: `Clear-Site-Data`, `NEL`,
    `Report-To`, `Strict-Transport-Security` and `Alt-Svc`.
- Fold upstream-absolute redirects back to paths. Werkzeug builds them from the
  internal container name, which no browser can resolve;
  `foldUpstreamRedirect()` matches the hostname and rewrites them. A path under
  `/pgadmin` stays as it is. One outside it becomes that path on the console's
  origin, leading slashes collapsed to one (resolving dot segments can leave a
  `//` path, which a browser reads as another site). A relative redirect
  outside `/pgadmin` is relayed unchanged.
- Redirect with a bare path. Behind a tunnel the app sees its bind address as
  `Host`, so an absolute URL would point at `https://0.0.0.0:3001/...`. The
  handler writes `Location` itself, because `NextResponse.redirect()` accepts
  only absolute URLs.

### The trailing-slash interaction

`next.config.js` sets `skipTrailingSlashRedirect: true`, because proxied
applications own their path semantics. Otherwise Next would strip a trailing
slash, pgAdmin (Flask) or the agent web app might add it back, and the browser
would bounce between them forever. `apps/frontend/src/middleware.ts` redoes the
redirect outside `/pgadmin` and `/agents`: a 308 to the path without the slash,
built from `new URL(request.url)`, not `nextUrl.clone()`, which remembers the
incoming slash and redirects the request to itself.

Gateway paths skip the middleware, which would copy their bodies;
`redirects()` in `next.config.js` gives them the same `308`, as a bare path.
Under the `entry_split` prefixes, which requests may reach without the console,
the gateway sends it itself. Starlette's default is a `307` with an absolute
`Location` built from the `Host` and scheme it saw, `http` behind a
TLS-terminating entry.

## Adding a public path

1. Add the path to `deploy/public-paths.json`. Mark it `entry_split` only if
   deployments that split their entry should send it straight to the gateway.
   That makes it a new split prefix, and each of those deployments reruns the
   probe.
2. Choose the mechanism. A gateway path that takes a request body needs a route
   handler: a `route.ts` exporting `gatewayRoute('<its prefix>')` from
   `src/lib/server/gatewayProxy.ts` for every method. A `GET`-only path may be
   a static rule in `rewrites()`. Write a dedicated handler when the target
   must stay configurable after the build, or the request needs a check the
   destination can't make itself.
3. Name it specifically: `/prefix/thing` rather than `/prefix/:path*`, unless
   every current and future route under that prefix is authorized by
   construction.
4. Rebuild the console. After that, recreating the container changes a
   runtime handler's target; a static rewrite target needs another image build.
5. Add the path to the tables above. The tests listed under
   [The manifest](#the-manifest) fail until the manifest, the route files,
   `next.config.js` and the middleware's `matcher` agree.
