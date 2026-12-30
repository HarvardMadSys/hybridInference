# Backend Extensions

A backend extension is a trusted Python module, loaded at startup, that adds an
adapter kind, registers account policies or identity clients, decides who may
use the Cloud Agent or reports provider quotas.
If configuration alone can do it, see
[Distribution customization](../operator/distribution-customization.md).

## Loading an extension

List modules, comma-separated, in `BACKEND_EXTENSIONS` (empty by default). After
loading `.env` and before building routes, the gateway imports each once and
calls its synchronous, no-argument `register()`. If either fails, the gateway
won't start; it never falls back to another adapter.

Extensions are server code: ship them with the deployment (for example a
read-only overlay mount), never take module names from a request or admin
form, import all their code at startup, and restart after changing them.

### Adding an adapter kind

From `register()`, call
`serving.servers.registry.register_adapter_factory(kind, factory, *, override=False, provider=None)`.
The factory turns the route's configuration dictionary, before built-in
provider defaults, into an adapter. A kind registers once and becomes a
reserved provider label; `override=True` replaces a built-in one.
`register()` may also add entries in place to the shared runtime-setting and
provider metadata dictionaries. A minimal factory is in
[Deployment-local adapters](provider-adapters.md#deployment-local-adapters).

A kind is its own provider unless `provider=` names another: use that for a
second way to call a provider you already have, such as a subscription endpoint
with its own request shape. The kind's routes then carry that provider's label,
use its keys and are switched off with it, and Admin shows one provider. Keep
the kind in the catalog's routes: endpoint IDs contain it. Set the provider's
entry in `serving.routing_runtime.provider_specs.PROVIDER_TARGETS` to a
`ProviderTarget` of that kind, which Admin uses for new and edited routes.
Routes saved, or a provider switched off, under the kind's name count as the
provider's; usage already logged keeps the old label. Use this only where both
take the same keys: the provider's keys go to all its routes, and keys stored
under the kind's name are not moved to it.

## Consent policy

Call `serving.auth.research_consent.register_consent_policy` once from the
extension. Supply these keyword arguments.

| Argument | Contract |
|---|---|
| `terms` | Public plain text by locale. Supply `en` and optionally `zh-CN`. |
| `refusal` | What to tell a registrant who has missed a required confirmation. |
| `signup(accepted)` | Return `"research"` for explicit acceptance or `None` to refuse before creating the account. |
| `pending(store, account)` | Async. Return whether this signed-in account needs to accept. Recheck a stale negative against `store.get_research_consent_at(account["id"])`. |
| `eligible(consented_at, received_at)` | Synchronous. Return `True` to admit a request to a consent-filtered experiment or research export. The gateway excludes missing, ambiguous and later consent times before calling. |

Each translation supplies `header`, `overview`, `data_use` (paragraphs),
`notice`, a nonempty `items` list and two screens, `signup` and `sign_in`.
Each item needs an `id`, `title`, `body` and checkbox `label`. Body blocks can be
paragraphs, lists of bullets or a pair of strings named `contact` and
`fallback`, selected by the availability of a contact email. The console
inserts `{app_name}` and `{contact_email}` as text.

Each screen specifies `kicker`, `title`, `intro`, `submit` and an ordered list
of `confirmations`. The sign-in screen also specifies `decline`. Include
`terms` and every item id exactly once on both screens. Include `age` on
signup and optionally on sign-in. The console reserves `age` and `terms`.
Keep item ids unique and preserve the order of each list across languages.
Load terms at extension startup. The gateway publishes the validated copy as
`consent_terms` on `/site-config` only while collecting consent.

[Enabling collection and upgrading](../operator/distribution-customization.md#research-consent)
covers the existing setting and records. A compiled legal module continues
to own its entire checklist and text.

## Additional identity clients

Register each audience in trusted startup code. For example,

```python
from serving.utils.identity_tokens import register_identity_client

register_identity_client(
    client_id="reports",
    label="Reports",
    redirects_key="IDENTITY_REPORTS_REDIRECTS",
)
```

Set its exact callback URLs under Integrations. Each client owns one guarded
`IDENTITY_*_REDIRECTS` setting. The console learns only configured client ids
and labels from `identity_clients` on `/site-config`. The server checks callbacks
and binds the code and token to the client. Only pass `include_email=True`
for an application authorized to receive the account's verified email. The
console tells the user so before they continue, from `identity_email_clients`
on `/site-config`.

The built-in `cloud-agent` client gets no email by default. If the Cloud Agent's
administrators approve each account and need to see whose it is, call
`serving.utils.identity_tokens.grant_email("cloud-agent")` once at startup.

To name an external proposer in the admin experiment list, call
`serving.servers.routers.admin.experiments.register_research_source(label)`
once at startup. This label is for display only. It grants no access and
does not change the research API.

## Site reports

Call `register_site_reports(SiteReports(...))` once from `register()`. The types live in `serving.analytics.site_reports`. Missing entries stay disabled. The gateway mounts each `AdminReport` behind its administrator check and runs only the scheduling callbacks supplied at startup. A `research_platform` router receives the platform credential check under `/internal/research`. Keep platform-specific input and response models in the extension.

`content_export` enables raw content for administrators. `research_export` supplies a label and a projection for each consent-filtered record and its content fields. The gateway rechecks both permissions when a download link is used. A `public_stats` policy sets aggregation limits and projects both new and previously stored snapshots. A zero language sample size disables text sampling.

### Building the report panels

A trusted distribution can implement `ReportUI` from `apps/frontend/src/report-ui/contract.ts`. Supply `index.ts`, a `manifest.json` with `api` set to `1` and a boolean `publicStats`, and optional additive translation catalogs under `messages/`. Pass `--build-context report-ui=/path/to/module --build-arg REPORT_UI_API=1` to the frontend Docker build. Omitting both builds the empty registry.

Review these components as privileged administrator code. They are compiled into the console separately from the restricted Site UI. The gateway supplies only plain labels in `report_panels` on `/site-config`. A missing panel or missing runtime capability keeps the corresponding report out of the console. Deploy compatible gateway and console builds together.

## Cloud Agent access

Register one synchronous callback with
`serving.agent_access.register_agent_access_policy(policy)`. For an existing,
`active` user it gets a read-only `user_id` and `role` mapping and returns a
`list[str]` or `tuple[str, ...]`: `agent.use` to use the Agent, plus
`agent.admin` to administer it (valid only with `agent.use`). Anything else is
invalid. With no policy, every role is denied.

The standalone Agent reads `GET /internal/users/{user_id}/agent-access` with
the `GATEWAY_GRANT_DISPATCH_TOKEN` bearer token and gets only `user_id`,
`allowed` (true with `agent.use`) and `permissions`, ordered `agent.use`,
`agent.admin`; a denial is HTTP 200 with `allowed: false`. The policy runs per
request on an account up to 60 seconds stale if changed outside this process.

| Response | When |
|---|---|
| 403 `subject_unavailable` | Unknown or inactive account; the callback doesn't run |
| 503 `agent_access_unavailable` | The callback raised or returned an invalid result |
| 401 | Missing or wrong dispatch token |
| 404 | No dispatch token configured, so no internal endpoints |

## Quota reporting

The **Quotas** section of **Admin → Routing → Providers** and RouteWise's
quota-aware routing read usage from quota sources. The gateway has one of its
own, for OpenCode Go (Admin only, since it reports percentages); extensions
provide the rest, and one registered as `opencode_go` replaces it. Register one
per provider, backed by its usage API or your metering,
with
`serving.admin.provider_quotas.register_quota_fetcher(provider, display_name, fetch)`
(re-registering a provider needs `override=True`).

The gateway awaits `fetch(operational_store, services)`; RouteWise passes
`(None, None)`. The fetcher only queries usage, returns one
`ProviderQuotaResult` per configured key with `ProviderQuotaUsage` rows
(`label`, `used`, `limit`, `unit`, optional timezone-aware `reset_at`), and
turns its own failures into results instead of raising. A route's
`quota_source.provider`, `usage_label` and `unit` must match a result and row
exactly; the provider name is yours to choose.

For Admin, optional `display_label` and `display_unit` can clarify a
window or unit without changing those identifiers. They do not convert values.
Use `%` for a percentage measured out of 100.

- Report the account and window the quota pool shares; separate independent
  accounts.
- Never report a failed query as zero usage.
- RouteWise spends one request at a time, so report counts, not percentages.

A route's `quota.limit` only cross-checks the source's. A source is unready
until its first successful snapshot; a failed refresh keeps the last snapshot
plus requests counted since.

### Run a local quota source

The [example extension](../../distributions/example/quota_extension.py) reads
`/usage` from the bundled fake provider. Its in-memory daily counter resets on
restart or at UTC midnight, so it's only a demonstration. From the
repository root, after developer setup, start a quota provider and a slower,
priced fallback (prices are fictional):

```bash
uv run python distributions/example/fixtures/fake-openai-provider/server.py \
  --port 18353 --response-text ROUTED_TO_QUOTA --quota-limit 100
```

```bash
uv run python distributions/example/fixtures/fake-openai-provider/server.py \
  --port 18352 --response-text ROUTED_TO_FALLBACK --ttft-delay-ms 400
```

Start the gateway with the opt-in
[quota registry](../../config/examples/models.routewise.quota.json). These
settings disable `.env` loading and user authentication and use a public admin
token and JWT secret: keep them on loopback, never in a real deployment.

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

Check what the console shows, then send a few requests after the first
five-second probe and snapshot cycle:

```bash
curl http://127.0.0.1:18080/admin/provider-quotas \
  -H "Authorization: Bearer ${DEMO_ADMIN_TOKEN}"
```

```bash
curl http://127.0.0.1:18080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"quota-demo","messages":[{"role":"user","content":"hi"}]}'
```

The response says which fixture answered: the fallback, until RouteWise has a
usage snapshot and evidence for the quota route's cost envelope. Chat requests,
probes included, use up the mock quota. To simulate exhaustion, restart the
quota fixture with `--quota-limit 100 --quota-used 100`; after the next
snapshot, requests fall back again.

To see the card, configure the same extension and registry on a local
full-stack demo backend ([Quickstart](../operator/router-tutorial.md)) and open
**Routing → Providers**, where **Quotas** is below the keys. Inside Compose,
`127.0.0.1` is the backend container, not the host.

For a real integration, copy the extension, query a source you're authorized
to use, keep the result contract, time out every request, and keep credentials
out of responses and logs.
