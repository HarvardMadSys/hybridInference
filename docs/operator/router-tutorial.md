# Quickstart

Take a fresh clone to a working gateway on your own machine in three stages:

1. Prove the routing chain with a deterministic fake provider.
2. Add the Web and Admin Consoles, Postgres, accounts, API keys and request
   history to the same running Compose project.
3. Replace the fake provider with a local vLLM, SGLang or Ollama server.

The first two stages need no provider account, `.env` file, GPU, SMTP service
or paid API key, and CI runs them on every relevant change. To run from a
source checkout against real models, see [Installation](installation.md).

## What you need

- Docker Engine 24+ with Compose v2 (`docker compose version`) and a running
  daemon (`docker info` must succeed). On macOS, start Docker Desktop or
  Colima, and clone into a directory Docker may share with containers.
- Git, curl, GNU Make, and Python 3.11–3.13 (3.12 recommended).
- Several GB of free disk.
- Free loopback ports `18080` (backend), `13001` (frontend) and `15432`
  (Postgres); Stage 1 uses only `18080`. To change them, see
  [Port already in use](#port-already-in-use).

Node.js isn't needed (the frontend builds in Docker), and a GPU only for a
GPU-backed server in Stage 3.

## Stage 1: prove the router works

```bash
git clone https://github.com/HarvardMadSys/hybridInference.git hybridinference
cd hybridinference

make up DISTRIBUTION=example
```

This starts `example-provider`, a deterministic OpenAI-compatible upstream, and
`backend`, the gateway, with no database, frontend or authentication. Check
`/health`, `/site-config`, `/v1/models` and a routed completion:

```bash
make smoke DISTRIBUTION=example
```

```text
EXAMPLE_SMOKE_OK
```

### Inspect the gateway yourself

```bash
curl -s localhost:18080/health
```

```json
{"status": "healthy"}
```

Administrators also see the route count and database state (see
[Health checks](deployment.md#health-checks)).

```bash
curl -s localhost:18080/v1/models
```

This lists `example-chat`. With no database, the example seeds
`MODEL_CATALOG` from `distributions/example/config/models.json`; a real
deployment configures the catalog in Admin. To try a change, edit the model's
`name` there, rerun `make up DISTRIBUTION=example` and list the models again.
Restore the file before Stage 2.

```bash
curl -s localhost:18080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"example-chat","messages":[{"role":"user","content":"Say hello."}]}'
```

The reply, `RUNNABLE_EXAMPLE_OK`, comes only from the fake provider, so it
proves the gateway routed `example-chat` to the provider's own model name. With
`"stream":true` it arrives as `chat.completion.chunk` events ending in
`data: [DONE]`:

```bash
curl -sN localhost:18080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"example-chat","messages":[{"role":"user","content":"Say hello."}],"stream":true}'
```

`curl -s localhost:18080/routing` lists each model's routes with provider label
and weight ([upstream URLs](routing.md#api-endpoints) are for administrators).

Leave the stack running; Stage 2 builds on it.

## Stage 2: continue into the Web and Admin Consoles

```bash
make demo DISTRIBUTION=example
```

This adds Postgres, with a volume used only by the example, recreates the
backend against it with authentication on, and starts the frontend. On its
first start, the backend generates the secrets for sessions and API keys,
stores the example's settings, and logs a setup code, repeated at every start
until setup is done:

```bash
docker logs hybridinference-example-gateway 2>&1 | grep 'setup code'
```

Open <http://localhost:13001/setup> (or your `FRONTEND_PORT`):

1. Enter the code and create the administrator `admin` with a demo-only
   password: at least eight characters, with upper and lower case and a
   number. The account has no email and signs in by username. A real
   deployment should use a hard-to-guess name (see
   [The first admin account](deployment.md#the-first-admin-account)).
2. Select **Save and continue**, then **Finish**; the example needs none of
   those settings.
3. In **API Keys**, create a key and copy it (**Show key** shows it later).
4. In **Chat**, send a message to `example-chat`. The reply is
   `RUNNABLE_EXAMPLE_OK`.

Others can sign up at <http://localhost:13001/signup>; email verification is
off. To add providers, keys and models, use the **Providers** and **Routing**
tabs (see
[Runtime configuration from the admin console](configuration.md#runtime-configuration-from-the-admin-console)).

The frontend forwards `/v1`, `/auth`, `/user` and `/admin` on port `13001` to
the backend (see [the public path table](../developer/public-path-table.md)), so
you can call the API there:

```bash
export HYBRIDINFERENCE_API_KEY='<your copied key>'

curl -s localhost:13001/v1/chat/completions \
  -H "Authorization: Bearer ${HYBRIDINFERENCE_API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"model":"example-chat","messages":[{"role":"user","content":"Say hello."}]}'
```

The request then appears on the **Requests** page. The **pgAdmin** link works
only if you deploy pgAdmin separately.

Run the full-stack check:

```bash
EXAMPLE_DEMO_ADMIN_PASSWORD='<the same password>' \
make demo-smoke DISTRIBUTION=example
```

```text
EXAMPLE_FULL_SMOKE_OK
```

It signs in as `admin` (finishing setup if you skipped the browser steps),
exercises the console, playground, Admin API and request history, checks that
a non-admin gets `403`, and recreates the backend to confirm the account,
session and key survive. It prints no secrets and keeps the database.

## Stage 3: replace the fake provider with local inference

Start an OpenAI-compatible server (vLLM, SGLang, Ollama or similar) on the host,
listening where the gateway container can reach it, such as `0.0.0.0:8000`; a
server bound only to `127.0.0.1` is unreachable. `0.0.0.0` can expose an
unauthenticated model server to your LAN, so firewall the port or bind a
private interface Docker can reach.

In the Admin Console, open **Settings**, then **Providers**, and set:

| Setting | Value |
|---|---|
| `EXAMPLE_UPSTREAM_BASE_URL` | `http://host.docker.internal:8000/v1` |
| `EXAMPLE_UPSTREAM_API_KEY` | `local-placeholder` |
| `EXAMPLE_UPSTREAM_MODEL` | the model name your server serves |

Select **Save changes**, then **Restart gateway** when **Restart pending**
appears (or run `make demo DISTRIBUTION=example`). Clients still request
`example-chat`; the **Routing** tab shows the new base URL.

Exporting `EXAMPLE_UPSTREAM_*` in your shell now changes nothing, since stored
settings win (Settings marks them **Environment ignored**). To return to the
fake provider, **Reset** the three settings and restart.

`EXAMPLE_UPSTREAM_API_KEY` is what the gateway sends the provider;
`HYBRIDINFERENCE_API_KEY` is what clients send the gateway. Test the real model
with **Chat** or the Stage 2 `curl`, not the smoke checks, which expect the
fake reply.

## What the example contains

The example is one [distribution](../glossary.md#deployments):

```text
distributions/example/
├── EXAMPLE_OVERLAY
├── distribution.json
├── config/
│   ├── models.json
│   └── routing.json
├── deploy/
│   ├── backend.env
│   ├── docker-compose.yml
│   └── docker-compose.demo.yml
├── fixtures/fake-openai-provider/
├── smoke.py
└── full_smoke.py
```

- `distribution.json` has Stage 1's site settings (signup off); the demo's
  (signup on) are the `SITE_CONFIGURATION` in `deploy/docker-compose.demo.yml`.
  Both stages seed the catalog and routing policy from `config/`.
- `docker-compose.yml` runs the fake provider and the backend.
  `docker-compose.demo.yml` adds Postgres, the console and the example's own
  database volume, where settings live after the first start. It never touches
  the `hybridinference_postgres_data` volume a real deployment uses.
- `EXAMPLE_OVERLAY` keeps a plain `make up` from picking the example.

## Where to go next

- To build your own deployment, copy this directory, delete `EXAMPLE_OVERLAY`
  and the fake provider, replace every local-only name and secret, and read
  [Distribution customization](distribution-customization.md).
- [Configuration](configuration.md), [Adding a New Model](adding-models.md),
  [Routing](routing.md) and [Installation](installation.md).

## Stop, resume, and reset

After Stage 2 or 3, this stops everything but keeps the account, key, settings
and history; `make demo DISTRIBUTION=example` resumes:

```bash
make demo-down DISTRIBUTION=example
```

This deletes the example's data, including the administrator, secrets and
settings, so the next `make demo` starts at first-run setup. It can't touch the
production volume:

```bash
make demo-reset DISTRIBUTION=example
```

After Stage 1 only, use `make down DISTRIBUTION=example`. Once Stage 2 has
started, don't go back with `make up DISTRIBUTION=example`, which leaves a mix
of services; reset instead.

## Troubleshooting

### Port already in use

Pass the same overrides to every command:

```bash
BACKEND_PORT=28080 FRONTEND_PORT=23001 DB_PORT=25432 \
make up DISTRIBUTION=example

BACKEND_PORT=28080 make smoke DISTRIBUTION=example

BACKEND_PORT=28080 FRONTEND_PORT=23001 DB_PORT=25432 \
make demo DISTRIBUTION=example

BACKEND_PORT=28080 FRONTEND_PORT=23001 DB_PORT=25432 \
EXAMPLE_DEMO_ADMIN_PASSWORD='<the password from setup>' \
make demo-smoke DISTRIBUTION=example
```

Then use backend port `28080` in Stage 1 and frontend port `23001` afterwards.
Keep the same ports for every later `make demo` or `make demo-smoke`: the
first `make demo` stores links built from `FRONTEND_PORT`
(`SITE_PUBLIC_BASE_URL`, `BASE_URL`, `FRONTEND_URL`), and a later port change
doesn't update them. Fix them on the Settings tab, or reset the example.

### The setup page rejects the code

Use the code from the last line of the Stage 2 `docker logs` command; earlier
lines may belong to a database you've reset. Wrong codes are rate limited, but
the right one always works. No code in the log means setup is done: sign in.

The administrator has no email, so reset a forgotten password from the command
line:

```bash
docker exec -it hybridinference-example-gateway \
  python -m serving.auth.reset_password admin
```

It asks for the password twice and signs the account out everywhere;
`--generate` prints a strong one instead.

### Cannot connect to the Docker daemon

Start Docker Desktop or Colima, and wait until `docker info` prints a server
section.

### Empty `/v1/models`

In Stage 1, check that you passed `DISTRIBUTION=example` and that the JSON
seeds are valid, rerun `make up DISTRIBUTION=example`, and read
`make logs s=backend DISTRIBUTION=example`. In Stage 2, check **Settings** and
**Routing** in Admin, since stored values win over the seeds.

### `make up` chose another distribution

Always pass `DISTRIBUTION=example`. Without it, `make up` uses a real
distribution if your checkout has one, and never the example.

### Start over after a partial run

Run `make demo-reset DISTRIBUTION=example` and begin at Stage 1. Don't delete
Docker volumes by pattern or prune other projects: you could lose unrelated
data.

### Inspect a failed service

`make logs DISTRIBUTION=example` follows every service of the example. For one:

```bash
make logs s=backend DISTRIBUTION=example
```

Use `frontend`, `postgres` or `example-provider` for the others; Ctrl-C stops.
