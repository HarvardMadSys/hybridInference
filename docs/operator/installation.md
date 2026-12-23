# Installation

Run the gateway as the Docker stack or from an editable source checkout, then
create an administrator and a first model. The [Quickstart](router-tutorial.md)
needs no provider account, API key or `.env`, if you'd rather try one first.

## What you need

| For | Requirement |
|---|---|
| The Docker stack | Docker Engine 24+, Docker Compose v2+ and GNU Make |
| A source checkout | Python 3.11–3.13 (3.12 recommended) and [uv](https://github.com/astral-sh/uv) |
| Running the console outside Docker | Node.js 22 |

Use Linux or macOS.

## Running with Docker

```bash
git clone https://github.com/HarvardMadSys/hybridInference.git hybridinference
cd hybridinference
make up
```

On a fresh standalone installation, `make up` starts PostgreSQL and generates
a random password in the Docker volume `hybridinference_postgres_login`. It
never creates an `.env` file. The web administrator account is created
separately in the console.

Keep the login volume with your database. You can add an `.env` file later for
ports, bind addresses or `ADMIN_TWO_FACTOR_REQUIRED`: while it names none of
`DB_NAME`, `DB_USER` and `DB_PASSWORD`, the generated login stays in use. If
you already use an `.env` file or a distribution, keep its existing connection
settings. For a custom login, set all three in the environment before the first
start and supply the same values on subsequent runs.

```bash
make ps     # show the services and their health
curl -s http://localhost:8080/health
```

The backend listens on `127.0.0.1:8080`, the console on `127.0.0.1:3001` and
Postgres on `127.0.0.1:5432`; read the [Deployment Guide](deployment.md) before
exposing any of them.

Data lives in the volume `hybridinference_postgres_data`, which
`docker compose down -v` doesn't delete
([Resetting the stack](deployment.md#resetting-the-stack)). For an existing database, see
[Changing database credentials](database.md#changing-database-credentials).

### First-run setup

On first start against an empty database, the backend generates
`JWT_SECRET_KEY` (signs sign-in tokens) and `API_KEY_SECRET` (protects API
keys), stores them in the database, and logs a one-time setup code.

On a fresh standalone install, `make up` waits for the services to be ready
and shows the code in your terminal until you create the first administrator.
It omits the code in CI and when output is redirected. If you need the code
during setup, check the backend logs.

```bash
docker logs hybridinference-backend 2>&1 | grep 'setup code'
```

Open `http://localhost:3001`, which redirects to the setup page.

1. Enter the setup code (it's logged at every start until setup is done).
2. Create the administrator: a username and password, no email. Pick a
   username nobody will guess, since anyone who knows it can lock the account
   out of new browsers ([The first admin account](deployment.md#the-first-admin-account)).
3. Fill in the required deployment settings. There are no sample models; the
   console shows **Ask admin to configure** until you add one.
4. In **Admin → Routing**, add a provider and key, create a model, and verify
   the route before users see it. Aliases and other metadata are in
   **Admin → Routing → Models**. Follow the **Restart required** markers.

```{note}
Keep the database together with its secrets:

- `API_KEY_SECRET` can never change. A new value would break every API key.
- Changing `JWT_SECRET_KEY` signs everyone out.
- `ERASURE_FENCE_SECRET` takes `API_KEY_SECRET`'s value unless you set it in
  `.env` before the first start, and it can't change afterwards either; see
  [Database](database.md#secrets-for-deleting-accounts).
```

With `DB_ENABLED=false` there's no setup: every setting comes from the
environment, including `JWT_SECRET_KEY` and `API_KEY_SECRET` if user
authentication is on. Only with `USER_AUTH_ENABLED=false` as well can you omit
them (Stage 1 of the [Quickstart](router-tutorial.md)); that gateway routes
requests but has no accounts, API keys, request history or stored settings.

## Development checkout (no Docker)

```bash
git clone https://github.com/HarvardMadSys/hybridInference.git hybridinference
cd hybridinference

make setup-dev
```

`make setup-dev` creates `.venv` on Python 3.12, installs the project editable
with the `dev` dependency group, and installs the pre-commit hooks. It stops if
an existing `.venv` uses another minor version. By hand:

```bash
uv venv -p 3.12
source .venv/bin/activate
uv sync --group dev
```

Start the gateway from the repository root, where it reads `.env`; with a
database, the setup code appears in this terminal:

```bash
cp .env.example .env    # edit as above; a process started here reads it
uv run uvicorn serving.servers.app:app --no-proxy-headers --host 127.0.0.1 --port 8080
```

Start the console in a second terminal and open `http://localhost:3001`:

```bash
cd apps/frontend
npm ci
BACKEND_INTERNAL_URL=http://127.0.0.1:8080 npm run dev -- --hostname 127.0.0.1
```

Always set `BACKEND_INTERNAL_URL`: the console forwards API paths there and
doesn't read `.env`, and its default, `http://backend:8080`, exists only inside
Docker. `curl http://localhost:3001/health` checks the whole path. For just the
database in Docker:

```bash
make docker-volumes
docker compose -f deploy/docker/docker-compose.yml --env-file .env up -d postgres
```

## Configuration

`.env` holds only the `DB_*` connection, host ports and bind addresses, and a
few process and console values (see `.env.example`). Everything else is edited
in **Admin → Settings**; an environment value only seeds an empty database row
at startup, after which the stored value wins ([Configuration](configuration.md)).

Review these on a new deployment:

| Setting | Effect |
|---|---|
| `BASE_URL` | Public origin used in signup and password-reset links. Set it behind a TLS proxy: the server ignores `X-Forwarded-*`, so a blank value builds `http://…` links |
| `FRONTEND_URL` | Console URL in emails |
| `USER_AUTH_ENABLED` | `1` (default) requires an API key for inference; `0` allows anonymous inference but keeps account and admin sign-in. Switchable in **Admin → Settings → Sign-in & security** |
| `DB_STORE_FULL_CONTENT` | `false` (default) stores no prompts or responses; see [Request logging and privacy](database.md#request-logging-and-privacy) |
| `TRUST_PROXY_HEADERS` and the other proxy settings | Which proxies may report client addresses; see [Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md) |
| `ADMIN_TOKEN` | Optional legacy bearer token for `/admin/*`, at least 32 printable characters without spaces; blank disables it |
| `PROVIDER_ROUTE_TYPES` | Route types Admin may add per provider, as comma-separated `provider=type[\|type]` entries (e.g. `chutes=quota,openrouter=concurrency\|on_demand`); blank allows all |

Set proxy trust in `.env` before the first start, or in Admin afterwards: if
`.env` doesn't set `TRUST_PROXY_HEADERS` and `TRUST_CLOUDFLARE_HEADERS`, the
first start under Compose stores `0` for both and later `.env` edits are
ignored.

### Provider credentials

A model's `api_key`, `api_keys`, `base_url` and `provider_model_id` can each be
a `${VAR}` reference, resolved from the stored setting of that name, then the
environment, then the registered default. Only whole values are substituted:
`${VAR:-default}` and `${VAR}` inside a longer string stay literal.

```json
{
  "route": [
    {
      "kind": "openrouter",
      "base_url": "https://openrouter.ai/api/v1",
      "api_keys": ["${OPENROUTER_API_KEY}"]
    }
  ]
}
```

**Admin → Settings → Providers** lists the variables the catalog uses, marks
the required ones and stores their values (**Add variable** for unlisted
names); restart the backend after a change. Keys whose description says so,
such as `OPENROUTER_API_KEY`, also accept `OPENROUTER_API_KEY1` to
`OPENROUTER_API_KEY20`, and every one with a value joins the provider's key
pool. Keys added under **Keys** in **Admin → Routing → Providers** join the
same pool without a restart.

## Verifying the install

```bash
curl -s http://localhost:8080/v1/models

curl -s http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer ${HYBRIDINFERENCE_API_KEY}" \
  -d '{"model":"<model-id>","messages":[{"role":"user","content":"Say hello."}]}'
```

Use a model id from `/v1/models`, and drop the `Authorization` header if
`USER_AUTH_ENABLED=0`. Any OpenAI client works with the gateway as its
`base_url`:

```python
from openai import OpenAI

client = OpenAI(api_key="<your-api-key>", base_url="http://localhost:8080/v1")

response = client.chat.completions.create(
    model="<model-id>",
    messages=[{"role": "user", "content": "Say hello."}],
)
print(response.choices[0].message.content)
```

In a development checkout, `make check` runs the linters and default tests
([Contributing](../developer/contributing.md#quality-gates)).

## Troubleshooting

| Symptom | Fix |
|---|---|
| `required variable DB_USER is missing a value: DB_USER must be set in .env file` | Fill in `DB_USER` and `DB_PASSWORD` in `.env` |
| `env file ... .env not found` | Restore the original environment file if your deployment uses one. A fresh standalone `make up` needs no file. |
| `Authentication configuration incomplete: set JWT_SECRET_KEY, API_KEY_SECRET` | The backend couldn't read its settings from the database; an earlier `Configuration load failed after 3 attempts` line says why. Fix the connection, don't add the secrets to `.env` |
| The setup page rejects the code | Use the code from the last line `docker logs` prints. No code at all means setup is complete: sign in, or [reset the password](deployment.md#resetting-a-forgotten-password) |
| A banner says a setting is missing | Fill in the settings marked **Missing** in **Admin → Settings**. Catalog provider keys are never required: until set, their routes are skipped and logged |
| Signing in fails after a settings change | Reset the setting from the command line ([Without the console](configuration.md#without-the-console)) |
| Import errors when running from source | Run `make setup-dev`, then start with `uv run` or with `.venv` activated |
| Every request 404s and `/v1/models` is empty | No model yet: create one in **Admin → Routing**. The startup log shows whether the stored catalog loaded (`Registered N routes from the database route catalog`) or what went wrong |
| Port already in use | Override `BACKEND_PORT`, `FRONTEND_PORT` or `DB_PORT` in `.env` |
