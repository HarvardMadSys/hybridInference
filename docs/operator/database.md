# Database

The gateway keeps request logs, accounts, API keys, its settings and every
runtime admin change in PostgreSQL (asyncpg). Read this page when you set up or
look after a gateway's database: it covers the connection, the schema and its
migrations, what is stored, backups and pgAdmin.

You can run a gateway without a database, with `DB_ENABLED=false`. It still
routes requests, but it has no request history, accounts, API keys or stored
settings, and it reads every setting from the environment. [Health
checks](deployment.md#health-checks) explains how `/health` tells that apart
from a database outage.

## Connection settings

The backend reads these from `.env` or the process environment, because it needs
them before it can read anything from the database:

| Variable | Default | Notes |
|---|---|---|
| `DB_ENABLED` | `true` | `false`, `0` or `no` disables the database entirely |
| `DB_HOST` | `localhost` | Compose sets `postgres` inside the backend container |
| `DB_PORT` | `5432` | Under Compose, the host side of the port mapping; the container always uses 5432 |
| `DB_NAME` | `hybridinference` | Required by Compose (`DB_NAME must be set in .env file`) |
| `DB_USER` | `postgres` | Required by Compose |
| `DB_PASSWORD` | *(empty)* | Required by Compose |

Three settings that govern what is kept live in the database instead. You'll
find them under **Privacy** in **Admin → Settings → Logging & privacy** (the two
`ERASURE_FENCE_*` settings under **Advanced**):

| Setting | Default | Notes |
|---|---|---|
| `DB_STORE_FULL_CONTENT` | `false` | Whether prompts and responses are stored; applies after a backend restart. See [Request logging and privacy](#request-logging-and-privacy) |
| `ERASURE_FENCE_SECRET` | *(empty)* | Key for the records that keep deleted accounts deleted; can never change once set. See [Secrets for deleting accounts](#secrets-for-deleting-accounts) |
| `ERASURE_FENCE_PROTOCOL_READY` | `false` | Turns on permanent account deletion |

Size PostgreSQL's `max_connections` for 18 per gateway process, plus your other
tools. Each process holds at most 18 connections:

- a general pool of 10;
- a pool of 4 reserved for the lookups a request makes before it is served (key
  checks, sessions, quotas);
- 4 for alert history.

A request that can't get a request-pool connection within 3 seconds gets a 503
with `Retry-After`. The pool sizes and timeouts are in
`apps/backend/serving/storage/pools.py`.

The bundled stack runs `postgres:16.16` (`-E UTF8 --locale=C.UTF-8`) and
publishes it on `127.0.0.1:${DB_PORT:-5432}` only. To reach it from another
machine, use an SSH tunnel rather than widening the binding.

PostgreSQL can't store two kinds of character, so the gateway refuses requests
that carry them instead of failing with a 500.

The first is the NUL character (U+0000). PostgreSQL can't store it in text, nor
the `\u0000` escape it becomes in `jsonb`. On any route, a request whose text
brings one to the database gets a 400 saying that the text holds a character
that can't be stored. The log names the database error, never the text.

The second is a lone surrogate (U+D800 to U+DFFF without the other half of its
pair): UTF-8 can't encode one, and `jsonb` refuses its escape. A request body
that holds one, as a `\ud800` escape or as raw bytes, gets a 400 before its
route has all of it, unless the route checks its body itself, as the batch
routes and the alert-history ingest do; see [the middleware
list](../developer/architecture.md#1-middleware). An escaped pair, the way JSON
writes an emoji, is one character and is stored as usual.

## How the schema is created

The migrations in `apps/backend/migrations/` create and change every table. A
deploy runs them with the image it's about to start, before it restarts the
gateway. [Applying schema migrations](deployment.md#applying-schema-migrations)
lists the step for each deployment method. To run them yourself:

```bash
make migrate                    # the bundled Compose stack

# The same by hand, from the repository root:
docker compose -f deploy/docker/docker-compose.yml --env-file .env up -d --no-recreate --wait postgres
docker compose -f deploy/docker/docker-compose.yml --env-file .env run --rm --no-deps backend python -m migrations upgrade

uv run python -m migrations upgrade   # a source checkout, from the repository root
```

The command uses the gateway's `DB_*` settings and does nothing when
`DB_ENABLED` is off. To see where you stand, `python -m migrations status` shows
the database's revision next to the code's.

The gateway itself issues no DDL. At startup it compares the database's revision
with its own:

- With no revision or an older one, it refuses to start and names the command
  above.
- With a newer one (after a deploy restored the previous image), it starts with
  a warning, as long as that schema still supports its code.

A database that predates versioning needs no preparation: `0001_baseline` brings
it up to the current baseline.

Each statement waits at most 3 seconds for a table lock. If a long reader such
as a nightly `pg_dump` holds one, the migration rolls back and exits with status
75, listing the sessions holding locks. The running gateway keeps serving, and
you can run the command again later. So avoid the backup window for a release
that changes the schema. Only one migration runs at a time: a second run waits
up to 60 seconds for the first, then fails.

If you change the schema, add a revision in `apps/backend/migrations/versions/`.
A revision must leave the previous release working, because that release keeps
serving while it runs and is what a failed deploy restores. Each revision
declares `compatibility = "expand"` (earlier code still works) or `"contract"`
(it doesn't, and it must raise the floor with `raise_compat_floor`). Never edit
or revert a revision that has run on a shared database; add a new one.

Large indexes on `api_logs` are the exception: they're built in the background
(`apps/backend/serving/storage/perf_metrics_index.py`), because building them in
a migration would block request logging. The design record is
`docs/agents/specs/2026-11-02-versioned-schema-migrations-design.zh.md`.

## What the tables hold

`\dt` in psql lists every table. Here they are by group:

| Group | Tables | Holds |
|---|---|---|
| Request history | `api_logs`, `api_log_content`, `api_log_messages`, `api_log_tool_sets`, `api_stats_hourly`, `provider_hourly_*`, `request_volume_hourly`, `user_usage_daily*`, `daily_activity`, `admin_view_*` | One row per request (model, provider, tokens, latency, TTFT, status, cost), its content (see [Where request content is stored](#where-request-content-is-stored)), the hourly and daily rollups behind the dashboards, and cached results of the slowest admin views |
| Public statistics | `public_stats_snapshots`, `api_log_retained_*` | The snapshots behind `GET /public-stats`, and totals kept for requests pruned from `api_logs`, without account ids |
| Settings | `app_config`, `site_settings`, `config_*`, `routing_config_revisions` | Stored settings and documents, secrets included; runtime switches and the setup marker; and the counters that carry changes to every process. See [Settings and first-run setup](#settings-and-first-run-setup) |
| Accounts and sign-in | `users`, `projects`, `api_keys`, `account_quotas`, `auth_sessions`, `browser_session*`, `login_events`, `email_verification_tokens`, `password_reset_tokens`, `identity_auth_codes`, `api_key_authorization_codes`, `application_accounts`, `phone_auth_*`, `user_two_factor`, `two_factor_recovery_codes`, `user_identities`, `sso_*`, `orgs`, `org_sso_connections`, `org_memberships` | Accounts, their projects and API keys with budgets and model allowlists, sessions, sign-in history, email verification and password reset links (each kept as the hash of its token), phone codes, authenticators and recovery codes, single sign-on identities, the [organizations](organizations.md) that own SSO connections with their members, the hashed one-time codes of [API key authorization](api-key-authorization.md), and the accounts applications had made for their users, by the hash of each user's handle |
| User tags | `user_tags`, `user_tag_members` | Named groups of accounts and the limits their members get |
| User portraits | `user_portraits`, `user_portrait_runs`, `user_portrait_summaries` | The model-written portrait of each account whose spend in a day crossed the line, each day's latest sweep, and each account's latest summary of its past month; see [User portraits](user-portraits.md) |
| Admin | `admin_audit_log`, `signup_allowed_domains`, `site_updates`, `email_broadcast*` | Audited admin changes, signup policy, announcements and broadcasts |
| Routing overrides | `provider_definitions`, `provider_api_keys`, `provider_route_*`, `provider_weight_overrides`, `provider_env_key_min_roles`, `disabled_provider*`, `model_visibility_overrides`, `model_concurrency_exemptions` | What Admin changes about providers, routes and models at runtime; see [Runtime configuration from the admin console](configuration.md#runtime-configuration-from-the-admin-console) |
| Cost and quota | `user_daily_cost`, `api_key_daily_cost`, `spend_*`, `accounting_currency_migrations` | Daily spend per user and per key, project budget counters and each organization's monthly counter, the shared spend mode's reservations and settlements, and the currency migration's audit table |
| RouteWise | `routewise_probe_*` | Latency probe samples, and the lease that stops two workers probing at once |
| Responses API | `openai_responses` | Stored `/v1/responses` state when content storage is on, kept 30 days |
| Experiments | `experiment_results` | Each sampled request's two outcomes, the user's and the shadow's, with text only when an experiment asks for it and content storage is on, kept `experiments_retention_days`; see [Experiments](experiments.md#results) |
| Batch inference | `batch_*` | Batches with their requests, attempts, results and files until `BATCH_RETENTION_DAYS` after they finish, plus webhooks, per-model caps and scheduling state; see [Running batch inference](batches.md#running-batch-inference) |
| Geo analytics | `geo_hourly_*` | Hourly request and token counts per country; no addresses |
| GPU fleet metrics | `openinfra_*` | Host, GPU and inference-engine metrics that GPU hosts report for the public `/openinfra` page: live rows, per-second samples, rollups, request events and a record of archived weeks; see [OpenInfra](openinfra.md) |
| Agents | `agent_grants` | Short-lived grants this gateway mints for an external agent control plane |
| Account deletion | `erasure_fence` | Keyed fingerprints of permanently deleted accounts; see [Secrets for deleting accounts](#secrets-for-deleting-accounts) |

### Settings and first-run setup

- `app_config` has one row per stored setting: `key` (the environment-variable
  name), `value` (as that variable would spell it, such as `true` or `a,b,c`),
  `secret`, `source` (`admin`, `setup`, `env_import` or `generated`),
  `updated_at` and `updated_by`. Secrets are stored in plaintext; the admin API
  never returns them. A row wins over the environment even when empty. See
  [Settings stored in the database](configuration.md#settings-stored-in-the-database).
- `site_settings` holds the runtime switches and, once the first administrator
  exists, `setup_completed_at`. While setup is pending, its `setup_code` row
  holds the one-time code, so read access to the database is enough to create
  the first administrator.
- The setup administrator has no `users.email` and signs in with
  `users.login_name` (unique regardless of case). Accounts created by phone
  signup have `users.phone` and no email. Service accounts, which an
  administrator creates for API-key use, have no email and cannot sign in from
  a browser (`users.is_service_account`). Only an administrator can rotate
  their key (Admin → Users, or `POST /admin/service-accounts/{id}/rotate-key`):
  the key keeps its row, limits and history, and the old secret stops working
  at once.
- `users.user_name` is the display name. Sign-up, the profile, first-run setup
  and a new service account refuse a name that holds a control character (a
  tab or a line break among them), a line or paragraph separator, or a
  bidirectional embedding, override or isolate control: in a report or an
  administrator's view, these forge a line or reorder text.
  [Single sign-on](sso.md#what-a-sign-in-does) cleans them out of the
  provider's name instead. Names stored before this rule are kept; this lists
  the accounts that hold one:
  `SELECT id FROM users WHERE user_name ~ '[\x01-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]'`.
- `users.signup_consent` is what an account confirmed when it was created:
  `terms`, `research` (the terms and research consent, asked while
  `signup_research_consent` is on) or `none` (single sign-on, first-run setup,
  service accounts); NULL for an account created before it was recorded.
  `users.research_consent_at` is when the account consented to research use, at
  sign-up or later at sign-in. A research export takes only the requests it sent
  from then on; see
  [Distribution customization](distribution-customization.md#what-you-can-customize).

## Request logging and privacy

By default the gateway never writes the text of a request. With
`DB_STORE_FULL_CONTENT` at its default, `false`, the `prompt`, `response` and
`request_payload` of every request are `NULL`, and `/v1/responses` state isn't
stored. The tool list is kept either way. Token counts, cost, latency, TTFT, the
conversation's shape (`num_turns`, `num_user_turns`, `num_tool_calls`) and a
fingerprint of the newest user message (`last_user_msg_chars`,
`last_user_msg_entropy`, `last_user_msg_hash`) are recorded either way, for the
dashboards.

Turning it on stores full prompts and responses, so weigh that against your
users' expectations. Rows stay bounded:

- A conversation is stored up to 4 Mi characters.
- The rest of the body shares 64 Ki characters (smallest fields first).
- A refused request (a 4xx other than 499) keeps at most 64 Ki characters of
  each part.

On the chat routes, the conversation is the messages and tools, which they read;
a field they don't read, such as `system` or `input`, is part of the rest.
`metadata.payload_truncated` marks a row that was cut.

### Where request content is stored

`api_logs` holds one row of metadata per request. The request's content (the
prompt, the response, the rest of the request body and the tool list) is in the
[content ring](../glossary.md#deployments), three tables beside `api_logs`:

| Table | One row per |
|---|---|
| `api_log_content` | request: the hashes of its messages in order (or its prompt text, when the prompt isn't a list of messages), its response, the rest of its body and the hash of its tool list |
| `api_log_messages` | message an account sent on one UTC day |
| `api_log_tool_sets` | tool list an account sent on one UTC day |

An agent resends its whole conversation with every request, so each message is
stored once a day rather than once per request. Each table is split into 16
slots, one per UTC day number modulo 16, so an old day's content can be removed
in one step.

To read content, query the `api_logs_full` view. It has the columns of
`api_logs`, in the same order, and puts `prompt`, `response`, `request_payload`
and `tools` back together. The prompt comes back byte for byte as
`api_logs.prompt` would have held it. Rows logged before the content ring keep
their content in `api_logs` itself, and the view returns them unchanged:

```sql
SELECT request_id, prompt, response FROM api_logs_full WHERE request_id = '<request id>';
```

Select content only for the rows you need. The view's other columns cost no
more than reading `api_logs`, but each content column costs a lookup per row,
and the prompt one per message.

Permanently deleting an account removes its content and every message and tool
list stored under it. If you roll back to a release from before the content
ring, it keeps working on this schema, but it shows no content for the requests
a newer release logged.

### Keeping a fixed window of request logs

The gateway doesn't delete request logs on its own. To keep a fixed window, run
a daily job that:

1. archives the days it's about to delete, reading `api_logs_full` so the
   archive has their content;
2. deletes those days' rows from `api_logs`;
3. calls `api_log_content_expire` with the first UTC day it keeps:

```sql
SELECT * FROM api_log_content_expire((now() AT TIME ZONE 'UTC')::date - 7);  -- keep 8 days
```

Keep at most 14 days, which leaves room for a missed run. Without the call, no
content ever expires.

The call returns a row for each slot it removed days from, with the action it
took and the number of requests whose content it removed:

- `truncate` empties a slot that held only days you're removing. It writes
  almost no WAL, leaves nothing to vacuum and returns the space at once.
- `delete` removes those days' rows one by one. It's used when the slot also
  held a day you keep (because missed runs left content there for 16 days or
  more) or a reader was using it, and always for the slots of today and
  tomorrow, which request logging is filling.

### Which session a request belongs to

`api_logs.session_id` groups one conversation's requests, so you can follow a
session in the logs. The gateway reads the first session id the request carries,
in this order:

| Read from | Sent by |
|---|---|
| `X-Session-ID` header | Anything using the gateway's own contract; always wins |
| `session-id` / `thread-id` headers (also spelled `session_id` / `conversation_id`) | Codex CLI |
| `x-session-affinity` / `x-opencode-session` headers | OpenCode and its Kilo Code fork |
| `metadata.session_id` or `client_metadata.session_id` in the body | Clients that label the session in the body; Codex uses `client_metadata` |
| `x-claude-code-session-id` header | Claude Code |
| `metadata.user_id` in the body | Claude Code, as a JSON object with a `session_id` (version 2.1.78 and later) or a `user_<hash>_account_<uuid>_session_<uuid>` string (earlier); `parent_session_id` is ignored |

Kilo Code sends no session id on its newer request path until it takes
OpenCode's fix (`sst/opencode#43188`), so those requests have no session.
`metadata.session_id_source` records which source was used. Recent Requests in
the admin console filters by session.

Session ids are client-supplied labels. Nothing is authorized, billed or
rate-limited by them, a value over 128 characters or with control characters is
dropped, and they're recorded whatever `DB_STORE_FULL_CONTENT` says.

## Secrets for deleting accounts

When an admin permanently deletes a user, the gateway writes a keyed fingerprint
of the account to `erasure_fence`. That way a request-log write already in
flight can't bring the user's rows back.

`ERASURE_FENCE_SECRET` is the key, and you get one chance to choose it. At its
first start against a database, the gateway records a fingerprint of the key,
and from then on it refuses to start if the key differs. Left empty, the fence
uses `API_KEY_SECRET`, which the backend generates at that first start unless
the environment supplies one. To give the fence its own key, set
`ERASURE_FENCE_SECRET` in `.env` before the first start. Neither secret can
change afterwards, and Admin refuses both.

An `ERASURE_FENCE_SECRET` added to the environment later isn't imported, but
while it's set the backend uses it and refuses to start, so remove it. After a
mismatch (say, a backup restored beside different secrets), restore the original
value. Never delete fence rows to get past it.

Leave `ERASURE_FENCE_PROTOCOL_READY` off until every process that writes
`api_logs` runs a version that checks the fence.

## Backup

```bash
make backup BACKUP=/private/path/gateway.dump
make restore-check BACKUP=/private/path/gateway.dump
```

Without `BACKUP`, the dump goes to `.ops/<distribution>/gateway.dump`, which
neither Git nor a Docker build includes.

`make restore-check` proves the dump restores, without touching the deployment's
database server. It restores the dump into a throwaway PostgreSQL container of
the same image, runs this release's migrations on the copy, and removes it.
While it runs it adds a second server's CPU and I/O load, and it refuses to
start unless the disk where Docker keeps volumes has about twice the database's
size plus 1 GiB free.

By hand, with `pg_dump` in custom format (never add `-t` to `docker exec`: a TTY
corrupts the binary stream):

```bash
docker exec hybridinference-postgres \
  pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc > hybridinference-$(date +%F).dump
```

To restore over a running database, stop the backend first with
`docker stop hybridinference-backend` (`make down` would stop Postgres too):

```bash
docker exec -i hybridinference-postgres \
  pg_restore -U "$DB_USER" -d "$DB_NAME" --clean --if-exists < hybridinference-2026-01-01.dump
```

```{warning}
The database holds every setting in plaintext: provider keys, the SMTP
password, webhook URLs, and the `JWT_SECRET_KEY` and `API_KEY_SECRET` that sign
sessions and protect API keys, as well as user prompts if
`DB_STORE_FULL_CONTENT` was ever on. Anyone with a dump, a backup, or psql or
pgAdmin access can call your providers, decrypt users' stored API keys and sign
administrator tokens. Protect them as you would those credentials.
```

To delete all data and start over, see
[Resetting the stack](deployment.md#resetting-the-stack). The runnable example
(`make demo-reset DISTRIBUTION=example`) uses its own volume and can't delete
`hybridinference_postgres_data`.

## Inspecting the database

```bash
docker exec -it hybridinference-postgres psql -U "$DB_USER" -d "$DB_NAME"
```

`\dt` lists the tables and `\d api_logs` the request log's columns. In
`make ps`, Postgres should show `127.0.0.1:...`; anything else means it listens
beyond this host.

## Optional: pgAdmin

The Compose file includes pgAdmin in the `admin` profile. Name the profile on
every command, including `make down`, or set `COMPOSE_PROFILES=admin` in
`.ops.env`. Otherwise a plain `make up` skips pgAdmin, and a plain `make down`
leaves it running.

```bash
make up   COMPOSE_PROFILES=admin
make down COMPOSE_PROFILES=admin
```

The console serves pgAdmin at `/pgadmin/`. pgAdmin is on its own `pgadmin`
network, shared only with the console and the database, so the backend can't
reach it. The Compose file pins `dpage/pgadmin4:9.19`; a volume that ran
`dpage/pgadmin4:8` is upgraded on first start and can't go back.

### Authentication

Two checks protect pgAdmin, both on by default:

- The console's route handler (`apps/frontend/src/app/pgadmin/[[...path]]/route.ts`)
  admits only an admin session the Admin API would admit, verified by the
  backend, and refuses on any error. With `ADMIN_TWO_FACTOR_REQUIRED` on, that
  session must have given an authenticator code in the same browser. pgAdmin
  publishes no host port, so this is the only way in.
- pgAdmin's own login, `PGADMIN_EMAIL` and `PGADMIN_PASSWORD`, while
  `PGADMIN_CONFIG_SERVER_MODE` is `True` (the default). `False` means no login
  at all. Set the password before pgAdmin first starts: without one it refuses
  to set up its volume (see `docker logs hybridinference-pgadmin`).

pgAdmin keeps the login it first started with and ignores later changes:

- A volume first started without a password signs in as `admin@local.dev` /
  `admin`. Change that password in pgAdmin.
- A volume first started with server mode off has no login, so after turning
  server mode on, reset the volume (below).

You won't see pgAdmin's master password prompt: Compose pins
`PGADMIN_CONFIG_MASTER_PASSWORD_REQUIRED` to `"False"`.

To reach pgAdmin over an SSH tunnel, `PGADMIN_PUBLISH=1` publishes it on the
host's loopback, port `PGADMIN_PORT` (5050 unless set). Pass it on every
command, as with the profile. That port skips the console's check and is open to
every account on the host, so never combine it with server mode off.

```bash
make up COMPOSE_PROFILES=admin PGADMIN_PUBLISH=1
ssh -L 5050:127.0.0.1:5050 <user>@<your-gateway-host>
```

```{note}
pgAdmin and the agent web app (`/agents`) are served on the console's origin, so
a script either app serves runs with the authority of the console session open
in that browser. The proxies keep each app's cookies under its own path and
refuse cookies named like the console's, which stops an app from replacing the
console's session. On every response they relay from an app they send
`X-Content-Type-Options: nosniff`, in place of any value the app sent, so a
file served without a type is not run as a page, and
`X-Frame-Options: SAMEORIGIN` unless the app sent `DENY`, since a browser
ignores any value but those two. A `frame-ancestors` policy to match follows
the app's own Content-Security-Policy, which a browser obeys in place of that
header, so no app can let another site frame its pages. They set
`Service-Worker-Allowed` themselves, which keeps a service worker an app serves
under that app's prefix, away from the console's pages, and relay no header
that acts on the whole origin, such as `Clear-Site-Data` or `NEL`. Only a
separate origin removes the shared authority: serve the agent on its own
hostname and point `AGENT_PUBLIC_URL` at it, with both proxy targets unset, as
[The cloud agent proxy](../developer/public-path-table.md#the-cloud-agent-proxy)
recommends.
```

### Registering the database

1. `Servers` → right-click → `Register` → `Server`.
2. **General**: any name.
3. **Connection**: host `postgres`, port `5432`, maintenance database `DB_NAME`,
   username `DB_USER`, password `DB_PASSWORD` (the values inside the container
   network, not the host port mapping).

### Resetting pgAdmin

pgAdmin's saved connections live in `hybridinference_pgadmin_data`, an ordinary
project volume. To start over:

```bash
make down COMPOSE_PROFILES=admin
docker volume rm hybridinference_pgadmin_data     # destroys saved connections only
make up   COMPOSE_PROFILES=admin
```

### pgAdmin over mutual TLS

If you host pgAdmin separately, behind a gateway that requires client
certificates, set these in the console container's runtime environment. The
Compose file doesn't pass them, so add them and the secret mounts in an
override; the root `.env` isn't enough:

```text
PGADMIN_INTERNAL_URL=https://pgadmin-gateway.internal:8443
PGADMIN_MTLS_ENABLED=true
PGADMIN_MTLS_CA_FILE=/run/pgadmin-tls/ca.crt
PGADMIN_MTLS_CERT_FILE=/run/pgadmin-tls/client.crt
PGADMIN_MTLS_KEY_FILE=/run/pgadmin-tls/client.key
```

`PGADMIN_INTERNAL_URL` defaults to `http://pgadmin:80`. With mTLS on, the URL
must be HTTPS with a hostname matching the server certificate, and all three
files are required. Any problem makes `/pgadmin/` answer 502, never a fallback
to HTTP. Values other than `true` or `false` fail closed.

The files are paths in the container, read for each new request. Mount them
read-only, readable by uid 1000 (the console doesn't run as root), for example
group 1000 with mode `0440` or a Kubernetes `fsGroup: 1000`. Keep all three in
one Secret projection so they change together, and coordinate certificate
rotation with the gateway.

The gateway must enforce mTLS and restrict access to pgAdmin itself: the
console's check doesn't protect a pgAdmin exposed elsewhere.
