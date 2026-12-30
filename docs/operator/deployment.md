# Deployment Guide

How to expose, run, upgrade and recover a stack that already starts. If yours
doesn't start yet, begin with [Installation](installation.md#running-with-docker).

## What the stack is

`make up` starts these containers from `deploy/docker/docker-compose.yml`:

| Service | Image / build | Published on |
|---|---|---|
| `backend` | built from `deploy/docker/Dockerfile.backend` | `${BACKEND_HOST:-127.0.0.1}:${BACKEND_PORT:-8080}` |
| `frontend` | built from `deploy/docker/Dockerfile.frontend` | `${FRONTEND_HOST:-127.0.0.1}:${FRONTEND_PORT:-3001}` |
| `postgres` | `postgres:16.16` | `127.0.0.1:${DB_PORT:-5432}` |
| `nimbus-manager` | `ghcr.io/harvardmadsys/nimbus:v0.4.0` | not published |

`nimbus-manager` runs the Nimbus engines you enable in Admin and starts none by
itself. `make up` leaves it out with `NIMBUS_MANAGER=0`, with a distribution
and with pinned images; see
[Managing Nimbus in Admin](routing.md#managing-nimbus-in-admin).

On their shared `hybridinference` network the backend reaches the database as
`postgres:5432`. Under Compose, `DB_PORT` sets only the host port and `DB_HOST`
is ignored (it matters only for a backend started from source). The optional
`pgadmin` service needs the `admin` profile; see
[pgAdmin](database.md#optional-pgadmin).

## Reaching the stack

### Keeping it private: an SSH tunnel

A staging or scratch instance can keep the loopback defaults:

```bash
ssh -L 3001:127.0.0.1:3001 -L 8080:127.0.0.1:8080 <user>@<your-server>
```

```bash
# on your workstation, through the tunnel
curl -s http://localhost:8080/health
curl -s http://localhost:8080/v1/models
```

Then open `http://localhost:3001`. Keep the local end on `localhost` or
`127.0.0.1`: the refresh cookie is `Secure` by default (`COOKIE_SECURE`), which
browsers accept only over HTTPS or loopback. Port 8080 is needed because the
console calls the API at the `NEXT_PUBLIC_API_BASE` built into its image
(`http://localhost:8080`; changing it means rebuilding the frontend). The
default `CORS_ALLOWED_ORIGINS` already covers ports 3000–3002 on `localhost`
and `127.0.0.1`, and HTTPS on 8443.

### Putting it on the public internet

The stack doesn't terminate TLS and ships no reverse-proxy configuration. Point
your own proxy at `127.0.0.1:3001` (console) or `127.0.0.1:8080` (gateway)
from the host, or at `frontend:3001` / `backend:8080` from a container on the
same Docker network.

For a proxy on another machine, set `FRONTEND_HOST` in `.env` to an interface
it can reach (`0.0.0.0` for all IPv4), allow only that proxy, and run
`make up`. The console's port exposes the API too, since the console forwards
it ([The public path table](../developer/public-path-table.md)). Set
`BACKEND_HOST` only for direct gateway access. Older releases bound the console
to `0.0.0.0`; if you relied on that, set `FRONTEND_HOST` before upgrading.

List only origins you control in `CORS_ALLOWED_ORIGINS`, each in full (such as
`https://console.example.com`): a page on a listed origin can call the API with
the user's cookies and read the responses. The gateway refuses `*` and `null`,
which earlier releases accepted. A stored one is ignored with a warning; one in
the environment stops the gateway from starting.

### What your proxy still has to do

Nothing inside the stack does these. With no proxy in front (say, a tunnel
daemon connecting straight to `127.0.0.1:3001`) you silently go without them.

| Protection | What a proxy in front typically does |
|---|---|
| Next.js Server Action guard | Refuse requests with a `Next-Action` header (`if ($http_next_action) { return 403; }`), so only the console can invoke its server actions |
| Request body cap on `/v1/` | Bound request bodies (commonly `client_max_body_size 50m`). The gateway itself refuses bodies over `REQUEST_MAX_BODY_MB` (32 MiB) |
| `X-Forwarded-For` rewriting | Overwrite a client-supplied chain, so only hops the proxy added reach the gateway |
| `Strict-Transport-Security` | Send `Strict-Transport-Security: max-age=31536000; includeSubDomains` on every HTTPS response, so browsers stop making plain-HTTP requests that anyone on the path could answer with site cookies ([Cookies another host can set](#cookies-another-host-can-set)) |

The gateway trusts forwarded headers only from proxies you authorize and never
rewrites them; see [Trusted proxies and client IPs](trusted-proxies-and-client-ips.md).

The console itself refuses a request with more than 256 cookies (`431`; Chrome
and Firefox keep at most 180 for one site) or more than 512 query parameters
(`414`), and a WebSocket (`404`), which it doesn't forward.

### Cookies another host can set

Browsers send the console every cookie set for its host or any parent domain,
so another host of the site, or anyone answering a plain-HTTP request, can
plant one. The session cookie (`REFRESH_TOKEN_COOKIE_NAME`, default
`refresh_token`) therefore gets the strongest prefix the settings allow:

| Settings | Session cookie | Who else can set it |
|---|---|---|
| `COOKIE_SECURE` on, `COOKIE_DOMAIN` empty (the default) | `__Host-refresh_token` | Nobody: a browser accepts a `__Host-` cookie only from its own host, over HTTPS, on `/` and without a `Domain` |
| `COOKIE_SECURE` on, `COOKIE_DOMAIN` set | `__Secure-refresh_token`, for that domain | Every host of the site, over HTTPS |
| `COOKIE_SECURE` off | `refresh_token` | Every host of the site, and anyone who answers a plain-HTTP request |

- Compose passes the setting to the console too, which strips the cookie from
  requests to the apps it relays.
- If you write a prefix yourself, the gateway won't start with `__Host-` unless
  `COOKIE_SECURE` is on and `COOKIE_DOMAIN` empty, or with `__Secure-` unless
  `COOKIE_SECURE` is on.
- **Every browser is signed out once** when an upgrade renames the cookie
  (as it does for the default behind HTTPS) and whenever you change
  `COOKIE_SECURE` or `COOKIE_DOMAIN` in
  **Admin → Settings → Sign-in & security**. The gateway never reads the old
  name or a cookie sent twice. A setting written with `__Secure-` also renames
  the device cookie from `__Secure-<name>_device` to `<name>_device`.
- Without a `__Host-` name, a request that sends the session cookie twice gets
  a 401 with `error.type` `session_cookie_repeated`, and every copy is expired.

Another host of the site can still sign a browser out by planting a second
copy, or sign a cookieless browser in to an account of its choosing, where the
user's next actions (creating an API key, sending a request) land. Planted
copies set `Partitioned`, or nameless with a value starting `<cookie name>=`,
can't be expired by the gateway; current browsers refuse both under a
`__Host-` name. The device cookie
([The first admin account](#the-first-admin-account)) lives on `/auth`, where
`__Host-` isn't allowed. Its entries are signed, so a planted copy can't make a
browser recognized, but it can replace the browser's own entries and put its
other accounts under the shared sign-in limits. Single sign-on cookies take the
session cookie's prefix (step 5 of [Connect a provider](sso.md#connect-a-provider)).

### Sign-in requests from other pages

A form or `no-cors` fetch from any page of the site reaches the console with
the session cookie, CORS or not. So the gateway refuses state-changing requests
under `/auth` (any method but `GET`, `HEAD`, `OPTIONS`) unless the browser's
headers show the console sent them:

- `Sec-Fetch-Site: same-origin` or `none` passes.
- Other `Sec-Fetch-Site` values need a trusted `Origin`: `FRONTEND_URL`'s,
  `BASE_URL`'s or one in `CORS_ALLOWED_ORIGINS` (never `*` or `null`).
- Without `Sec-Fetch-Site`, a trusted `Origin` or the request's own host
  passes (over HTTPS while `COOKIE_SECURE` is on).
- A request with neither header (a server or script) passes.

Refusals get a 403 with `error.type` `cross_origin_request`, and the `Origin`
is logged. A console that calls the gateway on another host
(`NEXT_PUBLIC_API_BASE`) passes if its address is `FRONTEND_URL` or in
`CORS_ALLOWED_ORIGINS`. The guard covers only `/auth`; the apps relayed on the
console's origin, `/agents` and `/pgadmin`, pass as `same-origin` and must
protect themselves.

### Splitting inference traffic at the entry

By default every request goes through the console, so restarting or releasing
the console cuts long streams. An entry that routes by path (an Ingress rule, a
tunnel's path routing, a load balancer) can instead send the `entry_split`
paths of the public path manifest, `/v1` and `/anthropic`, straight to the
gateway. No entry configuration ships for this. To undo it, remove the two
rules: the console still forwards both prefixes, provided the gateway still
trusts it and its stop grace period is unchanged. A gateway release still gives
open requests 5 seconds after the stop signal.

The entry must meet these conditions on the split paths:

| # | Condition |
|---|---|
| E1 | Only paths equal to `/v1` or `/anthropic`, or starting with `/v1/` or `/anthropic/`, go to the gateway, matched after resolving `.`, `..` and percent-encoding (`/v1/%2e%2e/openapi.json` is not under `/v1`) |
| E2 | No response buffering, and no reading a whole request body before forwarding |
| E3 | Idle timeout longer than the gateway's `REQUEST_TIMEOUT_SECONDS`; any total-duration limit at least `STREAM_REQUEST_TIMEOUT_SECONDS`. Streams send a keepalive every 15 seconds |
| E4 | Body limit no lower than the gateway's own, file uploads under `/v1` included |
| E5 | A client disconnect closes the request to the gateway |
| E6 | It overwrites the client's forwarding header (`X-Forwarded-For` or `CF-Connecting-IP`) |
| E7 | Only the entry and the console can reach the gateway's port |
| E8 | It never resends a `POST` that reached the gateway; retrying a connection that failed to open is fine |
| E9 | Removing an instance from rotation stops new requests but keeps open connections; see [Handing traffic to a new gateway process](#handing-traffic-to-a-new-gateway-process) |

Split responses lack the console's `X-Frame-Options` and `Referrer-Policy`
(the gateway sends `X-Content-Type-Options: nosniff` itself), and a `502`,
`503` or `504` has the entry's body instead of the console's OpenAI-shaped
JSON. `peer_ip` in the gateway request log shows which way a request came.

#### Client addresses with the entry in front

Client addresses must resolve as before, even with the console stopped,
without trusting more: keep `TRUST_PROXY_HEADERS` on, don't trust a network
that hosts other workloads, and don't accept `unknown` addresses. With
static trust, keep the console's entry and add the entry's exact peer address
to `TRUSTED_PROXIES` (for `X-Forwarded-For`) or `TRUSTED_CLOUDFLARE_NETWORKS`
(for Cloudflare). Behind a loopback port mapping every process on the host
shares one address; fix that first. Kubernetes proxy discovery doesn't support
the split: an entry outside the discovered Service resolves to `unknown`, and
with the frontend stopped `/health/ready` returns
`503 proxy_discovery_unavailable`. Keep the console's forwarding there.

### Checking an entry split with the probe

`ops/dev/entry_split_probe.py` tests inference through the address your
clients use, with or without the split, and never retries. It runs long
streams on `/v1/chat/completions`, `/v1/responses` and
`/anthropic/v1/messages` (frame timing, end marker, usage report), fixed-rate
short requests on the same paths, and boundary checks from
`deploy/public-paths.json`: split prefixes reach the gateway, `/docs` and
`/v1/%2e%2e/openapi.json` don't respond, and a missing key gets `401`.

Point the long streams at a synthetic upstream such as the example's fake
provider (`distributions/example/fixtures/fake-openai-provider/server.py`); with
`--stream-frames 600 --frame-interval-ms 100`, a buffering entry shows up as
bursts:

```bash
PROBE_API_KEY=... python ops/dev/entry_split_probe.py \
  --base-url https://api.example.org --model probe-long --short-model probe-short \
  --expect-frames 600 --frame-interval-ms 100 --short-rate 2 --output probe.json
```

It reads the key from the variable named by `--api-key-env` (default
`PROBE_API_KEY`) and exits `0` only if nothing failed. With the split in place,
nothing may fail while you release, restart or stop the console. Run against
the gateway's own port, it reports `/docs` reachable (hence E7).

## Everyday operations

Run these from the repository root:

```bash
make up                  # start everything
make down                # stop everything (data survives; see below)
make restart             # restart everything
make restart s=backend   # restart one service
make ps                  # services and health status
make logs                # tail all logs
make logs s=backend      # tail one service
make build               # rebuild images, migrate, and restart
make build s=frontend    # rebuild one service
make migrate             # apply the schema migrations only
```

`make up` and `make build` create the external volume
`hybridinference_postgres_data` if needed and migrate with the gateway image
before starting; `make restart` migrates nothing. Pass profiles on the command
line, which outranks every env file: `make up COMPOSE_PROFILES=admin`
(comma-separated). For lasting host-local choices such as profiles and
`PGADMIN_PUBLISH`, copy `.ops.env.example` to `.ops.env` and uncomment what you
need.

The gateway image includes the tokenizer file (tiktoken's `cl100k_base`) that
token estimates use. A build that can't reach
`openaipublic.blob.core.windows.net` only warns. The gateway then downloads the
file in the background while it runs and, until it has it, estimates a token
per 4 bytes of UTF-8 and sends no default output limit upstream.

### Diagnostics, deployment and recovery

```bash
make doctor
make smoke MODEL=team-chat
make deploy BACKEND_IMAGE=registry/backend@sha256:<digest> FRONTEND_IMAGE=registry/frontend@sha256:<digest> MODEL=team-chat
make rollback MODEL=team-chat
make backup BACKUP=/private/path/gateway.dump
make restore-check BACKUP=/private/path/gateway.dump
```

- Set `GATEWAY_API_KEY` for authenticated inference checks. `make smoke` runs
  the distribution's own `smoke.py` if it has one.
- `make deploy` pulls the pinned images, migrates with the new gateway image,
  switches over and runs the acceptance smoke. If the switch or smoke fails,
  it restores the last accepted pair and checks it again. While images are
  pinned, `current.json` identifies that pair even if an interrupted deploy
  left one or both services on new images. The first deploy and a deploy
  after returning to source builds use the running pair.
- `make rollback` starts the recorded previous images without running their
  migrations. Deploying the accepted release again leaves that record alone.
- The record lives in `.ops/<distribution>/` (`.ops/none/` without a
  distribution, under a `COMPOSE_PROJECT_NAME` subdirectory if the shell sets
  it): `images.env` pins the images, `previous.json` and `current.json`
  describe the releases, written only once a release is accepted. While
  `images.env` exists, `make up`, `make migrate` and the other lifecycle
  commands use the pinned images and `make build` refuses; delete it to return
  to source builds.
- `make backup` writes `.ops/<distribution>/gateway.dump` unless you set
  `BACKUP`. The dump contains every stored secret: keep it private and copy it
  off the host. [Backup](database.md#backup) covers `make restore-check`.

### Handing traffic to a new gateway process

A release can run a new gateway process beside the old one, drain the old one,
and stop it once nothing is left, losing no request, log row or cost. (A plain
stop signal still gives open requests five seconds.)

The handoff routes exist only if the process has `HANDOFF_TOKEN`, a random
value of 32+ characters, in its environment; otherwise they return 404. They
live under `/internal/handoff`, which neither the console nor an entry
forwards. Call each process at its own address with
`Authorization: Bearer <HANDOFF_TOKEN>`. Don't use the administrator token,
which is read-only for changes wherever administrators need a second factor.

| Call | What it does |
|---|---|
| `GET /internal/handoff` | The state (`serving`, `draining` or `sealed`), the work under way, `blocking` (why a seal would fail now) and `idle` |
| `POST /internal/handoff/drain` | Begins draining |
| `POST /internal/handoff/seal` | Seals if nothing is left (200); otherwise returns 409 with `blocking` and keeps draining |
| `POST /internal/handoff/resume` | Serves normally again, from draining or sealed; this abandons a release |

A release runs in this order:

1. Start the new process and accept it: `/health/ready` returns 200 and it
   serves the acceptance requests.
2. Take the old process out of the entry's rotation (E9).
3. Drain the old process.
4. Call seal until it returns 200. Polling never holds a drain open.
5. Stop the old process.

If the seal takes longer than expected (a request can run up to
`STREAM_REQUEST_TIMEOUT_SECONDS`, an hour by default), don't stop the process.
Record the release as unfinished and read `blocking`. To abandon the release,
resume the old process and remove the new one.

A draining process still serves whatever reaches it, but `/health/ready`
returns 503 `"reason": "draining"` (`/health` stays 200), responses carry
`Connection: close`, idle connections close after five seconds, batch items and
scheduled jobs are left to the other process, and
[experiment](experiments.md) shadows stop (running ones are cancelled after
five seconds).

| `blocking` | What is left |
|---|---|
| `requests_in_flight` | A request in progress, streams included |
| `connections_open` | An open client connection, apart from the release's own calls and probes |
| `background_writes` | Work a request left behind, such as a cost increment or an alert being sent |
| `request_log_unwritten` | Request-log rows queued or being written |
| `request_log_lost` | A request-log row dropped or failed since the process started. Never clears |
| `stream_close_abandoned` | A stream close cut short after ten seconds; its billing or logging may be incomplete. Never clears |
| `batch_work_running` | A batch item, validation, sealing, delivery or sweep still running here |
| `experiments_unwritten` | An experiment shadow still running here, or a result row not yet written (dropped rows don't count) |
| `scheduled_jobs_running` | A scheduled job, or a broadcast still sending |
| `spend_unwritten` | A cost not yet added to the counters, or, in the shared spend mode, a reservation not yet settled |
| `spend_unconfirmed` | A cost waiting won't confirm: refused by the counters, a write with unknown outcome, or, in the shared spend mode, a quarantined reservation or refused increment. Never clears |

A reason that never clears keeps the process draining for life: keep it,
record the status and reconcile before stopping it. You can't force a seal, and
clearing the records isn't reconciling. An empty `blocking` also means every
recorded cost is confirmed (each ledger in `spend` reports `confirmed`).

Sealing is atomic. Afterwards every request gets 503 `instance_sealed` before
any upstream call and is counted in `requests.refused_after_seal`; any such
refusal means the handover wasn't clean. At shutdown the process logs
`handoff_state_at_shutdown`.

Run one uvicorn worker per instance; with several workers on one port, or under
gunicorn, drain and seal return 409. While two processes overlap, each enforces
per-user concurrency, login rate limits and auth blocks separately (a user can
briefly get double concurrency). Budgets are shared only in the shared spend
mode, switched on with every process stopped.

### What a change actually requires

| You changed | Do this |
|---|---|
| A setting in **Admin → Settings** | Nothing, unless marked **Restart required**: then **Restart gateway**, or `make restart s=backend` |
| A value in `.env` that stays in the environment: the database connection, ports, console values | `make up`. Containers read `env_file` only when created, so `docker compose restart` keeps the old values |
| Any other value in `.env` | Nothing, once the database has the setting; change it in Admin (see [Upgrading a deployment that kept its settings in `.env`](#upgrading-a-deployment-that-kept-its-settings-in-env)) |
| The model catalog, routing policy or alert rules | Follow the **Restart required** marker; no rebuild |
| Site configuration or branding | Applies when settings refresh; no rebuild or restart. The console reads it from `/site-config` at runtime and is neutral without a `SITE_BRANDING` document |
| A file in the mounted site-assets directory | Replace the file in the deployment overlay; no rebuild |
| `AGENT_WEB_INTERNAL_URL` or `AGENT_CONTROL_PLANE_INTERNAL_URL` | `make up`; the console reads them at runtime |
| A build-time `NEXT_PUBLIC_*` value | `make build s=frontend`; it is compiled into the browser bundle |
| Backend or frontend source | `make build`, or `make build s=<service>` |

## Configuration

The standalone stack manages its database login in Docker. Existing
deployments can keep their connection and container settings in `.env`. Manage
models, routing, alert rules and branding in Admin ([Settings stored in the
database](configuration.md#settings-stored-in-the-database)). Remove the
retired `*_CONFIG_PATH`, `DISTRIBUTION_CONFIG_PATH` and
`DISTRIBUTION_CONFIG_MODE` variables and their files. The backend ignores them
and warns at startup.

### Upgrading a deployment that kept its settings in `.env`

On first start the new backend copies every setting with a value in its
environment (`.env`, an overlay's `deploy/*.env`, the Compose passthroughs)
into the database and logs
`Imported N setting(s) from the environment into the database`. That includes
`JWT_SECRET_KEY` and `API_KEY_SECRET`, so sessions and API keys keep working
and the setup page doesn't appear.

After that the database wins and Admin marks the setting
**Environment ignored**. Delete the lines when convenient, but keep a copy of
`.env` until rollback is off the table: older releases read only the
environment. The log warns about what it doesn't copy:

- A value that conflicts with a stored setting, such as `TRUST_X_REAL_IP=1`
  while the stored `TRUST_PROXY_HEADERS` is off; the stored value wins. Check
  proxy trust after upgrading: Compose passes `TRUST_PROXY_HEADERS` with a
  default of `0`, so a stored `0` overrides a `1` in `.env`
  ([Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md)).
- `ERASURE_FENCE_SECRET`, once the erasure fence uses `API_KEY_SECRET`. Remove
  it: while it's set, the backend won't start
  ([Database](database.md#secrets-for-deleting-accounts)).

The Compose passthroughs' defaults are imported too, so a new deployment starts
with the default `FRONTEND_URL`, `CORS_ALLOWED_ORIGINS`, `SITE_NAME` and mail
sender.

### Local inference servers

The gateway container reaches the host at `host.docker.internal` (mapped with
`extra_hosts: host.docker.internal:host-gateway`). The gateway never rewrites
provider URLs, so put that address in the route; a backend running on the host
itself uses `localhost`. See [Adding a New Local Model](add-local-model.md).

```json
{
  "route": [
    {
      "kind": "openai_compat",
      "base_url": "http://host.docker.internal:8001/v1"
    }
  ]
}
```

## Health checks

Anyone can call `/health` and `/health/ready` and gets the status code and
`{"status": ...}`. An administrator's credential (a console token or
`ADMIN_TOKEN`) adds the reason, the process `instance`, the route count and
each store's state:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" http://localhost:8080/health
```

```json
{
  "status": "healthy",
  "routes_configured": 3,
  "instance": "8c1d4a7e2f6b9035",
  "database_configured": true,
  "database_connected": true,
  "stores": {
    "operational_store": {"status": "ok", "backend": "postgres", "cache": "in_memory"},
    "log_store": {"status": "ok", "backend": "postgres"}
  }
}
```

| Endpoint | Returns 503 when |
|---|---|
| `/health` | Every configured store is down, or the database was unreachable at startup (`database_unavailable_at_startup`). One store down gives `"status": "degraded"` with 200, so the container `HEALTHCHECK` won't kill a backend that still serves |
| `/health/ready` | Any configured store is down, the database was unreachable at startup, the process is draining, or Kubernetes proxy discovery has no fresh proxy set. Use it for readiness |
| `/health/deep` | Every configured store is down, or the database was unreachable at startup. It also reports each endpoint's health |

With `DB_ENABLED=false`, `database_configured` is `false` and the status is
`healthy`.

### Marking monitor traffic

`X-Probe: synthetic` on a monitor's inference requests keeps them out of
`api_logs`, the dashboards and RouteWise's learning, records no routing
observation, and adds an `X-Provider` response header naming the backend that
served it. It works only from an authenticated API key with the internal or
admin role. It never affects billing or exempts a monitor from the
[auth-failure blocklist](#a-monitor-or-service-account-is-suddenly-getting-429s).
To log marked requests anyway, turn on the `log_synthetic_probes` runtime
setting.

## Alerting

Alerts go to one Slack or WeCom (企业微信) group webhook, set in the
**Alerts** section of **Admin → Settings → Alerts** (**Notification channel**;
**None** turns notifications off). Saved URLs are write-only.

| Setting | Value |
|---|---|
| `ALERTS_ENABLED` | Turns the in-process engine on; applies after a gateway restart |
| `SLACK_ALERTS_WEBHOOK_URL` | Dedicated Slack webhook; falls back to `SLACK_WEBHOOK_URL` when empty |
| `SLACK_WEBHOOK_URL` | Slack fallback; also enables the failed-request detector |
| `WECOM_ALERTS_WEBHOOK_URL` | WeCom group webhook; also enables the failed-request detector |

Slack and WeCom are mutually exclusive. Webhook changes apply after a gateway
restart, or within about ten seconds once the `alerts.runtime` live group is
active ([Settings that apply without a restart](configuration.md#settings-that-apply-without-a-restart)).
**Send test notification** saves nothing, and a URL typed there must be the
platform's official HTTPS endpoint (`hooks.slack.com`, `hooks.slack-gov.com` or
`qyapi.weixin.qq.com/cgi-bin/webhook/send`) so an admin session can't make the
server call arbitrary addresses. A saved HTTPS URL may point elsewhere, such as
a Slack-compatible Mattermost. A WeCom message holds at most 4,096 bytes; a
longer card says how many of its lines were cut to fit.

Rules and thresholds live in the `ALERT_RULES` document (**Advanced** in the
same page); empty means built-in thresholds, and changes need a restart.
`rules.auth_failure_spike` is off by default (bad keys are background noise)
and `rules.auth_ip_blocked` is on (the blocked source is sometimes your own
monitor).

### What an auth alert tells you

An auth-failure card lists the sources and distinct address count, the key
prefixes tried and why each failed, and the paths hit; the recovery card
summarizes the incident. **Known Accounts** lists accounts whose issued keys
were refused, with `credential_state` (`revoked`, `expired`,
`user_suspended`), usually a stale monitor or CI credential. That lookup is
skipped under load or with `AUTH_FAILURE_IDENTIFY_CALLER=false`, so a card with
no account doesn't prove the traffic is external. **Arrived Via Peers** shows
the sockets that forwarded the addresses. `(capped)` counts are lower bounds.

### When email or SMS stops going out

A failed email or SMS doesn't fail the sign-up, password reset, approval or
phone code request that triggered it. Only a phone code that confirms a change
to an account answers 503 when it can't be sent.
`outbound_delivery:<channel>:<provider>`
(`rules.outbound_delivery`, on by default) pages at once when the provider
refuses the gateway's settings, such as a revoked API token, and after three
failures in a row in one gateway process otherwise. A bounce or a suppressed
address never counts. The card gives the reason, the failure count and since
when. While failures continue it repeats at most hourly; it closes once a
message goes out and five minutes pass without another failure.
**Send test email** under **Admin → Settings → Email** shows the same reason on
demand.

### Silencing alerts from the dashboard

Two controls in **Admin → Settings → Alerts** quiet alerts without touching
`ALERT_RULES`. **Alert Notifications** snoozes everything except the two
administrator-activity types for up to 24 hours (the admin API allows seven
days). **Alert Types** mutes one type, such as `auth_ip_blocked`, for an hour,
a day, a week or indefinitely; the administrator-activity types take at most a
day, confirmed by the signed-in administrator. Mutes reach every process within
seconds. An incident that opens while muted or snoozed closes without a
recovery message; one posted earlier still gets its recovery.

### Administrator activity

Every hour the backend reports what administrators (admin-role accounts;
internal accounts can't open Admin) did, in up to two separately mutable cards:

**Administrator access from a new address** (`admin_new_address`): a sign-in,
failed sign-in or session action from an address the account hadn't used in 30
days, or the admin token acting from a new address. A session acting from an
address the account never signed in from is flagged, as a stolen cookie would.
The card lists failed sign-ins last.

**Dangerous administrator actions** (`admin_dangerous_action`), including
refused attempts:

- Accounts and keys: deleting an account; removing its authenticator, mobile
  number or single sign-on identity; service-account creation or key rotation;
  revealing an API key.
- Data: exporting request logs, reading or downloading users' batch prompts or
  results, downloading or restoring a configuration backup.
- Providers and models: adding or removing a provider key or changing which
  roles it serves, provider definition changes, creating or removing a model,
  adding or retargeting a route.
- Operations: muting or snoozing alerts, purging sign-in records, lifting an
  auth-failure block, restarting the backend.
- Roles: granting admin or internal, removing admin, suspending an
  administrator, reactivating, resuming or approving an admin or internal
  account, `ADMIN_EMAILS` promotions.
- Experiments: starting or widening one, enabling them or raising limits.
- Settings: any change that
  [needs confirming](configuration.md#confirming-a-security-relevant-change),
  such as to a secret, the model catalog, a provider's address, sign-in or
  sign-up policy, client-address trust or alert routing; changes to the signup
  allowlist; and making a [join code](join-codes.md).
- An administrator's own sign-in: authenticator, recovery-code, single sign-on,
  email or mobile changes.
- Any change that needs confirming, when the confirmation is refused: a wrong
  password, too many attempts, or `ADMIN_TOKEN`, which can't confirm.

An address is an IPv4 address or an IPv6 /64. A card lists up to 20 findings
(who, what, from where, when) and counts the rest. Each finding is reported
once: a delivered card writes an `admin_activity.alerted` audit row, and the
next check, on any replica, starts there. Findings from a refused card or a
muted type wait for a later card, and snoozing doesn't hold them. A mute lasts
at most 24 hours and needs the signed-in administrator's confirmation, which
`ADMIN_TOKEN` can't give. Cards list the last seven days and count anything
older. The first check covers the preceding hour and writes an
`admin_activity.started` row.

The check is idle with no notification channel, and an action with no
recorded client address is never new
([Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md)). In `ALERT_RULES`,
`admin_activity.enabled: false` turns it off and `admin_activity.lookback_days`
(default 30, range 1–365) sets how long an address stays known; both apply
after a restart:

```json
{"admin_activity": {"enabled": true, "lookback_days": 30}}
```

### Daily alert report

Three kinds of alert can wait, as they mostly concern a provider or a caller,
so the backend counts them in one **Daily alert report** card
(`daily_alert_report`) instead of paging:

- **Concurrency**: a provider circuit opened because the upstream refused too
  many concurrent requests (`concurrency_limit_exceeded`, "Too many concurrent
  requests").
- **Credential**: an upstream rejected the gateway's credential
  (`upstream_auth`); a circuit opened because the key was invalid, expired or
  revoked or the account ran out of balance ("Insufficient balance", "Please
  recharge", `insufficient_quota`); or key-pool exhaustion bursts
  (`key_pool_exhaustion_burst`), whether keys are muted or a route has none
  left.
- **Client error**: bursts of client errors relayed from upstreams
  (`client_error_burst`), which bypass the breaker and are mostly malformed
  requests from a caller.

Everything else pages as before. An incident whose firings were all held
closes without a recovery message. Once a day (13:23 UTC by default) one
replica sends the card from alert history, even on a quiet day, with counts for
the other alert types too. A delivered report writes a
`daily_alert_report.sent` audit row where the next one starts; a refused one is
covered by the next, for up to seven days. Muting `daily_alert_report` stops
the card but held alerts stay in history. With
[alert history](alert-history.md) off (`ALERT_HISTORY_ENABLED=false`) or the
report off, nothing is held.

In `ALERT_RULES` (after a restart), `daily_report.enabled: false` turns it off,
`daily_report.hour_utc` (0–23) moves it, and `daily_report.report_only` lists
the held categories; an empty list pages everything and keeps the report.

```json
{"daily_report": {"enabled": true, "hour_utc": 13, "report_only": ["client_error", "concurrency", "credential"]}}
```

## The first admin account

Until the first administrator exists, the backend refuses every sign-up, by
email or phone.

1. Read the setup code from the gateway log. It survives restarts until setup
   completes and is logged at every start, whatever `LOG_LEVEL` is:

   ```bash
   docker logs hybridinference-gateway 2>&1 | grep 'setup code'
   ```

2. Open the console; every page redirects to `/setup` until you're done.
3. Enter the code and choose a username and password. This administrator has
   no email and signs in by username; it can add one later in
   **Account Settings → Email Address** once mail works.

Anyone who can read the gateway log or the database can create this account,
so keep both private. Wrong codes are limited to ten per client address per 15
minutes, but the right code always works. Afterwards you can close signup with the `signup_enabled` runtime
setting.

**Choose a username that's hard to guess.** `admin` is the first name anyone
tries, and attempts count before the password is checked:

| Limit | Default | Setting |
|---|---|---|
| Per username from one address | 5 in 15 minutes | `LOGIN_RATE_LIMIT_PER_15MIN` |
| Per username from all addresses | 50 in 15 minutes | `LOGIN_ACCOUNT_RATE_LIMIT_PER_15MIN` |
| Per address | 20 in an hour | `LOGIN_RATE_LIMIT_PER_HOUR_PER_IP` |

A browser that signed in to the account before has a device cookie
(`<REFRESH_TOKEN_COOKIE_NAME>_device` without any `__Host-` or `__Secure-`
prefix, valid 180 days, invalidated by changing `JWT_SECRET_KEY`) and five
attempts per 15 minutes of its own, so others' guesses can't lock it out. A
signed-in session confirming a change with the password also has five of its
own, within its address's hourly limit. Other browsers share their address's
limits, and behind the bundled console every browser has the same address
unless the gateway trusts your edge's header
([Behind the console](trusted-proxies-and-client-ips.md#behind-the-console)).

The recovery tools below need no sign-in, and `ADMIN_TOKEN`, if set, still
reaches the admin API.

### Creating an administrator without the browser

Once the migrations have run, from the repository root in the project
environment (`source .venv/bin/activate` after `make setup-dev`):

```bash
python ops/admin/create_admin.py --email you@example.com
```

It creates an account with `role='admin'`, `status='active'` and
`email_verified=TRUE` (completing first-run setup), or promotes the existing
account with that address after you retype it (`--yes` skips that). It reads
`DB_*` from `.env` and prompts for the password unless you pass `--password`.
A promoted account keeps its owner's password, so unverified or inactive
accounts (such as one awaiting approval) are refused; pass
`--promote-unverified` only for an account you know is yours.

### Resetting a forgotten password

The setup administrator has no email, so reset it on the host:

```bash
docker exec -it hybridinference-gateway python -m serving.auth.reset_password <username>
```

It reads only the `DB_*` settings, asks for the password twice (`--generate`
prints a strong one), signs the account out everywhere, and also accepts an
email address. From a source checkout, run
`uv run python -m serving.auth.reset_password <username>` at the repository
root; on a database whose migrations haven't run, give the email instead.

### Undoing a setting that breaks sign-in

Neither `.env` nor the console can fix a setting that stops sign-in. Reset it
from the command line:

```bash
docker exec -it hybridinference-gateway python -m serving.config.manage reset JWT_ALGORITHM
```

`list`, `get KEY`, `set KEY VALUE` and `reset KEY` validate like Admin and
never print secrets. Pass a secret on standard input with
`set KEY --value-file -` to keep it out of the process list and shell history
([Without the console](configuration.md#without-the-console)). Changes apply
within about ten seconds, or after a restart for **Restart required** settings.

### Promoting accounts with `ADMIN_EMAILS`

`ADMIN_EMAILS` (**Security** in **Admin → Settings → Sign-in & security**)
promotes the account with a listed address to administrator; the first
administrator doesn't need it. Promotion happens at sign-in, token refresh and
gateway restart, only while the account still has the default `free` role and
a verified address, in one write that re-checks the account (a role, address or
authenticator change made meanwhile wins). Each promotion writes an
`admin_emails.promote` audit row (system actor, the account as target, the
address, and the trigger `sign_in`, `token` for a refresh or account switch, or
`startup`) and shows up as a [dangerous action](#administrator-activity).
Permanently deleting the account keeps the row without the address.

#### Taking the role away

While its address is listed, an account above `free` can't be lowered to
`free`, since `ADMIN_EMAILS` would promote it again once it qualifies (verified
address, plus an authenticator where `ADMIN_TWO_FACTOR_REQUIRED` requires one).
The 409 comes before any confirmation is checked, so no password or code is
spent.

- To remove an administrator for good, delete the address from `ADMIN_EMAILS`
  first, then change the role once that applies (about ten seconds).
- To contain a compromised administrator now, suspend the account, which
  revokes its sessions and API keys. Send the suspension alone: a request that
  also lowers the role to `free` is refused whole and suspends nothing.
- API keys you had suspended with `PATCH /admin/api-keys/{user_id}` stay
  suspended after you suspend and reactivate the account, so it can't make new
  ones. Send `{"status": "active"}` there to let the same keys work again, or
  `DELETE /admin/api-keys/{user_id}` to revoke them.

Roles other than `free` stay as you set them.

#### Verified addresses

An address is verified when its owner opens the mailed link and presses
**Verify this address**, or confirms it in **Account Settings → Email Address**;
merely opening the link (as a mail scanner does) verifies nothing, though
`GET /auth/verify-email` still verifies sign-up links for clients that call it.
The console describes a link with `POST /auth/verify-email/preview`, which
changes nothing, and verifies it with `POST /auth/verify-email`.
Accounts made by single sign-on or `ops/admin/create_admin.py` start verified;
sign-up never marks an address verified. With
`signup_require_email_verification` off, accounts sign in unverified and
**Account Settings** offers to send the link.

Verification is on by default and needs working mail: `SMTP_HOST`,
`SMTP_USER` and `SMTP_PASSWORD` with `EMAIL_PROVIDER=smtp`, or
`CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_EMAIL_API_TOKEN` with `cloudflare`.
There's no default mail service
([Email and SMS delivery providers](configuration.md#email-and-sms-delivery-providers)).
`ADMIN_EMAILS` is also the default recipient list for signup approval mail,
unless `SIGNUP_NOTIFY_EMAILS` is set.

#### Giving a new administrator an account

Public sign-up refuses a listed address as if another account had it;
otherwise a stranger could pick the password and the real owner would promote
that account by verifying. Instead, create the account with
`ops/admin/create_admin.py`, have the owner sign up and verify before you list
the address, or grant the role in **Admin → Users**.

With `ADMIN_TWO_FACTOR_REQUIRED` on, a listed account is promoted only at the
first sign-in or refresh after it adds an authenticator; until then
**Account Settings** says administrator access is off. Anyone with the password
could add theirs first, so have the owner enroll at
`/dashboard/settings#two-factor` before you list the address.

#### Adding an address to an existing account

**Account Settings → Email Address** (`POST /auth/email/bind`) mails a link to
the new address. Opening it adds nothing: the page shows which account asked,
and only that account, signed in, can confirm
(`POST /auth/email/bind/confirm`).

- An account without the `admin` role can't add a listed address this way,
  since whoever asks chose its password. The request, or a confirmation after
  the address was listed, is refused as if another account had it. Grant the
  role in **Admin → Users** instead.
- Before listing an address an account already has, check in
  **Admin → Users** whose it is: the role goes to whichever account has it, as
  soon as it's verified, whoever asked for the link. List it only once that
  account verified it and you know it's the owner's.
- Limits: three links an hour per inbox (`+tag` and Gmail dot variants count
  as one), five per account, and ten per client address shared with
  password-reset and verification mail. Any signed-in account can use up an
  inbox's three and block its owner for the hour. Requests count before the
  address is looked up, so refusals don't reveal whether it's taken. An address
  another account has, or a listed one, gets no mail and its owner isn't told.

#### Addresses that earlier releases marked verified

Earlier releases marked addresses verified at sign-up whenever verification
was off, so **Admin → Users** may show unproven addresses as verified. Before
listing such an address, make its owner prove it again via the link in
**Account Settings**:

```sql
UPDATE users SET email_verified = FALSE WHERE id = '<the account id>';
```

Turning `signup_require_email_verification` on blocks every unverified account,
including ones from when it was off, until the owner follows such a link. Turn
it on only with working mail.

### Requiring two-factor authentication of administrators

Any account can add a TOTP authenticator in
**Settings → Two-Factor Authentication**, get ten recovery codes (shown once),
and then confirm lasting changes such as raising a role, minting a key for
another account or exporting secrets with a six-digit code.
`ADMIN_TWO_FACTOR_REQUIRED=true` in `.env` (environment only, so no admin
session can turn it off) makes one a condition of admin access:

- a console session reaches the Admin API and pgAdmin only after a code, and
  again in a different kind of client;
- an administrator without one has no admin access, and only an account with
  one can be given `admin` in **Admin → Users** or by `ADMIN_EMAILS`, or be
  approved, reactivated or resumed while holding it
  (`ops/admin/create_admin.py`, run on the host, doesn't check);
- `ADMIN_TOKEN` becomes read-only, so move automation that writes with it
  first.

Enroll administrators first: until an account has one, anyone with its
password can enroll theirs. **Admin → Users** shows who has one and removes a
lost one. `TWO_FACTOR_STEP_UP_MINUTES` (default 10) is how long a
code keeps confirming changes.

```{warning}
An administrator who loses both the device and the recovery codes cannot reach
the Admin API. Another administrator removes the authenticator in
**Admin → Users** (`POST /admin/users/{user_id}/two-factor/reset`). If there is
no other administrator, delete it in the database and add a new one with the
account's password:

    DELETE FROM user_two_factor WHERE user_id = '<the account id>';
```

## Database

PostgreSQL runs in the `postgres` service, with data in the volume
`hybridinference_postgres_data`. [Database](database.md) covers the schema,
backups and pgAdmin.

### Applying schema migrations

Migrate with the image you're about to start while the old one still serves,
and start the new one only if that succeeds:

| Deployment | The step |
|---|---|
| The bundled Compose stack | `make migrate`; `make up` and `make build` run it for you |
| Pinned images (`make deploy`) | `make deploy` runs it before switching over; `make rollback` never runs an older image's migrations |
| A systemd unit (`deploy/systemd/`) | `.venv/bin/python -m migrations upgrade` in the unit's working directory, with its environment, before `systemctl restart` |

In your own deploy script:

- Migrate with the same image, by digest, that you start. Images with versioned
  migrations have the label `org.hybridinference.schema.migrations=alembic`.
- Once the database has a compatibility floor (`python -m migrations status`),
  never start an unlabelled gateway image, even to roll back: it ignores the
  floor and creates its own tables. `make rollback` and a failed
  `make deploy`'s restore refuse them.
- Use a one-off container with `--no-deps`, after checking the database is
  up, or Compose may recreate the database. If the backend pins an
  `ipv4_address`, give migrations their own service (same image and `DB_*`,
  only the database network, a profile so `up` skips it), or Docker fails with
  `Address already in use`.
- If the script comes in on stdin (`ssh host bash -s`), run the one-off with
  `</dev/null`: `compose run` reads stdin even with `-T` and swallows the rest.
- Don't migrate on every start (a `service_completed_successfully` dependency,
  an init container); every restart would wait on table locks.
- If the step fails, stop. Exit status 75 means a lock wasn't available in
  time; retry later.

The backend won't start on an unmigrated database, so get this step working
before the first labelled image arrives.

## Troubleshooting

### A service will not start

```bash
make logs s=backend
make ps
```

| Message | Fix |
|---|---|
| `required variable DB_NAME is missing a value: DB_NAME must be set in .env file` | Compose stopped before starting anything. Set `DB_NAME`, `DB_USER` and `DB_PASSWORD` in `.env`; on a standalone install with a generated login, remove all three instead |
| Port already in use | Override `BACKEND_PORT`, `FRONTEND_PORT` or `DB_PORT` in `.env` |
| Database connection failed | Check the `postgres` health in `make ps` |
| `The database records no schema version` or `The database is at revision …, behind this code's …` | Run `make migrate` (or [your deployment's step](#applying-schema-migrations)), then start the backend |
| `Configuration load failed after 3 attempts`, then `Authentication configuration incomplete` | The backend could not read its settings from the database. Fix the connection; do not add secrets to `.env` |
| The console shows a configuration error with a retry button | The console could not get a valid `/site-config` from the backend within three seconds. Check the frontend logs and the backend, then retry |

### The backend's memory after large requests

So that a burst of large requests doesn't leave memory held long afterwards,
the backend pins glibc's mmap threshold at its initial 128 KiB and logs
`Allocator: glibc mmap threshold fixed at 128 KiB`. Your own
`MALLOC_MMAP_THRESHOLD_`, or `glibc.malloc.mmap_threshold` in
`GLIBC_TUNABLES`, wins. Other C libraries are left alone.

### A monitor or service account is suddenly getting 429s

`Too many authentication failures from this IP. Temporarily blocked.` means
the source hit `AUTH_FAILURE_BLOCK_THRESHOLD` failures within
`AUTH_FAILURE_BLOCK_WINDOW_SEC` (200 in a day by default) and is blocked for
`AUTH_FAILURE_BLOCK_DURATION_SEC` (a day). Wrong `ADMIN_TOKEN`,
`GATEWAY_GRANT_DISPATCH_TOKEN` and `OPENINFRA_INGEST_TOKEN` values count too.

It usually hits your own caller after a key rotation or revocation. The block
is checked first, so fixing the key doesn't lift it, and the 429 hides the
underlying 401 or 403. To find the caller, turn on the
`log_rejected_requests` runtime setting: refusals show in **Recent Requests**
as `ip_blocked` rows with the key's account and state (`revoked`, `expired`,
`user_suspended`). A row without a user is unresolved, not proof of a
stranger. Fix the credential, then clear the block from a different address
(the blocked source can't use the admin token either):

```bash
# Which sources is this worker refusing?
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  http://localhost:8080/admin/auth-blocks

# Lift one. `ip` takes a raw address, or a bucket key exactly as listed
# (IPv6 sources are bucketed to their /64).
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"ip": "203.0.113.7"}' \
  http://localhost:8080/admin/auth-blocks/clear
```

`cleared: false` means nothing was blocked. To exempt a source, add it to
`AUTH_FAILURE_BLOCK_EXEMPT_IPS` (comma-separated addresses or CIDRs) in
**Admin → Settings → Sign-in & security**; its failures stop counting and any
current block stops applying. The blocklist is per process and in memory: a
restart clears it, and each worker has its own.

### Changing a shared token

`ADMIN_TOKEN`, `GATEWAY_GRANT_DISPATCH_TOKEN` and `OPENINFRA_INGEST_TOKEN` are
each shared by all their callers (your scripts and monitors, the cloud agent's
control plane, the OpenInfra reporters). A caller still sending the old value
fails every call, and at `AUTH_FAILURE_BLOCK_THRESHOLD` its address is blocked
along with every API key used from it. To rotate one:

1. Add the callers' addresses to `AUTH_FAILURE_BLOCK_EXEMPT_IPS`, keeping the
   entries already there.
2. Set the new value on the gateway and on every caller.
3. Once every caller succeeds again, remove the addresses you added.

Callers whose address the gateway can't resolve share one brief per-process
block (200 failures in a minute by default) that no entry can exempt; get their
addresses resolved first
([Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md)).
`OPENINFRA_HISTORY_PASSWORD` (for the fine OpenInfra history) is shared and
counted the same way: each browser tab with the old one fails once, so tell
your readers when you change it. It can be any length, since it only limits
costly reads and protects no data. Tokens need at least 32 printable characters
without spaces (for example `openssl rand -hex 32`); a shorter stored value
doesn't apply, and a shorter environment value stops the gateway starting.

### Resetting the stack

The database and its managed login survive `make down` and `docker compose
down -v`. Both volumes are external. Removing only the data volume starts an
empty database with the same login. Keep `hybridinference_postgres_login` for
as long as you need access to the data.

```bash
make down
docker volume rm hybridinference_postgres_data
make up   # docker-volumes recreates it empty; Postgres re-initialises
```

The backend then starts fresh: new secrets unless `.env` supplies them, the
settings still in `.env` imported, and a new setup code.

```{warning}
`docker volume rm` is irreversible and takes every account, API key, request
log and stored setting with it. Take a `pg_dump` first if any of it matters.
```

pgAdmin's volume is separate; see [Resetting pgAdmin](database.md#resetting-pgadmin).
