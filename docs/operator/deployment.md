# Deployment Guide

Use this guide once your stack starts and you want to run it for real: reach it
privately or from the internet, operate and upgrade it, create the first
administrator, set up alerts, and recover when something goes wrong. If the
stack doesn't start yet, begin with
[Installation](installation.md#running-with-docker).

## What the stack is

`make up` starts three containers from `deploy/docker/docker-compose.yml`:

| Service | Image / build | Published on |
|---|---|---|
| `backend` | built from `deploy/docker/Dockerfile.backend` | `${BACKEND_HOST:-127.0.0.1}:${BACKEND_PORT:-8080}` |
| `frontend` | built from `deploy/docker/Dockerfile.frontend` | `${FRONTEND_HOST:-127.0.0.1}:${FRONTEND_PORT:-3001}` |
| `postgres` | `postgres:16.16` | `127.0.0.1:${DB_PORT:-5432}` |

All three ports are published on loopback by default. The containers share the
`hybridinference` network, where the backend reaches the database as
`postgres:5432`.

Under Compose, `DB_PORT` in `.env` sets only the host side of the database's
port, and `DB_HOST` is ignored. `DB_HOST` matters only for a backend you start
from source.

The optional `pgadmin` service starts only with the `admin` profile; see
[pgAdmin](database.md#optional-pgadmin).

## Reaching the stack

You can keep the stack private and reach it through an SSH tunnel, or put it
behind a reverse proxy on the public internet. The public route needs more
care: the sections after the tunnel cover what your proxy has to add, how the
gateway guards its cookies and sign-in requests, and how to send inference
traffic straight to the gateway.

### Keeping it private: an SSH tunnel

A staging or scratch instance can keep the loopback defaults. Forward both
ports from your workstation:

```bash
ssh -L 3001:127.0.0.1:3001 -L 8080:127.0.0.1:8080 <user>@<your-server>
```

Then open `http://localhost:3001`.

Keep the local end on `localhost` or `127.0.0.1`. The refresh cookie is
`Secure` by default (`COOKIE_SECURE`), and browsers accept a `Secure` cookie
only over HTTPS or from a loopback origin.

You forward port 8080 as well because the console calls the API at the
`NEXT_PUBLIC_API_BASE` built into its image, `http://localhost:8080` by
default. Changing that address needs a frontend rebuild.

Check that the stack answers:

```bash
curl -s http://localhost:8080/health
curl -s http://localhost:8080/v1/models
```

A tunnel needs no CORS change: the default `CORS_ALLOWED_ORIGINS` covers ports
3000, 3001 and 3002 on `localhost` and `127.0.0.1`, and HTTPS on port 8443.

### Putting it on the public internet

Nothing in the stack terminates TLS, and this repository ships no reverse-proxy
configuration, so you bring your own proxy. Point it at:

- `127.0.0.1:3001` for the console, or `127.0.0.1:8080` for direct gateway
  access, from a proxy on the host;
- `frontend:3001` or `backend:8080` from a proxy container on the same Docker
  network.

For a proxy on another machine, set `FRONTEND_HOST` in `.env` to an interface it
can reach (`0.0.0.0` for all IPv4 interfaces), restrict access to that proxy,
and run `make up`. The console also forwards the API, so exposing its port
exposes the API too. Set `BACKEND_HOST` only if you need direct gateway access.

Releases before the loopback default bound the console to `0.0.0.0`. If you
relied on that, set `FRONTEND_HOST` before you upgrade.

The proxy doesn't decide which paths the console serves itself and which it
forwards: `deploy/public-paths.json` and `next.config.js` do. See
[The public path table](../developer/public-path-table.md).

List only origins you control in `CORS_ALLOWED_ORIGINS`, each one in full, such
as `https://console.example.com`. A page on a listed origin can call the API
with the signed-in user's cookies and read the answers. That's why the gateway
refuses `*` and `null`: either would let any site do that.

Earlier releases accepted them. Now:

- a stored `*` or `null` is ignored with a warning, and the list from the
  environment or the default applies in its place;
- one in the environment stops the gateway from starting until you correct the
  variable or store a list of origins.

### What your proxy still has to do

Nothing inside the stack provides the protections below; your proxy has to. If
nothing sits in front (a tunnel daemon connecting straight to
`127.0.0.1:3001`, say), you have none of them, and nothing warns you:

| Protection | What a proxy in front typically does |
|---|---|
| Next.js Server Action guard | Refuse requests carrying a `Next-Action` header (`if ($http_next_action) { return 403; }`), so nobody outside the console can invoke its server actions |
| Request body cap on `/v1/` | Bound request bodies (commonly `client_max_body_size 50m`). The gateway itself refuses bodies over `REQUEST_MAX_BODY_MB` (32 MiB) |
| `X-Forwarded-For` rewriting | Overwrite a client-supplied chain, so only hops the proxy added reach the gateway |
| `Strict-Transport-Security` | Send `Strict-Transport-Security: max-age=31536000; includeSubDomains` with every HTTPS answer, so browsers stop making the plain-HTTP requests that anyone on the network path could answer with cookies for the site; see [Cookies another host can set](#cookies-another-host-can-set) |

The gateway reads forwarded headers only from proxies you authorize, but it
never rewrites them; see
[Trusted proxies and client IPs](trusted-proxies-and-client-ips.md).

### Cookies another host can set

A browser sends the console every cookie set for the console's host and for
each domain above it. That lets two kinds of outsider plant a cookie for the
whole site:

- any other host of the same site, such as a staging deployment or a
  documentation host;
- anyone who answers one of the browser's plain-HTTP requests.

The browser then sends that cookie beside the console's own, or alone when it
holds none of its own.

To limit this, the gateway names the session cookie after
`REFRESH_TOKEN_COOKIE_NAME` (`refresh_token` unless you set it) with the
strongest prefix the cookie settings allow:

| Settings | Session cookie | Who else can set it |
|---|---|---|
| `COOKIE_SECURE` on, `COOKIE_DOMAIN` empty (the default) | `__Host-refresh_token` | Nobody: a browser accepts a `__Host-` cookie only from its own host, over HTTPS, on `/` and without a `Domain` |
| `COOKIE_SECURE` on, `COOKIE_DOMAIN` set | `__Secure-refresh_token`, for that domain | Every host of the site, over HTTPS |
| `COOKIE_SECURE` off | `refresh_token` | Every host of the site, and anyone who answers a plain-HTTP request |

Compose passes the setting to the console too, so the console keeps the cookie,
under each of these names, from the apps it relays.

If you write a prefix into the setting yourself, you get at least that prefix's
protection. The gateway refuses to start with:

- a `__Host-` name unless `COOKIE_SECURE` is on and `COOKIE_DOMAIN` is empty;
- a `__Secure-` name unless `COOKIE_SECURE` is on.

**Upgrading signs every browser out once where the name changes**, as it does
for the default `refresh_token` behind HTTPS. Earlier releases named the cookie
exactly as the setting did. The gateway never reads the cookie under its old
name, because another host can set that one; the browser's next sign-in, or
signing out, expires it.

A setting written with `__Secure-` also renames the device cookie, from
`__Secure-<name>_device` to `<name>_device`, so its browsers sign in once
without the device entries they held.

Changing `COOKIE_SECURE` or `COOKIE_DOMAIN` later, in
**Admin → Settings → Sign-in & security**, also signs every browser out once.
Either the cookie's name changes, as the table shows, or the cookie is set for
the new domain beside the copy the browser already holds. The gateway reads
neither the old name nor a cookie sent twice.

Where the name isn't `__Host-`, the gateway never chooses between two copies of
the session cookie. A request that carries it more than once gets a 401 whose
`error.type` is `session_cookie_repeated`, and every copy that reached the
request is expired, so the browser signs in again from a clean slate. A sign-in
from such a browser starts a browser session of its own.

Even so, another host can still:

- sign any browser out, by setting a second copy;
- sign a browser that holds no session cookie in to an account of the other
  host's choice, by setting the only copy. That covers a browser that never
  signed in, one that signed out, and one just answered with that 401. The
  console then shows that account, and whatever the user does there, such as
  creating an API key or sending a request, happens in it.

The gateway also can't expire two kinds of copy, because a browser replaces
neither with the cookie the gateway sets:

- a copy set `Partitioned`;
- a copy set without a name whose value starts with the cookie's name and `=`.

Current browsers let no other host set either under a `__Host-` name.

The device cookie (see [The first admin account](#the-first-admin-account))
lives on `/auth`, a path `__Host-` forbids, so its name has no prefix and
another host can set it as well. Its entries are signed, so a planted copy
can't make a browser recognized. Its entries can still take the place of the
browser's own when the browser next signs in, and the browser's other accounts
then sign in from it under the shared limits.

Single sign-on's cookies take the same prefix as the session cookie; see step 6
of [Connect a provider](sso.md#connect-a-provider).

### Sign-in requests from other pages

Every page of the same site can send requests to the console, and the browser
attaches the session cookie to them. A form or a `no-cors` fetch from another
host of the site needs no CORS permission. So the gateway refuses a request
under `/auth` that can change something (any method but `GET`, `HEAD` and
`OPTIONS`) unless the headers the browser sets show that the console sent it:

- `Sec-Fetch-Site: same-origin` or `none` passes: that's the console's own
  page, or the user typing an address.
- Any other `Sec-Fetch-Site` passes only with an `Origin` the deployment trusts:
  that of `FRONTEND_URL`, of `BASE_URL`, or one in `CORS_ALLOWED_ORIGINS`, read
  on each request. Neither `*` nor `null` is trusted.
- Without `Sec-Fetch-Site`, as from an older browser, the request passes when its
  `Origin` is trusted or is the host the request was sent to, over HTTPS while
  `COOKIE_SECURE` is on.
- A request with neither header, from a server or a script, passes.

A refused request gets a 403 whose `error.type` is `cross_origin_request`, and
the gateway logs the `Origin` it refused.

The console relays both headers as the browser sent them, so its own pages
pass. A console that calls the gateway on another host (`NEXT_PUBLIC_API_BASE`)
passes when its address is `FRONTEND_URL` or is in `CORS_ALLOWED_ORIGINS`,
which its requests need anyway.

The apps the console relays on its own origin, `/agents` and `/pgadmin`, pass
as well: their requests are `same-origin`, and the guard can't tell them from
the console's. The guard covers `/auth` alone, so those apps rely on their own
protection against requests from other pages.

### Splitting inference traffic at the entry

By default every request goes through the console, so releasing or restarting
the console interrupts long streams just as a gateway release does. If your
entry routes by path (an Ingress rule, a tunnel's path routing, a load
balancer), it can instead send the paths the public path manifest marks
`entry_split`, `/v1` and `/anthropic`, straight to the gateway, and everything
else to the console.

The split is optional, and this repository ships no entry configuration for it.
To roll it back, remove the entry's two rules: the console image still forwards
both prefixes. That works as long as the gateway still trusts the console and
the console's stop grace period is unchanged. A gateway release still gives
open requests 5 seconds after the stop signal.

On the split paths, the entry must meet these conditions:

| # | Condition |
|---|---|
| E1 | It sends to the gateway only a path equal to `/v1` or `/anthropic`, or starting with `/v1/` or `/anthropic/`, matched after resolving `.` and `..` segments and percent-encoding (`/v1/%2e%2e/openapi.json` is not under `/v1`) |
| E2 | It does not buffer responses, and does not read a whole request body before forwarding it |
| E3 | Its idle timeout is longer than the gateway's `REQUEST_TIMEOUT_SECONDS`, and any limit on a request's total duration is no shorter than `STREAM_REQUEST_TIMEOUT_SECONDS`. Streams send a keepalive every 15 seconds |
| E4 | Its request body limit is no lower than the gateway's own, including file uploads under `/v1` |
| E5 | When the client disconnects, it closes the request to the gateway |
| E6 | It overwrites the forwarding header the client sent (`X-Forwarded-For` or `CF-Connecting-IP`) |
| E7 | Only the entry and the console can reach the gateway's port |
| E8 | It does not resend a `POST` once it has reached the gateway; retrying when the connection could not be established is fine |
| E9 | Taking an instance out of rotation stops new requests but keeps open connections; see [Handing traffic to a new gateway process](#handing-traffic-to-a-new-gateway-process) |

Clients see the gateway's own answers, with two differences:

- the `X-Frame-Options` and `Referrer-Policy` page headers aren't sent (the
  gateway adds `X-Content-Type-Options: nosniff` itself);
- when the gateway is down, the `502`, `503` or `504` carries the entry's body,
  not the console's OpenAI-shaped JSON.

To see which way a request went, compare the gateway's request log, whose
`peer_ip` names the process that connected, with the entry's access log.

#### Client addresses with the entry in front

Requests through the entry must resolve to the same client addresses as before,
with the console stopped. Don't get there by trusting more: keep
`TRUST_PROXY_HEADERS` on, don't add a network that holds other workloads to a
trust list, and don't treat an `unknown` address as normal.

With static trust, keep the console's own entry and add the entry's exact peer
address, as the gateway sees it:

- to `TRUSTED_PROXIES`, for an entry that writes `X-Forwarded-For`;
- to `TRUSTED_CLOUDFLARE_NETWORKS`, for Cloudflare.

If the gateway can't tell the entry's connections from other processes' (behind
a loopback port mapping, every process on the host shares one address), solve
that first.

Kubernetes proxy discovery doesn't support the split. An entry outside the
discovered Service resolves to `unknown`, and with the frontend stopped the
discovered set is empty and `/health/ready` answers
`503 proxy_discovery_unavailable`. A deployment that uses discovery keeps the
console's forwarding.

### Checking an entry split with the probe

`ops/dev/entry_split_probe.py` tests the inference path from outside, through
the address your clients use, on either topology. It never retries, so every
failed request counts. It runs:

- long streams on `/v1/chat/completions`, `/v1/responses` and
  `/anthropic/v1/messages`, checking each frame's timing, the end marker and the
  usage report;
- short requests on the same paths at a fixed rate;
- boundary checks from `deploy/public-paths.json`: split prefixes reach the
  gateway, unpublished paths such as `/docs` and `/v1/%2e%2e/openapi.json`
  don't answer, and a missing key gets `401`.

Point the long streams at a synthetic upstream. The example's fake provider
(`distributions/example/fixtures/fake-openai-provider/server.py`), started with
`--stream-frames 600 --frame-interval-ms 100`, sends 600 numbered frames 100 ms
apart. An entry that buffers shows up as frames arriving in bursts:

```bash
PROBE_API_KEY=... python ops/dev/entry_split_probe.py \
  --base-url https://api.example.org --model probe-long --short-model probe-short \
  --expect-frames 600 --frame-interval-ms 100 --short-rate 2 --output probe.json
```

The probe reads the key from the variable `--api-key-env` names
(`PROBE_API_KEY` by default). Its exit status is `0` only when nothing failed.

Run it while you release, restart or stop the console: with the split in place,
nothing may fail. If you run it against the gateway's own port, it reports
`/docs` as reachable; that's why E7 keeps the port private.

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
`hybridinference_postgres_data` if it's missing, apply the schema migrations
with the backend image, and then start the services. `make restart` migrates
nothing.

Name optional profiles on the command line, which outranks every env file:
`make up COMPOSE_PROFILES=admin` (a comma-separated list). To keep host-local
choices such as profiles and `PGADMIN_PUBLISH` across commands, copy
`.ops.env.example` to `.ops.env` and uncomment what this host needs.

### Diagnostics, deployment and recovery

```bash
make doctor
make smoke MODEL=team-chat
make deploy BACKEND_IMAGE=registry/backend@sha256:<digest> FRONTEND_IMAGE=registry/frontend@sha256:<digest> MODEL=team-chat
make rollback MODEL=team-chat
make backup BACKUP=/private/path/gateway.dump
make restore-check BACKUP=/private/path/gateway.dump
```

Set `GATEWAY_API_KEY` for authenticated inference checks. `make smoke` runs the
distribution's own `smoke.py` when it ships one.

`make deploy` records the running artifacts, pulls the pinned images, runs the
migrations with the new backend image, switches the services and runs the
acceptance smoke. If anything fails after the switch, including an
interruption, it restores the previous images and runs the acceptance on them.

`make rollback` starts the recorded previous images without running their
migrations.

The record lives in `.ops/<distribution>/` (`.ops/none/` without a
distribution, in a subdirectory named after `COMPOSE_PROJECT_NAME` when the
shell sets it):

- `images.env` pins the images;
- `previous.json` and `current.json` name the releases.

A deploy writes them only once its release is accepted. While `images.env`
exists, `make up`, `make migrate` and the other lifecycle commands start the
pinned images, and `make build` refuses. Delete `images.env` to return to
source builds.

`make backup` writes to `.ops/<distribution>/gateway.dump` unless you set
`BACKUP`. The dump holds every stored secret, so keep it private and copy it off
the host. [Backup](database.md#backup) describes `make restore-check`.

### Handing traffic to a new gateway process

A release can start a new gateway process beside the old one and stop the old
one only when it has nothing left: no request cut short, no request-log row or
cost lost. Instead of waiting a fixed time, the release asks the old process
whether it's done. Stopping with a signal works as before: open requests get
five seconds, then are cancelled.

The handoff routes exist only when the process has `HANDOFF_TOKEN` in its
environment, a random value of at least 32 characters; otherwise they answer
404. They live under `/internal/handoff`, which no public path list includes, so
neither the console nor an entry forwards them. Call each process at its own
address with `Authorization: Bearer <HANDOFF_TOKEN>`. Don't use the
administrator token here: wherever administrators need a second factor, it's
read-only for changes.

| Call | What it does |
|---|---|
| `GET /internal/handoff` | The state (`serving`, `draining` or `sealed`), the work under way, `blocking` (why a seal would fail now) and `idle` |
| `POST /internal/handoff/drain` | Begins draining |
| `POST /internal/handoff/seal` | Seals if nothing is left (200); otherwise answers 409 with `blocking` and keeps draining |
| `POST /internal/handoff/resume` | Serves normally again, from draining or sealed; this abandons a release |

A release runs in this order:

1. Start the new process and accept it: `/health/ready` answers 200 and it
   serves the acceptance requests.
2. Take the old process out of the entry's rotation (E9).
3. Drain the old process.
4. Call seal until it answers 200. Polling never holds a drain open.
5. Stop the old process.

If the seal doesn't succeed in the time you expect, don't stop the process.
Keep it, record the release as unfinished, and read `blocking`. The longest a
request may run is `STREAM_REQUEST_TIMEOUT_SECONDS`, an hour by default. To
abandon the release, resume the old process and remove the new one.

A draining process still serves every request that reaches it. While it
drains:

- its `/health/ready` answers 503 with `"reason": "draining"` (`/health` stays
  200);
- every response carries `Connection: close`, and idle connections are closed
  after five seconds;
- it claims no new batch items and runs no scheduled jobs; the other process
  does;
- it copies no request for an [experiment](experiments.md), and cancels the
  shadows still running five seconds into the drain.

`blocking` lists what's left:

| `blocking` | What is left |
|---|---|
| `requests_in_flight` | A request in progress, streams included |
| `connections_open` | An open client connection, other than the release's calls and probes |
| `background_writes` | Work a request left behind, such as a cost increment or an alert being sent |
| `request_log_unwritten` | Request-log rows queued or being written |
| `request_log_lost` | A request-log row that was dropped or failed to write since the process started. Never clears |
| `stream_close_abandoned` | A stream whose close took more than ten seconds and was cut short, so its billing or logging may be incomplete. Never clears |
| `batch_work_running` | A batch item, validation, sealing, delivery or sweep still running here |
| `experiments_unwritten` | An experiment's shadow still running here, or a result row not yet written. A row that was dropped does not count |
| `scheduled_jobs_running` | A scheduled job, or a broadcast still sending |
| `spend_unwritten` | A cost not yet added to the counters, or, in the shared spend mode, a reservation not yet settled |
| `spend_unconfirmed` | A cost that waiting will not confirm: one the counters refused, a write with an unknown outcome, or, in the shared spend mode, a quarantined reservation or refused increment. Never clears |

The three reasons that never clear keep the process draining for as long as it
lives. Keep the process, record what the status reports, and reconcile before
you stop it. There's no way to force a seal, and clearing the records isn't
reconciling.

An empty `blocking` also means every cost the process recorded is confirmed in
the counters (each ledger in `spend` reports `confirmed`).

Checking and switching to `sealed` happen in one step. After that, every
request is refused with 503 and the code `instance_sealed` before any upstream
call, and counted in `requests.refused_after_seal`. A release that saw any such
refusal didn't hand over cleanly. At shutdown the process logs its state (event
`handoff_state_at_shutdown`).

Run one uvicorn worker per instance: with several workers behind one port, or
under gunicorn, drain and seal answer 409.

While two processes run side by side, each enforces per-user concurrency, login
rate limits and auth blocks on its own, so a user can briefly have twice their
concurrent requests. Budgets are shared only in the shared spend mode, which you
switch on with every process stopped.

### What a change actually requires

Most changes need neither a rebuild nor a restart. Find what you changed:

| You changed | Do this |
|---|---|
| A setting in **Admin → Settings** | Nothing, unless it is marked **Restart required**: then select **Restart backend**, or run `make restart s=backend` |
| A value in `.env` that stays in the environment: the database connection, ports, console values | `make up`. A container reads its `env_file` when it is created, so `docker compose restart` keeps the old environment |
| Any other value in `.env` | Nothing happens once the database has the setting; change it in Admin. See [Upgrading a deployment that kept its settings in `.env`](#upgrading-a-deployment-that-kept-its-settings-in-env) |
| The model catalog, routing policy or alert rules | Follow the **Restart required** marker; no rebuild |
| Site configuration or branding | Applies when settings refresh; no rebuild or restart |
| A file in the mounted site-assets directory | Replace the file in the deployment overlay; no rebuild |
| `AGENT_WEB_INTERNAL_URL` or `AGENT_CONTROL_PLANE_INTERNAL_URL` | `make up`; the console reads them at runtime |
| A build-time `NEXT_PUBLIC_*` value | `make build s=frontend`; it is compiled into the browser bundle |
| Backend or frontend source | `make build`, or `make build s=<service>` |

The console reads its name and branding from the backend's `/site-config` at
runtime, so no build argument brands it. A gateway with no `SITE_BRANDING`
document gets the neutral console.

## Configuration

`.env` holds the database connection and the container settings. Every other
setting lives in the database, and you edit it in **Admin → Settings**. See
[Settings stored in the database](configuration.md#settings-stored-in-the-database).

### Upgrading a deployment that kept its settings in `.env`

You don't have to change anything before the upgrade. At its first start the
new backend copies into the database every setting that has a value in its
environment (from `.env`, an overlay's `deploy/*.env` and the Compose
passthroughs) and logs
`Imported N setting(s) from the environment into the database`. It copies the
existing `JWT_SECRET_KEY` and `API_KEY_SECRET` too, so sessions and API keys
keep working, and a database that has accounts never shows the setup page.

From then on the database value wins. Editing the line in `.env` changes
nothing, and Admin marks the setting **Environment ignored**. Delete the lines
when convenient, but keep a copy of `.env` until a rollback is no longer
possible: an earlier release reads its settings only from the environment.

The log warns about the values it doesn't copy:

- A value that conflicts with a stored setting, such as `TRUST_X_REAL_IP=1`
  while the stored `TRUST_PROXY_HEADERS` is off. The stored value wins. Check
  proxy trust after an upgrade: Compose passes `TRUST_PROXY_HEADERS` with a
  default of `0`, so a database that stored that `0` ignores a `1` in `.env`.
  See [Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md).
- `ERASURE_FENCE_SECRET`, once the erasure fence uses `API_KEY_SECRET`. Remove
  the variable: while it's set, the backend refuses to start. See
  [Database](database.md#secrets-for-deleting-accounts).

The Compose passthroughs' built-in defaults are imported as well, so a new
deployment starts with the default `FRONTEND_URL`, `CORS_ALLOWED_ORIGINS`,
`SITE_NAME` and mail sender until you change them.

### Application configuration

Models, routing, alert rules, site identity and branding live in the database.
Remove the retired `*_CONFIG_PATH`, `DISTRIBUTION_CONFIG_PATH` and
`DISTRIBUTION_CONFIG_MODE` variables, and the files they name: the backend
ignores them, and warns at startup while one is set. See
[Configuration](configuration.md).

### Local inference servers

The backend container reaches servers on the host at `host.docker.internal`
(mapped with `extra_hosts: host.docker.internal:host-gateway`). Write that
address in the model's route, because the gateway never rewrites provider URLs:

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

A backend running directly on the host uses `localhost` instead. See
[Adding a New Local Model](add-local-model.md).

## Health checks

Anyone may call `/health` and `/health/ready`, and gets the status code and
`{"status": ...}`. With an administrator's credential (a console token or
`ADMIN_TOKEN`) you also see the reason, the process's `instance`, the route
count and each store's state:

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

| Endpoint | Answers 503 when |
|---|---|
| `/health` | Every configured store is down, or the configured database was unreachable at startup (`database_unavailable_at_startup`). One store down gives `"status": "degraded"` with 200, so the container `HEALTHCHECK` does not kill a backend that still serves |
| `/health/ready` | Any configured store is down, the process is draining, or Kubernetes proxy discovery has no fresh proxy set. Use it for readiness |
| `/health/deep` | Every configured store is down. It also reports each endpoint's health |

With `DB_ENABLED=false`, `database_configured` is `false` and the status is
`healthy`.

### Marking monitor traffic

Send `X-Probe: synthetic` on a monitor's inference requests to keep them out of
`api_logs`, the dashboards and RouteWise's learning. A marked request also
records no routing observation, and gets an `X-Provider` response header naming
the backend that answered.

The gateway honours the marker only from an authenticated API key with the
internal or admin role. It ignores it from a free or pro key, an agent grant,
or an anonymous caller on a gateway with `USER_AUTH_ENABLED=0`.

The marker never affects billing, and it doesn't protect a monitor from the
auth-failure blocklist (see
[below](#a-monitor-or-service-account-is-suddenly-getting-429s)). To log marked
requests anyway, turn on the `log_synthetic_probes` runtime setting.

## Alerting

The backend sends alerts to one Slack or WeCom (企业微信) group webhook. To set
it up, open the **Alerts** section of **Admin → Settings → Alerts**, choose a
**Notification channel** and enter its webhook URL. Saved URLs are write-only.
Choose **None** to turn notifications off.

| Setting | Value |
|---|---|
| `ALERTS_ENABLED` | Turns the in-process engine on; applies after a backend restart |
| `SLACK_ALERTS_WEBHOOK_URL` | Dedicated Slack webhook; falls back to `SLACK_WEBHOOK_URL` when empty |
| `SLACK_WEBHOOK_URL` | Slack fallback; also enables the failed-request detector |
| `WECOM_ALERTS_WEBHOOK_URL` | WeCom group webhook; also enables the failed-request detector |

Slack and WeCom are mutually exclusive. Webhook changes apply after a backend
restart, or within about ten seconds once an operator activates the
`alerts.runtime` live group; see
[Settings that apply without a restart](configuration.md#settings-that-apply-without-a-restart).

**Send test notification** sends a marked test without saving anything. A URL
typed into the test field must be the platform's official HTTPS endpoint
(`hooks.slack.com`, `hooks.slack-gov.com` or
`qyapi.weixin.qq.com/cgi-bin/webhook/send`), so an admin session can't make the
server call an arbitrary address. A saved HTTPS URL may point elsewhere, such as
a Slack-compatible Mattermost.

Rules and thresholds live in the `ALERT_RULES` document, under **Advanced** in
**Admin → Settings → Alerts**. Leave it empty for the built-in thresholds;
changes need a restart. Two auth rules have deliberate defaults:

- `rules.auth_failure_spike` is off, because bad keys are background noise;
- `rules.auth_ip_blocked` is on, because the source the blocklist refuses is
  sometimes the deployment's own monitor.

### What an auth alert tells you

An auth-failure card names:

- the sources, and how many distinct addresses;
- the key prefixes presented, and why each failed;
- the paths hit.

The recovery card summarizes the whole incident.

**Known Accounts** names accounts whose issued keys were refused, with
`credential_state` (`revoked`, `expired`, `user_suspended`). That's usually a
stale monitor or CI credential. The lookup is skipped under load or with
`AUTH_FAILURE_IDENTIFY_CALLER=false`, so a card without a named account doesn't
prove the traffic is external.

**Arrived Via Peers** appears when the addresses came from forwarding headers,
and names the sockets they arrived on. Counts marked `(capped)` are lower
bounds.

### Silencing alerts from the dashboard

**Admin → Settings → Alerts** has two controls for quieting alerts. Neither
changes `ALERT_RULES`.

- **Alert Notifications** snoozes every alert except the two
  administrator-activity types below, for up to 24 hours (the admin API accepts
  up to seven days).
- **Alert Types** mutes one type, such as `auth_ip_blocked`, for an hour, a
  day, a week or until unmuted. The two administrator-activity types below take
  a mute of at most a day, which the signed-in administrator confirms.

Mutes are stored in the database and reach every process within seconds. An
incident that opens while muted or snoozed closes without a recovery message;
one posted before still gets its recovery.

### Administrator activity

Every hour the backend checks what administrators did since its last report
and sends up to two cards. Each is an alert type you can mute on its own.

**Administrator access from a new address** (`admin_new_address`) reports that:

- an administrator signed in, or failed to sign in, from an address the account
  hadn't used in the previous 30 days;
- an administrator's session acted from such an address, in Admin or on its own
  account;
- the admin token acted from an address it hadn't acted from before.

A session acting from an address the account hasn't signed in from is marked as
such, because a stolen session cookie looks like that.

**Dangerous administrator actions** (`admin_dangerous_action`) reports these
actions, and refused attempts at them:

- Accounts and keys: deleting an account; removing an account's authenticator
  or mobile number, or disconnecting its single sign-on identity; creating a
  service account or rotating its API key; revealing an API key.
- Data: exporting request logs or reading a batch's prompts; downloading or
  restoring a configuration backup.
- Providers and models: adding, removing or changing provider keys and
  definitions; creating or removing a model; adding a route or pointing one at
  a new target.
- Operations: muting or snoozing alerts; purging sign-in records; lifting an
  auth-failure block; restarting the backend.
- Roles: giving an account the admin or internal role; taking the admin role
  away or suspending an administrator; reactivating, resuming or approving an
  account that has the admin or internal role; `ADMIN_EMAILS` making an account
  an administrator (listed under that name, with no address).
- Experiments: starting an experiment or widening what one runs; turning
  experiments on or raising their limits.
- Settings: changing a setting that decides where alerts go, who may sign in or
  sign up, or which client addresses the backend believes, or any secret
  setting.
- An administrator's own sign-in: setting up or removing an authenticator,
  making new recovery codes, connecting a single sign-on identity, changing its
  sign-in email, or adding or removing a mobile number.

Administrators are the accounts with the admin role. An internal account can't
open Admin, so it isn't watched. An address is an IPv4 address or an IPv6 /64.
Each card lists up to 20 findings (who, what, from which address and when) and
counts the rest.

Each finding is reported once. When a card is delivered, the backend writes an
`admin_activity.alerted` row to the audit log saying how far it covered, and
the next check starts there, whichever replica runs it. Findings that weren't
delivered wait for a later card:

- A card the channel refused goes out with the next check's findings.
- A muted type is held the same way: its findings go out with the first check
  after the mute ends. A mute of either type lasts at most 24 hours and needs
  the signed-in administrator's confirmation, which `ADMIN_TOKEN` can't give.
- Snoozing all alerts doesn't hold these cards.

However long a card waits, nothing is skipped. A check lists the findings of
the last seven days, and its card's first line counts the administrators'
actions before that (and, for new addresses, their sign-ins; for dangerous
actions, the times `ADMIN_EMAILS` made an account an administrator). The first
check covers the hour before it and records an `admin_activity.started` row.

The check reads nothing while no notification channel is set. It needs the
backend to know client addresses (see
[Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md)): a sign-in
or action whose address wasn't recorded is never new.

In `ALERT_RULES`, `admin_activity.enabled: false` turns the check off, and
`admin_activity.lookback_days` (30 by default, 1 to 365) sets how long an
address stays known. Both apply after a restart:

```json
{"admin_activity": {"enabled": true, "lookback_days": 30}}
```

### Daily alert report

Three kinds of alert name something you can look at when you get to it, mostly
on a provider's side or a caller's. Instead of paging them one by one, the
backend counts them in one **Daily alert report** card (`daily_alert_report`):

- **Concurrency**: a provider circuit that opened because the upstream refused
  the gateway for too many concurrent requests (`concurrency_limit_exceeded`,
  "Too many concurrent requests").
- **Credential**: an upstream that rejected the gateway's credential
  (`upstream_auth`), a provider circuit that opened because the key was invalid,
  expired or revoked or the account ran out of balance ("Insufficient balance",
  "Please recharge", `insufficient_quota`), and key-pool exhaustion bursts
  (`key_pool_exhaustion_burst`), whether the keys are muted or a route has no
  key left.
- **Client error**: a burst of client errors relayed from upstreams
  (`client_error_burst`). They bypass the breaker and are mostly a caller
  sending malformed requests, so the day's summary is enough.

Every other circuit trip, and every other alert type, pages as before. An
incident whose firings were all held closes without a recovery message; one
that was paged first still gets its recovery.

Once a day, at 13:23 UTC by default, one replica reads alert history for the
time since the last report and sends the card, even on a quiet day. The card
lists:

- each held alert with its incidents, how many firings were held, and when it
  was first and last seen;
- every other alert type with its incidents, how many firings were paged or not
  delivered, and how many a mute, a snooze or a policy held back.

A delivered report writes a `daily_alert_report.sent` row to the audit log, and
the next report starts there. A report the channel refused is covered by the
next one, for up to seven days. Mute `daily_alert_report` to stop the card;
held alerts are still recorded in alert history.

The report reads [alert history](alert-history.md), so nothing is held while
history is off (`ALERT_HISTORY_ENABLED=false`) or the report is: those alerts
then page as before.

In `ALERT_RULES`:

- `daily_report.enabled: false` turns the report off;
- `daily_report.hour_utc` (0 to 23) moves it;
- `daily_report.report_only` lists the categories held for it. An empty list
  pages everything again and keeps the report.

All three apply after a restart:

```json
{"daily_report": {"enabled": true, "hour_utc": 13, "report_only": ["client_error", "concurrency", "credential"]}}
```

## The first admin account

A new deployment creates its first administrator on the console's setup page.
Until then the backend refuses every sign-up, by email or phone. To create it:

1. Read the setup code from the backend's log. It is stored in the database,
   stays the same across restarts until setup is complete, and is logged at
   every start whatever `LOG_LEVEL` is:

   ```bash
   docker logs hybridinference-backend 2>&1 | grep 'setup code'
   ```

2. Open the console; while setup is pending every page sends you to `/setup`.
3. Enter the code and choose a username and password. This administrator has
   no email address and signs in with the username. It can add one later in
   **Account Settings → Email Address** once mail delivery works.

Anyone who can read the backend log or the database can create this account, so
keep both private. Wrong codes are limited to ten per client address in 15
minutes; the right code is never refused. Once an administrator exists, you can
close signup with the `signup_enabled` runtime setting.

**Choose a username that's hard to guess.** `admin` is the first name anyone
tries, and sign-in counts attempts before it checks the password:

| Limit | Default | Setting |
|---|---|---|
| Per username from one address | 5 in 15 minutes | `LOGIN_RATE_LIMIT_PER_15MIN` |
| Per username from all addresses | 50 in 15 minutes | `LOGIN_ACCOUNT_RATE_LIMIT_PER_15MIN` |
| Per address | 20 in an hour | `LOGIN_RATE_LIMIT_PER_HOUR_PER_IP` |

A browser that has signed in to the account before holds a device cookie
(`<REFRESH_TOKEN_COOKIE_NAME>_device`, without a `__Host-` or `__Secure-`
prefix the name may have, valid 180 days). It gets five attempts of its own per
15 minutes, so other people's guesses don't lock it out. Changing
`JWT_SECRET_KEY` invalidates device cookies.

Other browsers share the limits with their address. Behind the bundled console
every browser has the same address unless the gateway trusts your edge's header
(see [Behind the console](trusted-proxies-and-client-ips.md#behind-the-console)).

The recovery tools below need no sign-in. `ADMIN_TOKEN`, when set, also still
reaches the admin API.

### Creating an administrator without the browser

`ops/admin/create_admin.py` creates an account with `role='admin'`,
`status='active'` and `email_verified=TRUE`, or promotes the existing account
with that address. Run it from the repository root, in the project environment
(`source .venv/bin/activate` after `make setup-dev`), once the migrations have
run:

```bash
python ops/admin/create_admin.py --email you@example.com
```

It reads the `DB_*` settings from `.env` and prompts for the password when you
omit `--password`. Any account created this way also completes first-run setup.

To promote an existing account, the script shows the account and asks you to
type its address (`--yes` skips the question). A promoted account keeps the
password its owner chose, so the script refuses an account whose address was
never verified, or that isn't active, such as one waiting for approval. Pass
`--promote-unverified` only for an account you know is yours.

### Resetting a forgotten password

The setup administrator has no email, so reset its password where the backend
runs:

```bash
docker exec -it hybridinference-backend python -m serving.auth.reset_password <username>
```

The command reads only the `DB_*` settings, asks for the new password twice (or
prints a strong one with `--generate`), and signs the account out everywhere.
It also accepts an email address.

From a source checkout, run
`uv run python -m serving.auth.reset_password <username>` at the repository
root. It works on a database whose migrations aren't applied yet; name the
account by email there.

### Undoing a setting that breaks sign-in

If a setting stops sign-in, you can't fix it in `.env` or from the console.
Reset it from the command line:

```bash
docker exec -it hybridinference-backend python -m serving.config.manage reset JWT_ALGORITHM
```

`list`, `get KEY`, `set KEY VALUE` and `reset KEY` validate like Admin and never
print secrets. Pass a secret with `set KEY --value-file -` on standard input, so
that it stays out of the process list and shell history; see
[Without the console](configuration.md#without-the-console).
The backend picks the change up within about ten seconds, or after a restart for
a setting marked **Restart required**.

### Promoting accounts with `ADMIN_EMAILS`

`ADMIN_EMAILS` (under **Security** in **Admin → Settings → Sign-in & security**)
makes the account with a listed address an administrator. You don't need it for
the first administrator. It promotes an account:

- when the account signs in, at its next token refresh, and when the gateway
  restarts;
- only while the account still has the default `free` role and its address is
  verified.

Each promotion is one write that gives the role and checks the account again as
it does. So a role given in **Admin → Users**, an address changed or an
authenticator removed after the gateway read the account leaves the account as
it is.

Every account it makes an administrator gets an `admin_emails.promote` row in
the audit log, written by the system, with the account as its target. Its
details hold the address and what raised it: `sign_in`, `token` (a refresh or
an account switch) or `startup`. The
[administrator-activity check](#administrator-activity) reports it as a
dangerous action. Permanently deleting the account keeps the row, with what
raised it and without the address.

#### Taking the role away

While its address is listed, an account above `free` can't be lowered to
`free`, because `ADMIN_EMAILS` would make it an administrator once it
qualifies, with a verified address and, where `ADMIN_TWO_FACTOR_REQUIRED` asks
for one, an authenticator. The gateway refuses the change with a 409 that says
so before it checks any confirmation, so even where **Admin → Users** asks for
your password first, no password or code is spent.

- To take the admin role away for good, remove the address from `ADMIN_EMAILS`
  first, then change the role once the setting has applied, within about ten
  seconds.
- To contain a compromised administrator at once, suspend the account, which
  revokes its sessions and API keys. Send the suspension on its own: a request
  that also lowers the role to `free` is refused whole and suspends nothing.

Any role other than `free` stays as you give it.

#### Verified addresses

An address is verified once its owner opens a verification link mailed to it
and presses **Verify this address** on the page it opens, or confirms it in
**Account Settings → Email Address**. The address of an account that single
sign-on or `ops/admin/create_admin.py` created is verified too.

Opening the link verifies nothing, so a mail scanner that opens it proves
nothing. The mail says that someone signed up with the address and tells a
reader who didn't to ignore it.

Sign-up never marks an address verified. With
`signup_require_email_verification` off, an account signs in without proving
its address, and its **Account Settings** page offers to mail it the link.

The console's page describes a link with `POST /auth/verify-email/preview`,
which changes nothing, and verifies it with `POST /auth/verify-email`.
`GET /auth/verify-email` still verifies a sign-up link, for clients that call
it.

Email verification is on by default and needs working mail. Set either:

- `SMTP_HOST`, `SMTP_USER` and `SMTP_PASSWORD` with `EMAIL_PROVIDER=smtp`; or
- `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_EMAIL_API_TOKEN` with `cloudflare`.

There is no default mail service; see
[Email and SMS delivery providers](configuration.md#email-and-sms-delivery-providers).
`ADMIN_EMAILS` is also the default recipient list for signup approval mail;
`SIGNUP_NOTIFY_EMAILS` overrides it.

#### Giving a new administrator an account

Public sign-up refuses a listed address, whether or not verification is on, and
answers as it answers an address another account holds. Otherwise whoever
signed up would choose the password, and the owner, by verifying the address,
would make that account an administrator. Give a new administrator an account
another way:

- create it on the host with `ops/admin/create_admin.py`;
- let its owner sign up and verify the address, then list the address;
- give an existing account the role in **Admin → Users**.

With `ADMIN_TWO_FACTOR_REQUIRED` on, a listed account is made an administrator
only once it has an authenticator, just as **Admin → Users** gives the role
only then. Until it has one, it signs in with its own role, and its
**Account Settings** page shows a **Two-Factor Authentication** section saying
that administrator access is off until it has an authenticator. Once its owner
adds one there, the account's next sign-in or token refresh makes it an
administrator.

Anyone with the account's password can add theirs first, so ask the owner to
add one before you list the address. Send them to
`/dashboard/settings#two-factor` on the console, which opens that section for
any account.

#### Adding an address to an existing account

**Account Settings → Email Address** (`POST /auth/email/bind`) mails the new
address a link. Opening the link adds nothing: the page it opens names the
account that asked, and only that account, signed in, adds the address
(`POST /auth/email/bind/confirm`). So a mail scanner that opens the link, or
the address's owner following a link that someone else's account asked for,
adds nothing to that account.

An account can't add a listed address to itself there unless it already has the
`admin` role, because whoever asks chose the account's password. The request is
refused like an address another account holds, and so is its confirmation if
the address was listed in the meantime. To make an existing account an
administrator, give it the role in **Admin → Users**.

Before you list an address that already belongs to an account, check in
**Admin → Users** whose account it is: the role goes to whichever account holds
the address. List it only once that account has verified the address and you
know the account is its owner's. The account is made an administrator as soon
as its address is verified, whoever asked for the link.

**Account Settings → Email Address** limits how much mail it sends:

- one inbox gets at most three links an hour, however its address is spelled
  (with a `+tag`, or with dots at Gmail);
- one account can ask for at most five an hour;
- each client address shares ten an hour with the password-reset and
  verification mail.

Any signed-in account can use up an inbox's three for an hour, and so keep its
owner from adding the address for that hour. A request counts before the
address is looked up, so a refusal doesn't reveal whether the address is
taken. A request for an address no other account holds mails the owner a link;
one for an address another account holds, or a listed one, mails nothing, and
the owner isn't told.

#### Addresses that earlier releases marked verified

Earlier releases marked an address verified at sign-up whenever verification
was off, and **Admin → Users** shows such an address as verified although
nobody proved it. If your deployment signed accounts up that way, have the
account prove its address before you list it:

```sql
UPDATE users SET email_verified = FALSE WHERE id = '<the account id>';
```

Its owner then verifies the address with the link its **Account Settings** page
sends.

Turning `signup_require_email_verification` on stops every account whose
address is unverified, including those that signed up while it was off, until
its owner follows such a link. Turn it on only with working mail.

### Requiring two-factor authentication of administrators

Any account can add an authenticator app (any TOTP app) in
**Settings → Two-Factor Authentication**. From then on it confirms lasting
changes, such as raising a role, minting a key for another account or exporting
secrets, with a six-digit code. It gets ten recovery codes, shown once.

`ADMIN_TWO_FACTOR_REQUIRED=true` in `.env` makes an authenticator a condition of
administrator access. It's read from the environment only, so an administrator
session can't switch it off. With it on:

- a console session reaches the Admin API and pgAdmin only after giving a
  code, and again when it appears in a different kind of client;
- an administrator without an authenticator has no administrator access until
  they add one, and only an account with one is given the `admin` role in
  **Admin → Users** or through `ADMIN_EMAILS` (`ops/admin/create_admin.py`,
  which runs on the host, does not ask), or is approved, reactivated or resumed
  while it has it;
- `ADMIN_TOKEN` is read-only, so move automation that writes with it first.

Enroll the administrators before you turn it on: until an account has an
authenticator, anyone with its password can add theirs. **Admin → Users** shows
whether an account has one and removes a lost one.
`TWO_FACTOR_STEP_UP_MINUTES` (default 10) is how long a code keeps confirming
changes.

```{warning}
An administrator who loses both the device and the recovery codes cannot reach
the Admin API. Another administrator removes the authenticator in
**Admin → Users** (`POST /admin/users/{user_id}/two-factor/reset`). If there is
no other administrator, delete it in the database and add a new one with the
account's password:

    DELETE FROM user_two_factor WHERE user_id = '<the account id>';
```

## Database

PostgreSQL runs in the `postgres` service with its data in the volume
`hybridinference_postgres_data`. The schema, backups, pgAdmin and what the
database holds are in [Database](database.md).

### Applying schema migrations

Run the migrations with the image you're about to start, while the old one
still serves, and start the new one only when they succeed:

| Deployment | The step |
|---|---|
| The bundled Compose stack | `make migrate`; `make up` and `make build` run it for you |
| Pinned images (`make deploy`) | `make deploy` runs it before switching over; `make rollback` never runs an older image's migrations |
| A systemd unit (`deploy/systemd/`) | `.venv/bin/python -m migrations upgrade` in the unit's working directory, with its environment, before `systemctl restart` |

If you write your own deploy script, follow these rules:

- Migrate with the same image, by digest, that you start. Images with versioned
  migrations carry the label `org.hybridinference.schema.migrations=alembic`.
- Once the database's compatibility floor is set (`python -m migrations status`
  prints it), don't start a backend image without that label, not even to roll
  back: such an image ignores the floor and creates its own tables.
  `make rollback` and the restore of a failed `make deploy` refuse it.
- Use a one-off container with `--no-deps`, and check yourself that the
  database is up; otherwise Compose may recreate the database first. If the
  backend service pins an `ipv4_address`, give the migrations their own service
  (same image and `DB_*` settings, the database's network only, a profile so
  `up` never starts it), or Docker refuses with `Address already in use`.
- If the script arrives on stdin (`ssh host bash -s`), run the one-off with
  `</dev/null`; `compose run` reads stdin even with `-T` and swallows the rest
  of the script.
- Don't run migrations on every start (a `service_completed_successfully`
  dependency, an init container): every restart would wait on table locks.
- If the step fails, stop. Exit status 75 means a lock was not available in
  time; run it again later.

The backend refuses to start on an unmigrated database, so a missed step shows
up as a failed start. Have the step working before the first image with the
label arrives.

## Troubleshooting

### A service will not start

Start with the logs and the service status:

```bash
make logs s=backend
make ps
```

| Message | Fix |
|---|---|
| `required variable DB_NAME is missing a value: DB_NAME must be set in .env file` | Compose stopped before starting anything. Set `DB_NAME`, `DB_USER` and `DB_PASSWORD` in `.env` |
| Port already in use | Override `BACKEND_PORT`, `FRONTEND_PORT` or `DB_PORT` in `.env` |
| Database connection failed | Check the `postgres` health in `make ps` |
| `The database records no schema version` or `The database is at revision …, behind this code's …` | Run `make migrate` (or [your deployment's step](#applying-schema-migrations)), then start the backend |
| `Configuration load failed after 3 attempts`, then `Authentication configuration incomplete` | The backend could not read its settings from the database. Fix the connection; do not add secrets to `.env` |
| The console shows a configuration error with a retry button | The console could not get a valid `/site-config` from the backend within three seconds. Check the frontend logs and the backend, then retry |

### The backend's memory after large requests

At startup the backend fixes glibc's mmap threshold at 128 KiB, glibc's own
starting value, and logs `Allocator: glibc mmap threshold fixed at 128 KiB`.
Without this, the threshold rises with every large request body or reply the
backend frees, and the process keeps a burst's memory long after the burst
ends. `serving/servers/allocator.py` has the details.

Your own `MALLOC_MMAP_THRESHOLD_`, or `glibc.malloc.mmap_threshold` in
`GLIBC_TUNABLES`, takes precedence. With any other C library the backend
changes nothing.

### A monitor or service account is suddenly getting 429s

`Too many authentication failures from this IP. Temporarily blocked.` comes
from the gateway's own abuse defense. A source with
`AUTH_FAILURE_BLOCK_THRESHOLD` failed authentications within
`AUTH_FAILURE_BLOCK_WINDOW_SEC` (200 in a day by default) is refused for
`AUTH_FAILURE_BLOCK_DURATION_SEC` (a day). A wrong `ADMIN_TOKEN`,
`GATEWAY_GRANT_DISPATCH_TOKEN` or `OPENINFRA_INGEST_TOKEN` counts as a failed
authentication too.

It usually hits a caller you own whose key was rotated or revoked. The block is
checked before the key, so fixing the credential doesn't lift it, and the 429
hides whether the original 401 or 403 is fixed.

To find the caller, turn on the `log_rejected_requests` runtime setting.
Refusals then appear in **Recent Requests** as `ip_blocked` rows naming the
account behind the key, with its state (`revoked`, `expired`,
`user_suspended`). A row without a user is unresolved, not proof of a stranger.

Fix the credential, then clear the block:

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

`cleared: false` means nothing was blocked. A blocked source can't use the
admin token either, so send these requests from another address.

To exempt a source, list it in `AUTH_FAILURE_BLOCK_EXEMPT_IPS`
(comma-separated addresses or CIDRs) in
**Admin → Settings → Sign-in & security**. Its failures no longer count, and a
block it already has stops applying.

The blocklist lives in each process's memory: a restart clears it, and with
several workers each keeps its own.

### Changing a shared token

`ADMIN_TOKEN`, `GATEWAY_GRANT_DISPATCH_TOKEN` and `OPENINFRA_INGEST_TOKEN` are
each one value that all of its callers present: your scripts and monitors, the
cloud agent's control plane and the OpenInfra reporters. Once the gateway has a
new value, a caller still presenting the old one fails every time it calls, and
the failures count against its address. At `AUTH_FAILURE_BLOCK_THRESHOLD`
failures the address is blocked, together with every API key used from it.

To change a token without getting its callers blocked:

1. Add the callers' addresses to `AUTH_FAILURE_BLOCK_EXEMPT_IPS`, keeping the
   entries already there.
2. Set the new value on the gateway and on every caller.
3. Once every caller succeeds again, remove the addresses you added.

A caller whose address the gateway can't resolve counts instead toward one
brief block that every unresolved caller of a process shares (200 failures in a
minute by default), and no entry can exempt it. To exempt such a caller, first
have the gateway resolve its address; see
[Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md).

`OPENINFRA_HISTORY_PASSWORD`, the password for a fine OpenInfra history, is
shared the same way with the readers you gave it to, and a wrong one counts the
same way. The page drops a password the gateway refuses and asks for the new
one, so each browser tab still holding the old password fails once, and that
failure counts against its address. Give your readers the new password when you
set it.

Each token must be at least 32 printable characters without spaces, such as
the output of `openssl rand -hex 32`. A shorter one stored in the database
doesn't apply, and a shorter one from the environment stops the gateway from
starting. The history password may be any length: it's there to keep the
costly reads to people you told, not to protect data.

### Resetting the stack

`make down && make up` keeps the data. To start with an empty database, remove
the volume by name. `docker compose down -v` doesn't remove it, because it's
declared `external: true`, so `make up` would come back on the same data:

```bash
make down
docker volume rm hybridinference_postgres_data
make up   # docker-volumes recreates it empty; Postgres re-initialises
```

The backend then starts as a new deployment: new secrets unless `.env` supplies
them, the settings `.env` still holds imported, and a new setup code.

```{warning}
`docker volume rm` is irreversible and takes every account, API key, request
log and stored setting with it. Take a `pg_dump` first if any of it matters.
```

pgAdmin's volume is separate; see [Resetting pgAdmin](database.md#resetting-pgadmin).
