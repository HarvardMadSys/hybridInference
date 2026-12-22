# Database

The gateway keeps request logs, accounts, API keys, settings and runtime admin
changes in PostgreSQL. With `DB_ENABLED=false` it still routes requests,
without any of those, reading every setting from the environment. `/health`
tells this apart from a database outage
([Health checks](deployment.md#health-checks)).

## Connection settings

These are the application defaults. The standalone Docker stack supplies its own login automatically.

| Variable | Default | Notes |
|---|---|---|
| `DB_ENABLED` | `true` | `false`, `0` or `no` disables the database entirely |
| `DB_HOST` | `localhost` | Compose sets `postgres` inside the backend container |
| `DB_PORT` | `5432` | Under Compose, the host side of the port mapping; the container always uses 5432 |
| `DB_NAME` | `hybridinference` | Defaults to `hybridinference` in the standalone stack |
| `DB_USER` | `postgres` | Supplied by the standalone stack |
| `DB_PASSWORD` | *(empty)* | Supplied by the standalone stack |

These three live in the database, under **Admin → Settings → Logging &
privacy** (**Privacy**, or **Advanced** for `ERASURE_FENCE_*`):

| Setting | Default | Notes |
|---|---|---|
| `DB_STORE_FULL_CONTENT` | `false` | Store prompts and responses; applies after a backend restart. See [Request logging and privacy](#request-logging-and-privacy) |
| `ERASURE_FENCE_SECRET` | *(empty)* | Key for the records that keep deleted accounts deleted; can never change once set. See [Secrets for deleting accounts](#secrets-for-deleting-accounts) |
| `ERASURE_FENCE_PROTOCOL_READY` | `false` | Turns on permanent account deletion |

Size `max_connections` for 18 per gateway process plus your other tools: a
general pool of 10, 4 for the key, session and quota lookups before a request
is served, and 4 for alert history. A request that can't get one of its 4
within 3 seconds gets a 503 with `Retry-After`.

The bundled stack runs `postgres:16.16` (`-E UTF8 --locale=C.UTF-8`) on
`127.0.0.1:${DB_PORT:-5432}` only. Use an SSH tunnel to reach it from another
machine; don't widen the binding.

Text PostgreSQL can't store gets a 400: NUL (U+0000, or `\u0000` in `jsonb`),
logged without the text, and lone surrogates (U+D800 to U+DFFF, as `\ud800` or
raw bytes). Surrogate pairs, such as JSON emoji, are fine. The batch routes and
the alert-history ingest check their own bodies
([middleware list](../developer/architecture.md#1-middleware)).

## Changing database credentials

The standalone stack uses `hybridinference` for the database and user by
default. PostgreSQL creates that user as a superuser on first initialization.
Only the database container can write the password volume. The gateway and
migrations read the password through `DB_PASSWORD_FILE`. A nonempty
`DB_PASSWORD` takes precedence.

Back up the database and protect the login volume before changing credentials.
Stop the gateway and disconnect other clients. To rename the database, connect
to another database and run `ALTER DATABASE old_db RENAME TO new_db`. To
rename the user, connect as a different superuser and run `ALTER ROLE old_user
RENAME TO new_user`. Substitute your actual names. Use `\password new_user` in
psql to change the password.

Verify the new login and run `make up` with the updated settings. Supply them
on every subsequent run. Changing environment variables alone cannot rename a database
or reset its password. If the login volume goes missing, restore it or supply
the original credentials. The stack refuses to generate a new password for
existing data.

## How the schema is created

The migrations in `apps/backend/migrations/` create and change every table. A
deploy runs them with the new image before it restarts the gateway
([Applying schema migrations](deployment.md#applying-schema-migrations)). To
run them yourself:

```bash
make migrate                    # the bundled Compose stack

uv run python -m migrations upgrade   # a source checkout, from the repository root
```

It uses the `DB_*` settings and does nothing when `DB_ENABLED` is off;
`python -m migrations status` compares the database's revision with the
code's. The gateway issues no DDL: it won't start on a database with no
revision or an older one, and starts with a warning on a newer one (a restored
previous image) that still supports its code. A database from before
versioning needs nothing; `0001_baseline` brings it to the baseline.

Each statement waits at most 3 seconds for a table lock; if a long reader such
as a nightly `pg_dump` holds one, the migration rolls back and exits with
status 75, listing the lock holders. Keep schema-changing releases out of the
backup window. A second migration waits up to 60 seconds for a running one,
then fails.

A schema change is a new revision in `apps/backend/migrations/versions/` that
keeps the previous release working, since that release serves during the
migration and is what a failed deploy restores: `compatibility = "expand"`, or
`"contract"` with `raise_compat_floor`. Never edit or revert a revision that
has run on a shared database. Large `api_logs` indexes are built in the
background instead, so they don't block request logging.

## What the tables hold

`\dt` in psql lists every table. By group:

| Group | Tables | Contents |
|---|---|---|
| Request history | `api_logs`, `api_log_content`, `api_log_messages`, `api_log_tool_sets`, `api_stats_hourly`, `provider_hourly_*`, `request_volume_hourly`, `user_usage_daily*`, `daily_activity`, `admin_view_*` | One row per request (model, provider, tokens, latency, TTFT, status, cost), its content (see [Where request content is stored](#where-request-content-is-stored)), the hourly and daily rollups behind the dashboards, and cached results of the slowest admin views |
| Public statistics | `public_stats_snapshots`, `api_log_retained_*` | The snapshots behind `GET /public-stats`, and totals kept for requests pruned from `api_logs`, without account ids |
| Settings | `app_config`, `site_settings`, `config_*`, `routing_config_revisions` | Stored settings and documents, secrets included; runtime switches and the setup marker; the counters that spread changes to every process. See [Settings and first-run setup](#settings-and-first-run-setup) |
| Accounts and sign-in | `users`, `projects`, `api_keys`, `account_quotas`, `auth_sessions`, `browser_session*`, `login_events`, `email_verification_tokens`, `password_reset_tokens`, `identity_auth_codes`, `api_key_authorization_codes`, `application_accounts`, `phone_auth_*`, `user_two_factor`, `two_factor_recovery_codes`, `user_identities`, `sso_*`, `orgs`, `org_sso_connections`, `org_memberships` | Accounts, projects, API keys with budgets and model allowlists, sessions, sign-in history, email verification and password reset links (stored as token hashes), phone codes, authenticators and recovery codes, single sign-on identities, [organizations](organizations.md) with their SSO connections and members, the hashed one-time codes of [API key authorization](api-key-authorization.md), and accounts applications created for their users, by the hash of each user's handle |
| User tags | `user_tags`, `user_tag_members` | Named groups of accounts and their members' limits |
| User portraits | `user_portraits`, `user_portrait_runs`, `user_portrait_summaries` | The model-written portrait of each account whose daily spend crossed the line, each day's latest sweep, and each account's latest summary of its past month; see [User portraits](user-portraits.md) |
| Admin | `admin_audit_log`, `signup_allowed_domains`, `site_updates`, `email_broadcast*` | Audited admin changes, signup policy, announcements and broadcasts |
| Routing overrides | `provider_definitions`, `provider_api_keys`, `provider_route_*`, `provider_weight_overrides`, `provider_env_key_min_roles`, `disabled_provider*`, `model_visibility_overrides`, `model_concurrency_exemptions` | Runtime Admin changes to providers, routes and models; see [Runtime configuration from the admin console](configuration.md#runtime-configuration-from-the-admin-console) |
| Cost and quota | `user_daily_cost`, `api_key_daily_cost`, `spend_*`, `accounting_currency_migrations` | Daily spend per user and per key, project budget counters, each organization's monthly counter, the shared spend mode's reservations and settlements, and the currency migration's audit table |
| RouteWise | `routewise_probe_*` | Latency probe samples, and the lease that stops two workers probing at once |
| Responses API | `openai_responses` | Stored `/v1/responses` state when content storage is on, kept 30 days |
| Experiments | `experiment_results` | Each sampled request's two outcomes, the user's and the shadow's, with text only when an experiment asks for it and content storage is on, kept `experiments_retention_days`; see [Experiments](experiments.md#results) |
| Batch inference | `batch_*` | Batches with their requests, attempts, results and files until `BATCH_RETENTION_DAYS` after they finish, plus webhooks, per-model caps and scheduling state; see [Running batch inference](batches.md#running-batch-inference) |
| Geo analytics | `geo_hourly_*` | Hourly request and token counts per country; no addresses |
| GPU fleet metrics | `openinfra_*` | Host, GPU and engine metrics that GPU hosts report for the public `/openinfra` page: live rows, per-second samples, rollups, request events and a record of archived weeks; see [OpenInfra](openinfra.md) |
| Agents | `agent_grants` | Short-lived grants this gateway mints for an external agent control plane |
| Account deletion | `erasure_fence` | Keyed fingerprints of permanently deleted accounts; see [Secrets for deleting accounts](#secrets-for-deleting-accounts) |

### Settings and first-run setup

- `app_config`: one row per setting, keyed by environment variable name, with
  `value` spelled as in the environment (`true`, `a,b,c`), `secret`, `source`
  (`admin`, `setup`, `env_import` or `generated`), `updated_at` and
  `updated_by`. Secrets are plaintext; the admin API never returns them. A row,
  even empty, overrides the environment ([Settings stored in the database](configuration.md#settings-stored-in-the-database)).
- `site_settings`: runtime switches, and `setup_completed_at` once the first
  administrator exists. Before that, its `setup_code` row holds the one-time
  code: database read access can create the first administrator.
- `users`: the setup administrator signs in with `login_name` (unique
  regardless of case) and has no `email`; phone signups have `phone` instead.
  Service accounts (`is_service_account`) have no email and no browser
  sign-in. An administrator rotates their key (Admin → Users, or
  `POST /admin/service-accounts/{id}/rotate-key`), keeping its row, limits and
  history; the old secret stops working at once.
- `users.user_name`, the display name: sign-up, the profile, first-run setup
  and new service accounts refuse control characters (tabs and line breaks
  included), line or paragraph separators and bidirectional controls;
  [single sign-on](sso.md#what-a-sign-in-does) strips them. Older names are
  kept; find them with
  `SELECT id FROM users WHERE user_name ~ '[\x01-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]'`.
- `users.signup_consent`: `terms`, `research` (terms plus research consent,
  asked while `signup_research_consent` is on), `none` (single sign-on,
  first-run setup, service accounts), or NULL for older accounts.
  `users.research_consent_at` is when the account consented; research exports
  take only requests from then on
  ([Distribution customization](distribution-customization.md#what-you-can-customize)).

## Request logging and privacy

With `DB_STORE_FULL_CONTENT` at its default, `false`, the gateway never writes
request text: `prompt`, `response` and `request_payload` are `NULL`, and
`/v1/responses` state isn't stored. The tool list is kept either way. Token
counts, cost, latency, TTFT, the conversation's shape (`num_turns`,
`num_user_turns`, `num_tool_calls`) and a fingerprint of the newest user
message (`last_user_msg_*`) are always recorded.

Turning it on stores full prompts and responses (weigh that against your
users' expectations), capped at:

- 4 Mi characters for the conversation (on chat routes, the messages and
  tools);
- 64 Ki characters shared by the rest of the body, `system` or `input`
  included, smallest fields first;
- 64 Ki characters per part of a refused request (a 4xx other than 499).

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
list stored under it. Once the content ring holds data, permanent account
deletion must run on a release that knows about the content ring: the database
refuses deletions from older releases during a rolling upgrade or rollback so
they can't leave content behind. If you roll back to a release from before the
content ring, it keeps serving on this schema, but it shows no content for the
requests a newer release logged (and any daily usage rollups it fills while
rolled back have their ask-question count repaired in place once a ring-aware
release returns while that day's logs and ring content are still complete).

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
content ever expires. The function rejects a cutoff after today UTC so an
off-by-one or local-timezone date can't truncate live days. Run
`api_log_content_expire` in its own short transaction and commit immediately —
never inside the archive or `api_logs` delete transaction: content queries
through `api_logs_full` lock every ring partition during planning and wait while
a slot's `TRUNCATE` lock is held.

The call returns a row for each slot it removed days from, with the action it
took and the number of requests whose content it removed:

- `truncate` empties a slot that held only days you're removing. It writes
  almost no WAL, leaves nothing to vacuum and returns the space at once.
- `delete` removes those days' rows one by one. It's used when the slot also
  held a day you keep (because missed runs left content there for 16 days or
  more) or a reader was using it, and always for the slots of today and
  tomorrow UTC, which request logging is filling. Live-slot and wrapped-slot
  fallbacks emit a PostgreSQL `WARNING` so a window over 14 days or a stalled
  prune shows up in logs.

### Which session a request belongs to

`api_logs.session_id` groups one conversation's requests, from the first of
these the gateway finds:

| Read from | Sent by |
|---|---|
| `X-Session-ID` header | Anything using the gateway's own contract; always wins |
| `session-id` / `thread-id` headers (also spelled `session_id` / `conversation_id`) | Codex CLI |
| `x-session-affinity` / `x-opencode-session` headers | OpenCode and its Kilo Code fork |
| `metadata.session_id` or `client_metadata.session_id` in the body | Clients that label the session in the body; Codex uses `client_metadata` |
| `x-claude-code-session-id` header | Claude Code |
| `metadata.user_id` in the body | Claude Code, as a JSON object with a `session_id` (version 2.1.78 and later) or a `user_<hash>_account_<uuid>_session_<uuid>` string (earlier); `parent_session_id` is ignored |

Kilo Code's newer request path sends none until it takes OpenCode's fix
(`sst/opencode#43188`). `metadata.session_id_source` records the source, and
Recent Requests in Admin filters by session. Session ids are client-supplied
labels, never used for authorization, billing or rate limits; values over 128
characters or with control characters are dropped. They're recorded
regardless of `DB_STORE_FULL_CONTENT`.

## Secrets for deleting accounts

Permanently deleting a user writes a fingerprint of the account, keyed by
`ERASURE_FENCE_SECRET`, to `erasure_fence`, so a request-log write already in
flight can't bring the user's rows back. You choose the key once: the gateway
records it at its first start against a database and then refuses to start
with any other. Left empty, the fence uses `API_KEY_SECRET` (generated at that
start unless the environment supplies one); for a separate key, set
`ERASURE_FENCE_SECRET` in `.env` before the first start. Neither secret can
change afterwards, and Admin refuses both. An `ERASURE_FENCE_SECRET` added to
the environment later stops the backend from starting, so remove it. After a
mismatch (say, a backup restored beside different secrets), restore the
original value; never delete fence rows to get past it.

Leave `ERASURE_FENCE_PROTOCOL_READY` off until every process that writes
`api_logs` runs a version that checks the fence.

## Backup

```bash
make backup BACKUP=/private/path/gateway.dump
make restore-check BACKUP=/private/path/gateway.dump
```

The default `BACKUP` is `.ops/<distribution>/gateway.dump`, outside Git and
Docker builds. `make restore-check` restores the dump into a throwaway
container and runs this release's migrations there; it adds a second server's
load and needs about twice the database's size plus 1 GiB free on Docker's
volume disk.

By hand, use `pg_dump` in custom format, and never add `-t` to `docker exec`
(a TTY corrupts the binary stream):

```bash
docker exec hybridinference-postgres \
  sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > hybridinference-$(date +%F).dump
```

To restore over a running database, stop only the backend first,
`docker stop hybridinference-backend` (`make down` stops Postgres too):

```bash
docker exec -i hybridinference-postgres \
  sh -c 'exec pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < hybridinference-2026-01-01.dump
```

```{warning}
The database stores every setting in plaintext, including provider keys, the
SMTP password, webhook URLs, and the `JWT_SECRET_KEY` and `API_KEY_SECRET` that
sign sessions and protect API keys, plus user prompts if
`DB_STORE_FULL_CONTENT` was ever on. A dump, a backup, or psql or pgAdmin
access is enough to call your providers, decrypt users' stored API keys and
sign administrator tokens: protect them like those credentials.
```

To delete all data, see [Resetting the stack](deployment.md#resetting-the-stack);
the runnable example's `make demo-reset DISTRIBUTION=example` uses its own
volume and can't delete `hybridinference_postgres_data`.

## Inspecting the database

```bash
docker exec -it hybridinference-postgres \
  sh -c 'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

`\d api_logs` shows the request log's columns. If `make ps` shows Postgres on
anything but `127.0.0.1:...`, it listens beyond this host.

## Optional: pgAdmin

pgAdmin is in the Compose file's `admin` profile. Pass the profile on every
command, `make down` included, or set `COMPOSE_PROFILES=admin` in `.ops.env`;
otherwise `make up` skips pgAdmin and `make down` leaves it running.

```bash
make up   COMPOSE_PROFILES=admin
make down COMPOSE_PROFILES=admin
```

The console serves it at `/pgadmin/`; its `pgadmin` network reaches only the
console and the database. The Compose file pins `dpage/pgadmin4:9.19`; a
volume that ran `dpage/pgadmin4:8` is upgraded on first start and can't go
back.

### Authentication

Two checks protect pgAdmin, both on by default:

- The console's route handler (`apps/frontend/src/app/pgadmin/[[...path]]/route.ts`)
  admits only a backend-verified admin session (with an authenticator code in
  this browser, if `ADMIN_TWO_FACTOR_REQUIRED` is on) and refuses on any
  error. pgAdmin publishes no host port, so this is the only way in.
- pgAdmin's own login, `PGADMIN_EMAIL` and `PGADMIN_PASSWORD`, while
  `PGADMIN_CONFIG_SERVER_MODE` is `True` (the default); `False` means no login.
  Set the password before pgAdmin first starts, or it refuses to set up its
  volume (`docker logs hybridinference-pgadmin`).

pgAdmin keeps its first login: a volume first started without a password signs
in as `admin@local.dev` / `admin` (change it in pgAdmin), and one first started
with server mode off has no login until you reset it (below). Compose pins
`PGADMIN_CONFIG_MASTER_PASSWORD_REQUIRED` to `"False"`.

For an SSH tunnel, `PGADMIN_PUBLISH=1` (on every command, like the profile)
publishes pgAdmin on the host's loopback at `PGADMIN_PORT` (default 5050). That
port skips the console's check and is open to every host account: never
combine it with server mode off.

```bash
make up COMPOSE_PROFILES=admin PGADMIN_PUBLISH=1
ssh -L 5050:127.0.0.1:5050 <user>@<your-gateway-host>
```

```{note}
pgAdmin and the agent web app (`/agents`) share the console's origin, so their
scripts run with the authority of the browser's console session. The proxies
scope each app's cookies, service worker and framing, but only a separate
origin removes the shared authority: serve the agent on its own hostname with
`AGENT_PUBLIC_URL` and both proxy targets unset
([The cloud agent proxy](../developer/public-path-table.md#the-cloud-agent-proxy)).
```

### Registering the database

1. `Servers` → right-click → `Register` → `Server`.
2. **General**: any name.
3. **Connection**: host `postgres`, port `5432`, maintenance database `DB_NAME`,
   username `DB_USER`, password `DB_PASSWORD` (the values inside the container
   network, not the host port mapping).

### Resetting pgAdmin

Saved connections live in the `hybridinference_pgadmin_data` volume. To start
over:

```bash
make down COMPOSE_PROFILES=admin
docker volume rm hybridinference_pgadmin_data     # destroys saved connections only
make up   COMPOSE_PROFILES=admin
```

### pgAdmin over mutual TLS

For a separately hosted pgAdmin behind a gateway that requires client
certificates, set these, with the secret mounts, in a Compose override for the
console container (the root `.env` doesn't reach it):

```text
PGADMIN_INTERNAL_URL=https://pgadmin-gateway.internal:8443
PGADMIN_MTLS_ENABLED=true
PGADMIN_MTLS_CA_FILE=/run/pgadmin-tls/ca.crt
PGADMIN_MTLS_CERT_FILE=/run/pgadmin-tls/client.crt
PGADMIN_MTLS_KEY_FILE=/run/pgadmin-tls/client.key
```

`PGADMIN_INTERNAL_URL` defaults to `http://pgadmin:80`; with mTLS on it must
be HTTPS, matching the server certificate, with all three files. Any problem,
or a value other than `true` or `false`, makes `/pgadmin/` return 502; it never
falls back to HTTP.

The files are re-read for each new request. Mount them read-only for uid 1000
(the console isn't root), for example group 1000 with mode `0440` or a
Kubernetes `fsGroup: 1000`, in one Secret projection so they change together,
and coordinate certificate rotation with the gateway. The gateway must enforce
mTLS and restrict access itself: the console's check doesn't protect a pgAdmin
exposed elsewhere.
