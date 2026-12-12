# Backend Extensions

When your deployment needs behavior the gateway doesn't ship, a backend
extension lets you add it without forking the code. This page shows you how to
load one and what it can do: add an adapter kind, decide who may use the Cloud
Agent, and report provider quotas. If configuration alone can make your change,
see [Distribution customization](../operator/distribution-customization.md)
instead.

A backend extension is a trusted Python module that a deployment loads into the
gateway at startup.

## Loading an extension

List the module names, comma-separated, in `BACKEND_EXTENSIONS` (empty by
default). Each module defines a synchronous `register()` that takes no
arguments.

At startup, after loading `.env` and before building any routes, the gateway
imports each module once and calls its `register()`. If either step fails, the
gateway refuses to start; it never falls back to another adapter.

Treat an extension as trusted server code, not as configuration:

- Make it importable through the deployment, for example a read-only mount of
  its overlay.
- Never derive module names from a request, and never let an admin form choose
  them.
- Import all of its code at startup, and restart the backend after you change
  it.

### Adding an adapter kind

Call
`serving.servers.registry.register_adapter_factory(kind, factory, *, override=False)`
from `register()`. The factory receives the route's configuration dictionary,
before built-in provider defaults are applied, and returns an adapter.

A kind can be registered only once, and it becomes a reserved provider label.
To replace a built-in kind, pass `override=True`. `register()` may also add
entries, in place, to the shared runtime-setting and provider metadata
dictionaries.
[Deployment-local adapters](provider-adapters.md#deployment-local-adapters) has
a minimal factory example.

## Cloud Agent access

Each deployment decides who may use or administer its Cloud Agent, and an
extension is where you write that rule. Register one synchronous callback with
`serving.agent_access.register_agent_access_policy(policy)`.

The gateway first checks that the user exists and is `active`. Only then does
it call your callback, with a read-only mapping that holds only `user_id` and
`role`. The callback returns a `list[str]` or `tuple[str, ...]` of permissions:

- `agent.use` lets the user use the Agent.
- `agent.admin` lets the user administer it. It's valid only together with
  `agent.use`.

Anything else makes the result invalid. If no policy is registered, every role
is denied.

The standalone Agent reads the decision from
`GET /internal/users/{user_id}/agent-access`, with the
`GATEWAY_GRANT_DISPATCH_TOKEN` bearer token. The response holds only `user_id`,
`allowed` (true when `agent.use` is granted) and `permissions`, in the order
`agent.use`, `agent.admin`. A denial is still HTTP 200, with `allowed: false`.

The policy runs on every request. The account it sees, though, may be up to 60
seconds old if it was changed outside this gateway process.

The endpoint can also answer with an error:

| Response | When |
|---|---|
| 403 `subject_unavailable` | The account is unknown or inactive; the callback does not run |
| 503 `agent_access_unavailable` | The callback raised or returned an invalid result |
| 401 | The dispatch token is missing or wrong |
| 404 | The gateway has no dispatch token configured, so it offers no internal endpoints |

## Quota reporting

Two parts of the gateway read provider usage from quota sources: the **Quotas**
section of **Admin → Routing → Providers**, and RouteWise's quota-aware
routing. The gateway ships no quota source of its own. Instead, an extension
registers one per provider, built on the provider's usage API or on your own
metering.

Call
`serving.admin.provider_quotas.register_quota_fetcher(provider, display_name, fetch)`
from `register()`. A second registration for the same provider needs
`override=True`.

The gateway awaits `fetch(operational_store, services)`. RouteWise passes
`(None, None)`, so your fetcher must work without them. The fetcher:

- returns one `ProviderQuotaResult` per configured key;
- turns its own failures into results instead of raising;
- only queries usage.

Each result holds `ProviderQuotaUsage` rows with `label`, `used`, `limit`,
`unit` and an optional timezone-aware `reset_at`.

A route's `quota_source.provider`, `usage_label` and `unit` must match a
returned result and row exactly. The provider name is your deployment's own
choice.

A few rules keep the numbers trustworthy:

- Report the account and window that the quota pool shares, and keep
  independent accounts in separate sources.
- Never report a failed query as zero usage.
- RouteWise spends one request at a time, so it needs a count-based source. A
  percentage isn't a request allowance.

A route's `quota.limit` only cross-checks the source's limit. A source with no
successful snapshot stays unready, and a failed refresh keeps the last snapshot
plus the requests counted since.

### Run a local quota source

You can watch quota-aware routing work on your own machine with the
[example extension](../../distributions/example/quota_extension.py). It reads
`/usage` from the bundled fake provider. Its daily counter lives in memory and
resets on restart or at UTC midnight, so treat it as a demonstration, not as
accounting.

From the repository root, after the developer setup, start a simulated quota
provider:

```bash
uv run python distributions/example/fixtures/fake-openai-provider/server.py \
  --port 18353 --response-text ROUTED_TO_QUOTA --quota-limit 100
```

Next, start a slower, priced fallback (its prices are fictional):

```bash
uv run python distributions/example/fixtures/fake-openai-provider/server.py \
  --port 18352 --response-text ROUTED_TO_FALLBACK --ttft-delay-ms 400
```

Then start the gateway with the opt-in
[quota registry](../../config/examples/models.routewise.quota.json):

```bash
export DEMO_ADMIN_TOKEN=local-quota-demo-only-not-for-production

PYTHONPATH=.:apps/backend \
  PYTHON_DOTENV_DISABLED=1 \
  BACKEND_EXTENSIONS=distributions.example.quota_extension \
  EXAMPLE_QUOTA_BASE_URL=http://127.0.0.1:18353 \
  MODEL_CATALOG="$(cat config/examples/models.routewise.quota.json)" \
  ROUTING_POLICY="$(cat config/examples/routing.minimal.json)" \
  DB_ENABLED=false USER_AUTH_ENABLED=false ADMIN_TOKEN="${DEMO_ADMIN_TOKEN}" \
  JWT_SECRET_KEY=local-quota-demo-signing-secret-not-for-production \
  uv run uvicorn serving.servers.app:app --no-proxy-headers --host 127.0.0.1 --port 18080
```

These settings turn off `.env` loading and user authentication, and use a
public admin token and JWT signing secret. Keep the listener on loopback, and
never use them in a real deployment.

Read the result the console shows:

```bash
curl http://127.0.0.1:18080/admin/provider-quotas \
  -H "Authorization: Bearer ${DEMO_ADMIN_TOKEN}"
```

Send a few requests, and give the first five-second probe and snapshot cycle
time to finish:

```bash
curl http://127.0.0.1:18080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"quota-demo","messages":[{"role":"user","content":"hi"}]}'
```

The response names the fixture that answered. At first, requests go to the
fallback: the quota route needs a usage snapshot and evidence for its cost
envelope before RouteWise picks it. Chat requests, probes included, use up the
mock quota.

To simulate exhaustion, restart the quota fixture with
`--quota-limit 100 --quota-used 100`. After the next snapshot, requests go to
the fallback again.

To see the card in the console, configure the same extension and registry on a
local full-stack demo backend (see the
[Quickstart](../operator/router-tutorial.md)). Open **Routing → Providers** and
scroll to **Quotas**, below the keys. Inside Compose, `127.0.0.1` is the
backend container, not the host. When there are no results, the Quotas section
links back to this page; the rest of the Providers page needs no quota source.

For your own integration, copy the extension and replace its query with a data
source you're authorized to use. Keep the result contract, give every request a
timeout, and keep credentials out of responses and logs.
