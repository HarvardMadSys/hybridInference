# Configuration

You configure almost everything in Admin, and the gateway stores it in
PostgreSQL. It reads no model, routing, alert, distribution or branding YAML at
runtime.

## Where configuration lives

| Configuration | Where to change it |
|---|---|
| Model catalog (`MODEL_CATALOG`) | **Admin → Routing → Models** |
| Other application documents and settings (`app_config`) | **Admin → Settings** |
| Providers, credentials, live routes and overrides | **Admin → Routing** (operational store) |
| [Experiments](experiments.md) and the three settings they share | **Admin → Experiments** |
| Database connection, host ports and container networking | Compose defaults or deployment overrides (see `.env.example`) |
| Persistent lifecycle options | `.ops.env`, copied from `.ops.env.example` |

A fresh database has no provider or model, and adding a provider key doesn't
install example models. The local tutorial (`make up DISTRIBUTION=example`) is
a separate fixture.

### Application documents

Six settings are validated JSON documents. They get the same conditional saves,
audit, security confirmation and backup as other settings:

| Setting | Contents | Edit in | Applies |
|---|---|---|---|
| `MODEL_CATALOG` | Model metadata, aliases, router parameters and base routes | **Admin → Routing → Models** | After a gateway restart |
| `ROUTING_POLICY` | Optional deployment routing policy | **Routing** tab | After a gateway restart |
| `ALERT_RULES` | Optional alert thresholds and rule switches | **Alerts** tab | After a gateway restart |
| `SITE_CONFIGURATION` | Public site identity and feature restrictions | **General** tab, as **Site & features** | On settings refresh |
| `SITE_BRANDING` | Public branding | **General** tab | On settings refresh |
| `SSO_PROVIDERS` | Identity providers for [single sign-on](sso.md) | **Sign-in & security** tab | On settings refresh |

The tabs are in **Admin → Settings**, with each document under **Advanced
settings**. `SITE_CONFIGURATION` and `ROUTING_POLICY` have forms that keep any
key they don't show. Other documents appear as one field per value, labelled
with its path (`models[0].route[0].base_url`); switch to **JSON** to add or
remove a key or list item.

An empty document means the built-in routing policy and alert thresholds,
neutral branding, no catalog models and no single sign-on. If a site document
stops validating, see
[Activating a manifest](distribution-customization.md#activating-a-manifest).

## How a gateway finds its config

Each setting takes the first value found:

1. the stored row in the database, even an empty one;
2. the environment variable;
3. the registered default.

On first boot, environment values seed missing rows. After that, editing the
environment doesn't change a stored row; reset the setting to follow the
environment again. Only the database connection stays in the environment.

An application document in the environment that doesn't validate isn't
imported: the log gives the reason, and the backend won't start without a valid
stored value.

## Model and routing documents in the database

When you upgrade from a release that read YAML files (`20261107.1` was the last):

- The upgrade migration copies `route_catalog` rows into `MODEL_CATALOG` and
  `ROUTING_POLICY`, unless an administrator has already saved them, and moves
  embedded credentials into secret settings (`CATALOG_SECRET_*`). An invalid
  model is skipped, and a catalog that's invalid as a whole
  registers no model; Admin and the log say why.
- Migration `0042_drop_legacy_objects` drops the legacy rows. After it runs,
  you can't roll back to a release that read them.
- Site identity, branding and alert rules in files aren't imported. Until you
  store them, the gateway runs with a neutral site and built-in alert
  thresholds, so signup or RAG that the old manifest turned off is on. Store
  them before you open the release to users, in **Admin → Settings** or with
  `python -m serving.config.manage document <kind> <file>` (`distribution`,
  `branding` or `alerts`) in a one-off container of the new gateway image.

## The model registry

Add a model with **Admin → Routing → Create model**, which sets pricing,
limits, modalities, tool support, the router and a first verified route. New
models are visible to administrators only. For aliases and other metadata, edit
`MODEL_CATALOG` ([Adding a model](adding-models.md) is the field reference):

```json
{
  "models": [{
    "id": "team-chat",
    "name": "Team chat",
    "provider": "openai_compat",
    "base_url": "https://provider.example/v1",
    "api_key": "${TEAM_PROVIDER_KEY}",
    "context_length": 8192,
    "max_output_length": 4096,
    "route": [{"kind": "openai_compat", "weight": 1}]
  }]
}
```

Add `TEAM_PROVIDER_KEY` as a secret setting first. Documents refuse inline
credentials, so an ordinary backup doesn't contain them. A value is a
credential if its key contains the word `api_key`, `token`, `password`,
`secret`, `authorization` or `headers`, or ends in the word `cookie` or
`cookies` (`session_cookies`, but not `session_cookie_url`). Only a whole
`${NAME}` counts as a reference, not `${NAME:-default}`. `SITE_CONFIGURATION`
takes no references and refuses credential keys, except cookie-named ones.

### Moving an inline cookie into a secret

A document saved before cookies counted as credentials may still contain one.
It keeps working, but Admin shows `(withheld: ...)`, backups and audit withhold
the document, nothing stores the cookie again, and each start logs where it is.
Until you move it, Admin refuses (`409`) changes that rewrite the catalog, such
as removing a model or deleting a provider. To move it:

1. Sign that session out at the vendor and sign in again: backups and audit
   entries from before the upgrade still contain the old cookie.
2. Add the new cookie as a secret setting, such as `CHAT_SESSION_COOKIE` (a
   name containing `COOKIE`, `KEY` or `TOKEN` makes a setting secret).
3. Write `${CHAT_SESSION_COOKIE}` in the old cookie's place.

## The routing file

There is no routing file any more. Deployment-wide policy is the optional
`ROUTING_POLICY` document; each model's `router` and `router_params` stay in
the catalog. The **Routing** tab edits the policy as a form (leave a field
empty for the default), and changes apply after a restart:

| Field | Key | What it sets |
|---|---|---|
| **Router** | `default_router` | The router for models that don't set one; Fixed by default |
| **Local share** | `routing_parameter.local_fraction` | The split between **Local deployments** and **Remote deployments** |
| **Health checks** | `health_check`, `timeout` | Health checks of the local deployments |

## Settings that currently have no effect

| Setting | Status |
|---|---|
| `DISTRIBUTION_CONFIG_PATH`, `DISTRIBUTION_CONFIG_MODE`, `MODELS_CONFIG_PATH`, `MODELS_CONFIG`, `ROUTING_CONFIG_PATH`, `ROUTING_CONFIG`, `ALERTS_CONFIG_PATH` | Left from the YAML releases; warned at startup. Remove them and their files |
| `BATCH_EXPANSION_ENABLED` | Warned at startup. Every batch kind is available while `BATCH_ENABLED` is on |
| `SIGNUP_DEFAULT_DAILY_QUOTA_USD` | Warned at startup. A new key takes its role's daily quota, `user_daily_quota_<role>` |
| `routing_parameter.local_fraction` | Applies once at startup, and only without a database; otherwise weights come from Admin Routing |
| `health_check` | Logged and shown on `GET /routing`; never changes routing |
| `site.terms_document`, `site.privacy_document` | Legal text comes from the console or a [Site UI module](../developer/site-ui-modules.md) |
| `AGENT_*` beyond `.env.example` | The standalone cloud agent owns its settings |

## Runtime configuration from the admin console

The model catalog is the baseline; runtime models, routes, overrides, weights
and availability apply on top of it without editing it.

- Provider, key and route changes reach every gateway process within about ten
  seconds. **Applied in each gateway process** (**Admin → Routing → Models**)
  shows how many reporting processes applied the current revision. Expand
  **Missing heartbeats** to inspect the last reports from other processes.
  They may still serve requests. Check your deployment's process list before
  assuming the change reached every process.
  Changes marked **Restart required** need a restart.
- A process that can't apply a model's change keeps its old routes, shows the
  model as not applied and retries. A route whose host doesn't resolve holds
  back only itself, keeps its previous target, and is retried about once a
  minute.
- A route edit keeps the model's RouteWise state unless it changes the
  strategy.
- A disabled key is out of service everywhere. Before deleting a key, repoint
  the routes that pin it: a restarted process drops them.

### Routing tab

| Part | What you do there |
|---|---|
| **Routes** | Create models, verify routes, edit targets and capabilities, adjust weights, disable or remove routes, [manage Nimbus](routing.md#managing-nimbus-in-admin) |
| **Models** | Edit the catalog and its overrides: required role, and whether the model counts toward the per-user concurrency limit |
| **Providers** | Set up providers |
| **Performance** | Latency, errors, cache hits and throughput per model and provider |

What a route accepts (context length, max output, image input, tool calling) is
edited per route on **Routes** and applies at once. The catalog's
`context_length`, `max_output_length`, `input_modalities` and `supports_tools`
are only the defaults that **Restore defaults** returns to; change those in the
model's **Advanced** JSON, followed by a restart. Resetting a route's override
returns it to the catalog baseline (source `yaml`, `yaml_weight` in the API).

#### Changes that ask you to confirm

Admin asks for a code, your password or a new single sign-on before:

- saving a route whose base URL would send the provider's stored keys to a
  host, port or scheme none of its routes uses;
- creating a model visible to more than admins, which includes any model whose
  id `API_KEY_AUTHORIZATION_RESERVED_MODELS` reserves for an application (see
  [Reserve models for an application](api-key-authorization.md#reserve-models-for-an-application));
- deleting a catalog model's last route, which removes the model and its
  required role from the catalog;
- adding a custom provider, or deleting a built-in one;
- starting an experiment or running more of it.

See also [Routing](routing.md#api-endpoints).

#### Required roles

A required role set on **Models** is stored by model id and can outlive the
model. A new model gets exactly the role you give it: a role left by an earlier
model with the same id is dropped, or the create is refused while the catalog
still lists that id. A role that opened a catalog model wider than its catalog
entry is dropped once the model leaves the catalog.

#### Reasoning effort

**Reasoning effort levels** shows the route's client choices and their source,
**Advanced mapping** changes what each level sends upstream, and **Use default
effort settings** clears only the effort override. In the API, omitting
`reasoning_effort_map` keeps the override and `null` clears it. See
[Mapping reasoning-effort levels on a route](adding-models.md#mapping-reasoning-effort-levels-on-a-route).

#### Providers and Performance

**Admin → Routing → Providers** adds, verifies, edits and deletes providers,
and connects GPU servers (see
[Connect a GPU server](add-local-model.md#connect-a-gpu-server)). Credentials
are write-only.

| Section | What it does |
|---|---|
| **Keys** | Adds, verifies, disables and removes keys, reserves one for a user tier, and shows upstream concurrency per key |
| **Quotas** | Each key's use of its plan's limits, read when you open or refresh the page. OpenCode Go works out of the box; other providers need a quota extension |
| **Availability** | Takes a provider out of routing for every model, and back |

Custom providers can't use reserved names (built-in adapter kinds,
catalog-owned providers, and providers with environment keys such as
`deepseek` for `DEEPSEEK_API_KEY`), so they can't receive the gateway's keys.
One added under such a name before the rule keeps loading with a startup
warning; re-add it under another name, move its routes and delete it.

Deleting a built-in provider removes its routes from the model catalog, along
with any model left without a catalog route and that model's stored settings. The
delete is refused with 409 while such a model has a route on another provider or
a Nimbus engine.

##### Renaming a provider and changing its Base URL

- A built-in provider (declared by the catalog or gateway, or used only by
  routes added in **Routing**) can be renamed without a restart; the name goes
  into configuration backups, and setting the original name removes it. Its
  routes keep their own Base URLs.
- A custom provider's name and Base URL are edited together, and Admin probes a
  new Base URL before saving.
- A Base URL may point at private and loopback hosts, so self-hosted vLLM,
  SGLang or Ollama work. Cloud metadata addresses are always refused. A failed
  probe shows the upstream's message only if it's in OpenAI error format.
- A Base URL can't contain `?` or `#`, since the appended path would land in
  the query or fragment. The catalog isn't checked: such a catalog route, or
  one saved before the rule, loads but misses the API path until you fix its
  Base URL on **Routes**.

##### Providers without a key

A custom provider's key is optional. Without one, it sends no `Authorization`
header and Admin shows **No key**. Once it has a key under **Keys**, deleting
or disabling its keys stops its routes.

##### Redirects and private networks

The gateway doesn't follow upstream redirects, which would send the provider
key elsewhere. A redirected request fails with `502`; set the Base URL to the
target.

`ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0` (**Admin → Settings → Network**)
keeps Admin off the gateway's own network: Base URLs saved or probed in Admin,
the model queue status address and single sign-on providers (see
[Where the gateway connects](sso.md#where-the-gateway-connects)) must resolve
to public addresses at save time and on every connection. It doesn't affect
traffic through saved routes, which keep serving. With it off:

- restoring a deleted route is refused if its saved Base URL is private or
  doesn't resolve, unless it keeps the catalog provider and Base URL;
- a configuration restore applies that rule to each route it adds, brings back
  or retargets, and asks you to confirm each retargeted route;
- re-enabling a disabled route checks nothing.

Routes refuse only cloud metadata addresses, so also restrict the gateway's
egress at the network layer.

### Experiments tab

**Admin → Experiments** replays a sampled share of a model's requests in shadow
with one part of the gateway changed. **Experiments** has the kill switch, the
two shared limits and the experiments; **Results** compares each experiment's
arms. See [Experiments](experiments.md#the-experiments-tab).

### Settings tab

**Admin → Settings** opens on **Overview**, which shows the state of the site
address, email, sign-up, API access and alerts. The other tabs:

| Heading | Tabs |
|---|---|
| **Access** | Sign-up, Sign-in & security, Usage limits |
| **Inference** | Providers, Routing, Batches |
| **Monitoring** | Alerts, Logging & privacy, Analytics |
| **Deployment** | General, Email, Network, Integrations, Backup & restore |

Tabs with nothing to set are hidden, and tuning settings sit under **Advanced
settings**. Search finds a setting by its label or variable.

#### Opening the Playground

`playground_min_role` (**Admin → Settings → Sign-in & security**) is the lowest
role that may use the Playground, **Chat** in the console: `internal` by
default. Set it to `free` for every active account, or to `pro`. It applies in
every process within about ten seconds, and a console page already open offers
**Chat** once it's reloaded.

An account it lets in calls the models its role may already call, within its own
quota and concurrency limit, and needs no API key. It can't pin a route, isn't
told which endpoint answered, and has no MCP tools: the gateway calls MCP servers
from its own address, for internal users only. To stop one account, suspend it
or set its daily quota to 0; revoking its API keys doesn't close the Playground.

A Playground request's `api_logs` row has `"playground": true` in its metadata
and no API key. `log_rejected_requests` doesn't cover the Playground: a request
refused for its quota or concurrency limit leaves no row.

## Settings stored in the database

### Confirming a security-relevant change

Admin asks you to confirm before it saves a secret, an application document, a
sign-up setting or abuse limit, or a switch that controls sign-in, API key
requirements, logging or spending. Confirm with your authenticator code if you
have one, otherwise your password; a single sign-on account signs in again,
which covers one change for five minutes. `ADMIN_TOKEN` can't confirm. A save
that needs two confirmations sends nothing, so save such changes one at a time.

Saves are conditional: if someone saved after you started editing, your save
is refused and the tab reloads, keeping your unsaved changes.

### Backup and restore

**Backup** exports every application document, setting, provider, runtime route
and override, without secrets; **Backup with secrets** includes them after
another confirmation. Restore previews security-relevant changes and applies
the bundle in one transaction. Secrets missing from the bundle keep their
values. Other stored settings missing from it are removed, except application
documents and `CATALOG_SECRET_*` credentials, which you reset yourself. The
[ledger currency](accounting.md) belongs to the database: the bundle names it,
and a restore never changes it.

This isn't a database backup. It leaves out accounts, sessions, request history
and [user tags](user-tags.md) with their limits; for those, run
`make backup BACKUP=/private/path/gateway.dump` and check it with
`make restore-check BACKUP=/private/path/gateway.dump`; see
[Database](database.md#backup).

### When a change applies

Ordinary settings apply within about ten seconds. The model catalog, routing
policy, alert rules and catalog route credentials need a gateway restart,
which interrupts requests in flight, streams included.

### Settings that apply without a restart

A live group is a set of settings that every process applies together once an
operator activates it. The only one is `alerts.runtime`:

| Settings | What they choose |
|---|---|
| `SLACK_ALERTS_WEBHOOK_URL`, `SLACK_WEBHOOK_URL`, `WECOM_ALERTS_WEBHOOK_URL` | The one channel alerts go to |
| `FAILED_REQUEST_ALERT_THRESHOLD`, `FAILED_REQUEST_ALERT_WINDOW_MINUTES`, `FAILED_REQUEST_ALERT_COOLDOWN_MINUTES`, `FAILED_REQUEST_ALERT_RATE`, `FAILED_REQUEST_ALERT_RATE_MIN_COUNT` | When the failed-request alert pages |

Once active, saves reach every process within about ten seconds. A process
that sees two channels or an out-of-range value keeps its old values and
reports the group invalid, so switch from Slack to WeCom in a single save.
Clearing every webhook pauses alerting, and the failed-request alert needs
`SLACK_WEBHOOK_URL` or `WECOM_ALERTS_WEBHOOK_URL`. The Alerts tab shows which
processes have applied the revision (silent for a minute means unknown);
**Send test notification** checks delivery. `ALERTS_ENABLED` and `ALERT_RULES`
still need a restart.

#### Activating a live group

Until activated, the group's settings are marked **Restart required**. Activate
it once every gateway process runs a build that supports it:

1. Deploy the build everywhere, and check that each process registered:
   `python -m serving.config.manage live status`.
2. Preview the activation:
   `python -m serving.config.manage live preview alerts.runtime`.
   Values saved while a restart was pending apply as soon as you activate.
3. Activate with the version the preview printed and your number of gateway
   processes:
   `python -m serving.config.manage live activate alerts.runtime --expect <epoch>:<revision> --expect-instances <N>`.
   It refuses if the configuration changed, a process doesn't support the
   group, or the count differs.
4. Check `live status` until every process has applied the latest revision.

`live deactivate alerts.runtime --expect <epoch>:<revision>` turns it off;
processes keep their last values until restarted. After restoring a whole
database, run
`python -m serving.config.manage live reset-epoch --expect <epoch>:<revision>`
so every process registers again.

### Without the console

If you're locked out of the console, the recovery CLI uses the same database
and validation, and never prints secrets:

```bash
python -m serving.config.manage list
python -m serving.config.manage get SITE_NAME
python -m serving.config.manage set SITE_NAME "Team gateway"
python -m serving.config.manage document models /private/path/catalog.json
python -m serving.config.manage status
```

`document` imports a file once. Pass secrets to `set` with `--value-file -`
(standard input) or `--value-file PATH`, never as an argument, which shows in
the process list on the host and stays in shell history. One trailing newline
is dropped, and an empty value is refused. `docker exec` needs `-i`, not `-it`,
to pass a pipe:

```bash
read -rs VALUE
printf '%s' "$VALUE" | docker exec -i hybridinference-gateway \
  python -m serving.config.manage set API_KEY_SECRET --value-file -
```

On a terminal without a pipe, `set ... --value-file -` prompts without echoing.
A secret given as an argument is stored with a warning.

### Missing settings

When required configuration is missing, the console shows **Ask admin to
configure**, with links for administrators. The gateway never falls back to a
borrowed provider, model or key. A catalog route whose key or URL setting is
unset is skipped, with its model unless the route is `optional: true`, and the
log reports it.

## Running with your configuration

```bash
make up
make doctor
make smoke MODEL=team-chat
```

`make doctor` checks services, readiness, schema and missing configuration,
plus pending restarts if `ADMIN_ACCESS_TOKEN` is set. `make smoke MODEL=<id>`
also sends a real inference request, which uses quota; set `GATEWAY_API_KEY`
if the gateway needs one.

## Email and SMS delivery providers

`EMAIL_PROVIDER` defaults to `smtp` and `SMS_PROVIDER` to `none`. The built-in
mail transports are `smtp` and `cloudflare`; others come from
[extension modules](#extension-providers). Choosing a provider that isn't
loaded is an error: delivery never falls back to another. Set up mail in
**Admin → Settings → Email**, then use **Send test email**. Failed sends show
the reason in the console, and broadcasts record it per recipient.

Cancelling a broadcast that is already sending stops it before its next batch;
mail already sent stays sent. If the gateway is killed during a broadcast, the
broadcast stays `sending` and nothing resumes it: cancel it under **Send
History**. Recipients still marked `pending` were not reached, except that up to
50 of them, the batch being sent, may have got the mail. A new broadcast goes to
everyone its roles and statuses select; it can't be limited to those pending.

Open a broadcast under **Send History** to see why deliveries failed. Once it
has ended, **Retry failed** sends it again to the failed recipients only, now or
at a chosen time. It never mails those marked `sent` or `pending`, and leaves out
addresses the provider reported as undeliverable and accounts deleted or
suspended since. A delivery that timed out counts as failed but may have arrived,
so a retry can send a second copy. Nothing is retried automatically. If the
gateway is killed during a retry, the recipients it had not recorded stay
`pending`, and can't be retried.

`SMS_AUTH_ENABLED` turns on sign-up, sign-in and binding with a mobile number
once an SMS provider is configured. A bound number signs in with a code alone,
so binding or removing one needs the password (or a fresh identity-provider
sign-in) and notifies the verified email. Removing it signs out other sessions,
and isn't allowed if it's the account's only way in. Administrators can remove
numbers in **Admin → Users**.

Before you turn it on:

1. Set up the captcha, a Cloudflare Turnstile widget: first its site key, as
   `signup.turnstile_site_key` in
   [`SITE_BRANDING`](distribution-customization.md#runtime-branding), then its
   secret key, as `TURNSTILE_SECRET_KEY`. Every request for a code then needs a
   solved captcha, and so does sign-up by email. With the secret key alone, the
   console shows no captcha and the gateway refuses those requests.
2. Set `SMS_ALLOWED_PREFIXES` to the country codes you accept numbers from,
   such as `+86`.

### SMTP

The backend verifies the server's certificate before sending the password.
Port 465 uses TLS from the start; any other `SMTP_PORT` must offer STARTTLS.
The certificate must match `SMTP_HOST` and chain to a trusted authority. For a
private authority, point `SSL_CERT_FILE` at a bundle containing it and the
system authorities.

### Cloudflare Email Sending

1. In the Cloudflare dashboard, onboard the sending domain under **Email
   Service > Email Sending**.
2. Create an API token with the **Email Sending: Edit** permission on that
   account.
3. Set `EMAIL_PROVIDER=cloudflare`, `CLOUDFLARE_ACCOUNT_ID` to the account's
   Account ID (32 hexadecimal digits) and `CLOUDFLARE_EMAIL_API_TOKEN` to the
   token.
4. Set `SMTP_FROM_EMAIL` to an address on that domain. `SMTP_FROM_EMAIL` and
   `SMTP_FROM_NAME` are the sender for both built-in transports.

The token can send from every domain on the account, so keep it secret. Both
values are read on every send. A send succeeds once Cloudflare reports it
delivered or queued; refusals, bounces and suppressed recipients fail with the
error code logged. Sends aren't retried, because a timeout can follow
acceptance. On the Workers Free plan, Cloudflare delivers only to verified
addresses. The `smtp` transport can also use Cloudflare:
`smtp.mx.cloudflare.net`, port 465, user `api_token`, the token as password.

### Extension providers

A trusted module in `BACKEND_EXTENSIONS` can add an email or SMS provider with
`register_email_provider` or `register_sms_provider` (`serving.utils.delivery`)
and its settings with `register_config_entries`
(`serving.config.app_config_registry`), read with `config_value()`.

### Tencent Cloud SES and SMS

Add `serving.integrations.tencent_cloud` to `BACKEND_EXTENSIONS` for
`EMAIL_PROVIDER=tencent_ses` and `SMS_PROVIDER=tencent`. Deployments that used
Tencent before it became optional must add it when they upgrade.

| For | Settings |
|---|---|
| Both | `TENCENT_CLOUD_SECRET_ID`, `TENCENT_CLOUD_SECRET_KEY`, and `TENCENT_CLOUD_TOKEN` for temporary credentials |
| Email | `TENCENT_SES_REGION`, `TENCENT_SES_FROM_EMAIL` (approved in that region), optional `TENCENT_SES_FROM_NAME` |
| Email templates | `TENCENT_SES_TEMPLATE_VERIFICATION` and `TENCENT_SES_TEMPLATE_PASSWORD_RESET` (required for account mail); `TENCENT_SES_TEMPLATE_APPROVAL`, `TENCENT_SES_TEMPLATE_REJECTION`, `TENCENT_SES_TEMPLATE_ADMIN_SIGNUP`, `TENCENT_SES_TEMPLATE_NOTICE` (unset disables) |
| SMS | `SMS_REGION`, `SMS_SDK_APP_ID`, `SMS_SIGN_NAME`, `SMS_TEMPLATE_ID` |

- Reference templates are in
  `apps/backend/serving/integrations/tencent_cloud/ses-templates/`. Replace the
  example domain before submitting them; links must match `FRONTEND_URL`.
- Template data is limited to 800 UTF-8 bytes, so long or HTML-only notices
  fail; use SMTP for those. Failed SES sends aren't retried or sent by SMTP.
- The verification template also carries the link for adding an address to an
  existing account (**Account Settings → Email Address**), so don't word it as
  a welcome.
- The SMS template takes the code, then its lifetime in minutes. It reaches
  mainland China numbers only: set `SMS_ALLOWED_PREFIXES=+86`, and
  `SMS_DEFAULT_COUNTRY_CODE=86` to accept numbers without a country code.
- Keep credentials, signatures and template IDs in deployment configuration,
  outside source control.
