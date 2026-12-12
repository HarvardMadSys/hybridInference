# Configuration

This page is your map of the gateway's configuration: where each setting
lives, how the gateway decides which value wins, and when a change takes effect.

You configure almost everything in Admin, under **Settings**, **Providers** and
**Routing**. The gateway stores that configuration in PostgreSQL. It reads no
model, routing, alert, distribution or branding YAML at runtime.

## Where configuration lives

| Configuration | Where to change it |
|---|---|
| Model catalog (`MODEL_CATALOG`) | **Admin → Routing → Models** |
| Other application documents and settings (`app_config`) | **Admin → Settings** |
| Providers, credentials, live routes and overrides | **Admin → Routing** (operational store) |
| [Experiments](experiments.md) and the three settings they share | **Admin → Experiments** |
| Database connection, host ports and container networking | `.env` and Compose; `.env.example` lists them |
| Persistent lifecycle options | `.ops.env`, copied from `.ops.env.example` |

A fresh database has no provider or model. The console stays available for
first-run setup and shows **Ask admin to configure** until the required
configuration exists. Users never see secret values or private configuration
paths. Adding a provider key doesn't install example models either; the local
tutorial (`make up DISTRIBUTION=example`) is a separate fixture you opt into.

### Application documents

Six settings hold JSON documents that the gateway validates. They get the same
conditional saves, audit, security confirmation and backup as every other
setting:

| Setting | Holds | Applies |
|---|---|---|
| `MODEL_CATALOG` | Model metadata, aliases, router parameters and base routes | After a backend restart |
| `ROUTING_POLICY` | Optional deployment routing policy | After a backend restart |
| `ALERT_RULES` | Optional alert thresholds and rule switches | After a backend restart |
| `SITE_CONFIGURATION` | Public site identity and feature restrictions | On settings refresh |
| `SITE_BRANDING` | Public branding | On settings refresh |
| `SSO_PROVIDERS` | Identity providers for [single sign-on](sso.md) | On settings refresh |

You edit `MODEL_CATALOG` in **Admin → Routing → Models**. Each of the rest is
in **Admin → Settings**, under the **Advanced settings** of the tab it
configures:

| Document | Tab |
|---|---|
| `ROUTING_POLICY` | **Routing** |
| `ALERT_RULES` | **Alerts** |
| `SSO_PROVIDERS` | **Sign-in & security** |
| `SITE_BRANDING` | **General** |

`SITE_CONFIGURATION` sits at the top of **General**, as **Site & features**. It's
a form with a switch for each feature, the site's identity and the ledger
currency, and it keeps every key it doesn't show. `ROUTING_POLICY` has a form
of its own too.

Admin shows any other document as one plain-string field per value, named by
its path, such as `models[0].route[0].base_url`. Numbers and `true`/`false`
keep their type, and a list of strings is one comma-separated field. To add or
remove a key or a list item, switch to **JSON**.

An empty document gives you the built-in routing policy and alert thresholds,
neutral branding, no catalog models and no single sign-on. Models you create
in Admin Routing still work. For a site document that stops validating, see
[Activating a manifest](distribution-customization.md#activating-a-manifest).

## How a gateway finds its config

For each setting, the gateway uses the first value it finds:

1. the stored row in the database, even when it's empty;
2. the environment variable;
3. the registered default.

At first boot, registered settings found in the environment seed their missing
rows. After that, editing the environment doesn't replace a stored row. To make
a setting follow the environment or the default again, reset it.

The database connection is the exception: it stays in the environment, because
the gateway needs it before it can read any settings.

If an application document in the environment doesn't validate, the gateway
doesn't import it. The log names the setting and the reason, and the backend
refuses to start unless a valid stored value takes its place.

## Model and routing documents in the database

Read this section if you're upgrading from a release that read YAML files.

The upgrade migration copies `route_catalog` rows into `MODEL_CATALOG` and
`ROUTING_POLICY`, unless an administrator has already saved those settings. It
also moves embedded credentials into secret settings (`CATALOG_SECRET_*`). A
catalog the previous release could run still registers. One it couldn't run
registers no model, and Admin and the log give the reason.

A later migration, `0042_drop_legacy_objects`, drops the legacy rows. After it
runs, you can no longer roll back to a release that read them.

Site identity, branding and alert rules kept in files aren't imported, and the
new release reads none of those files. Until you store those settings, it runs
with a neutral site and built-in alert thresholds. That means public signup or
RAG that the old manifest turned off is on, so store them before you open the
new release to users. You can do that in **Admin → Settings**, or before the
new release serves, with `python -m serving.config.manage document <kind>
<file>` in a one-off container of its backend image. `document` validates a
JSON document (`distribution`, `branding` or `alerts`) and stores it once.

## The model registry

To add a model, use **Admin → Routing → Create model**. It sets pricing,
limits, modalities, tool support, the router and a first verified route. A new
model starts out restricted to administrators. For aliases and other catalog
metadata, edit `MODEL_CATALOG`:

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

Add `TEAM_PROVIDER_KEY` as a secret setting first. Documents refuse embedded
credentials and take `${NAME}` references instead, so an ordinary backup holds
the catalog without the secrets. [Adding a model](adding-models.md) is the
field reference.

The gateway decides whether a value is a credential by the key it sits under.
It's a credential if the key:

- has `api_key`, `token`, `password`, `secret`, `authorization` or `headers`
  among its words, or
- has `cookie` or `cookies` as its last word, such as `session_cookies` but not
  `session_cookie_url`.

Only a whole `${NAME}` is a reference: `${NAME:-default}` counts as a value
typed inline. `SITE_CONFIGURATION` takes no reference at all and refuses a
value under such a key. The one exception is a key named like a cookie, which
it accepts as it always has.

### Moving an inline cookie into a secret

A document saved before cookies counted as credentials may still hold one
inline. It keeps working, and each start logs where each such cookie is, never
its value. Meanwhile the gateway keeps it out of sight:

- Admin shows `(withheld: ...)` in its place;
- backups and the audit log withhold the document as they withhold a secret;
- no save, restore or import from the environment stores it again.

Until the cookie moves, Admin also refuses (`409`) the changes that rewrite the
catalog for you, such as removing a model or deleting a provider. To move it:

1. Sign that session out at the vendor and sign in again. Admin never shows the
   old cookie, but backups and audit entries made before the upgrade still hold
   it.
2. Add the new cookie as a secret setting, such as `CHAT_SESSION_COOKIE`.
3. Write `${CHAT_SESSION_COOKIE}` in the old cookie's place.

A setting whose name contains `COOKIE` is secret by its name, just as one
containing `KEY` or `TOKEN` is.

## The routing file

There's no runtime routing file. For a deployment-wide policy, set the optional
`ROUTING_POLICY` document. Each model's `router` and `router_params` stay in the
catalog, and you make runtime strategy changes in Admin Routing.

Admin shows `ROUTING_POLICY` as one card, each value under a readable name with
its key beside it. Leave a field empty to leave its key out and use the
default:

| Field | Key | What it sets |
|---|---|---|
| **Router** | `default_router` | The router for models that name none; Fixed by default |
| **Local share** | `routing_parameter.local_fraction` | The split between **Local deployments** and **Remote deployments** |
| **Health checks** | `health_check`, `timeout` | Health checks of the local deployments |

The card keeps any key it doesn't edit, and switches to JSON for a policy it
can't show exactly. Every change applies after a backend restart.

## Settings that currently have no effect

The backend warns at startup about each of these that is still set:

- `DISTRIBUTION_CONFIG_PATH`, `DISTRIBUTION_CONFIG_MODE`, `MODELS_CONFIG_PATH`,
  `MODELS_CONFIG`, `ROUTING_CONFIG_PATH`, `ROUTING_CONFIG` and
  `ALERTS_CONFIG_PATH`, which named the configuration files of the releases
  that read YAML. Remove them, and the files.
- `BATCH_EXPANSION_ENABLED`. Every batch kind is available whenever
  `BATCH_ENABLED` is on.

These do less than their names suggest, and the backend doesn't warn about
them:

- `routing_parameter.local_fraction` in `ROUTING_POLICY`. The local/remote
  split applies once, at startup, and only on a gateway without a database;
  with one, route weights come from Admin Routing.
- `health_check` in `ROUTING_POLICY`. A health check is logged and shown on
  `GET /routing`, but never changes where a request goes.
- `site.terms_document` and `site.privacy_document` in `SITE_CONFIGURATION`.
  The legal text comes from the console or a [Site UI module](../developer/site-ui-modules.md).
- `AGENT_*` variables other than those in `.env.example`. The standalone cloud
  agent owns its settings.

## Runtime configuration from the admin console

Changes to providers, keys and ordinary routes go into the operational store,
and every backend process applies them, normally within ten seconds. To check,
look at **Applied in each backend process** in **Admin → Routing → Models**. A
stale process never counts as updated, so compare the registered processes with
your own list of them. Catalog changes marked **Restart required** still need a
backend restart.

If a process can't apply one model's change, it keeps serving that model's old
routes, lists it as not applied and retries.

A route whose host doesn't resolve yet holds back only itself. The rest of the
change applies, and that route keeps serving whatever it served before, if
anything; in a process that has just started, a catalog route serves its
catalog target. The process lists the model as not applied, tries the route
again at most about once a minute, and keeps its saved row.

A route edit keeps the model's RouteWise router, and what it has learned,
unless the edit changes the strategy.

A disabled key is out of service in every process, and Admin won't let you pick
it for a new or edited route. Before you delete a key, repoint the routes that
pin it: a restarted process drops a route whose key is gone.

### Routing tab

The Routing tab has four parts:

| Part | What you do there |
|---|---|
| **Routes** | Create models, verify routes, edit their targets and capabilities, adjust weights, and disable or remove routes |
| **Models** | Edit the model catalog and the overrides on top of it: each model's required role, and whether it counts toward the per-user concurrency limit |
| **Providers** | Set up the providers the routes send to; described below |
| **Performance** | See how the providers perform; described below |

Resetting a route's override returns it to the catalog baseline, which the API
labels source `yaml` (`yaml_weight`).

You edit what a route accepts (its context length, max output, image input and
tool calling) only on **Routes**, route by route, and the change applies without
a restart. A model's card on **Models** links to the model's routes instead of
offering these fields. The catalog's `context_length`, `max_output_length`,
`input_modalities` and `supports_tools` are still the defaults a catalog route
starts from and goes back to on **Restore defaults**. Edit them in the card's
**Advanced** JSON; that change applies after a restart.

#### Changes that ask you to confirm

Some changes could expose keys or open a model to more people, so Admin asks you
to confirm first, with a code, your password or a new single sign-on, as for the
other guarded changes:

- saving a route whose base URL would send the provider's stored keys to a
  host, port or scheme that none of its routes uses;
- creating a model whose visibility is wider than admins only;
- deleting a catalog model's last route, which takes the model out of the model
  catalog along with its required role.

A model whose id `API_KEY_AUTHORIZATION_RESERVED_MODELS` reserves for an
application counts as wider than admins only, whatever its role, because every
user of the application reaches it (see [Reserve models for an
application](api-key-authorization.md#reserve-models-for-an-application)). See
also [Routing](routing.md#api-endpoints).

#### Required roles

A required role set on **Models** is kept by the model's id, so it can outlive
the model. A model you create is open to exactly the role you give it. If an
earlier model with the same id left a role behind, the gateway drops that role;
while the model catalog still lists the id, it refuses the new model instead. A
model removed from the catalog loses a role set there that opened it to more
accounts than its catalog entry did, once the processes serving it drop it.

#### Reasoning effort

The **Reasoning effort levels** summary shows the route's client choices and
where they come from. **Advanced mapping** changes what each public level sends
upstream. **Use default effort settings** clears the effort override and keeps
your other capability changes. In the API, leaving out `reasoning_effort_map`
keeps the override and `null` clears it. See
[Mapping reasoning-effort levels on a route](adding-models.md#mapping-reasoning-effort-levels-on-a-route).

#### Providers and Performance

**Admin → Routing → Providers** lists the providers. There you add, verify,
edit or delete one, or connect a GPU server and serve its models (see
[Connect a GPU server](add-local-model.md#connect-a-gpu-server)). Below the
list are three sections:

| Section | What it does |
|---|---|
| **Keys** | Adds, verifies, disables and removes keys, reserves one for a user tier, and lists the upstream concurrency of every key in use |
| **Quotas** | Shows each key's use of its plan's limits, where a quota extension reports them |
| **Availability** | Takes a provider out of routing for every model, and puts it back |

**Admin → Routing → Performance** shows each model's providers' latency,
errors, cache hits and throughput.

Credentials are write-only: once saved, they're never shown again.

Some provider names are reserved, so that a new custom provider can't be handed
the gateway's own keys: built-in adapter kinds, catalog-owned provider names,
and the names of providers whose keys come from the environment (`deepseek`,
which `DEEPSEEK_API_KEY` serves, for example). Admin tells you when it refuses
a name for this reason. A custom provider added under such a name before it was
reserved keeps loading, and the gateway names it in a warning at start. Add it
again under another name, move its routes and delete it.

Two provider changes ask you to confirm first, with a code, your password or a
new single sign-on:

- adding a custom provider, because its Base URL then receives the requests
  routed to it and any key stored for it;
- deleting a built-in provider, because that takes its routes out of the model
  catalog.

##### Renaming a provider and changing its Base URL

A built-in provider is one the catalog or the gateway declares, or one that only
routes added in **Routing** use. Editing one renames it in every Admin view, and
every backend process shows the new name at once, without a restart. The name
is stored with the runtime settings, so a configuration backup carries it.
Setting the original name again removes the stored one. Each of a built-in
provider's routes keeps its own Base URL, which you change on that route in
**Routing**.

A custom provider's name and Base URL are edited together. Before saving a new
Base URL, Admin probes it with a probe model and, if the server takes one, a key
that isn't stored.

A provider's Base URL may name any host, private and loopback addresses
included, so you can add a self-hosted engine (vLLM, SGLang, Ollama). Cloud
instance metadata addresses are always refused, however they're spelled. When
a probe fails, Admin shows the upstream's error message only if it's in the
OpenAI error format.

A Base URL can't contain a `?` or `#`, even with nothing after it, because the
path the gateway appends would end up in the query or fragment. Admin checks
this when you add, edit or verify a provider (**Connect GPU server** included),
and when you create a model or add, edit or verify a route. The model catalog
isn't checked: a route it declares with a `?` or `#` keeps loading, and so does
a route saved before this rule, but requests through either miss the API path.
To fix such a route, remove the `?` or `#` from its Base URL on **Routes**.

##### Providers without a key

A custom provider's API key is optional, for a server that takes none. A
provider added without a key sends no `Authorization` header, and Admin shows
**No key** for it and its routes. That lasts only until you give it a key under
**Keys**. From then on it needs a key like any other, and deleting or disabling
its keys stops its routes.

##### Redirects and private networks

The gateway doesn't follow redirects from an upstream, since following one would
send the request, and the provider key with it, wherever the upstream pointed.
Verification reports a redirect. A request that an upstream answers with a
redirect fails with `502`, as on any other upstream error. Set the Base URL to
the address the redirect names.

To keep Admin off the gateway's own network, set
`ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0` (**Admin → Settings → Network**).
Base URLs saved or probed in Admin, and the model queue status address, must
then resolve to public addresses, both when they're saved and at every
connection Admin opens to them (a probe or a queue status request). So must a
single sign-on provider, at every connection: see
[Where the gateway connects](sso.md#where-the-gateway-connects).

The switch doesn't stop requests sent through routes. Those are refused only
for a cloud metadata address, and routes saved earlier keep serving: every
backend process builds them from their saved rows, at start and when it
applies a change, whatever the switch says. With the switch off:

- Restoring a deleted route is refused when the edit saved for it has a Base
  URL on a private address, or on a host that doesn't resolve, unless the edit
  keeps the route's catalog provider and Base URL.
- A configuration restore follows the same rule for each route it adds, brings
  back, or moves off the provider or Base URL of its saved row. A route that
  keeps its saved row's provider and Base URL, and that the restore doesn't
  bring back, isn't checked; nor is one given its catalog route's provider and
  Base URL, even on a private address, whatever else the restore changes in it.
  The restore lists each route whose target it changes, for you to confirm with
  a code, your password or a new single sign-on.
- Re-enabling a disabled route builds nothing, so nothing is checked: the route
  serves its saved edit again, even on a private address, as other saved routes
  do after a restart.

A cloud metadata address is refused for every route, saved or new. So restrict
the gateway's egress at the network layer as well.

### Experiments tab

**Admin → Experiments** holds the experiments. An experiment runs a sampled
share of a model's requests again in shadow, with one part of the gateway
changed, so you can compare it with production. The **Experiments** view has
the kill switch, the two limits every experiment shares, and the experiments
themselves. **Results** compares each experiment's two arms and lists its
samples. Starting an experiment, or running more, asks you to confirm with a
code, your password or a new single sign-on, as for the other guarded changes.
See [Experiments](experiments.md#the-experiments-tab).

### Settings tab

**Admin → Settings** opens on **Overview**, which shows how the site address,
email, sign-up, API access and alerts stand, each with a link to the tab that
changes it. After it comes one tab per topic, under four headings:

| Heading | Tabs |
|---|---|
| **Access** | Sign-up, Sign-in & security, Usage limits |
| **Inference** | Providers, Routing, Batches |
| **Monitoring** | Alerts, Logging & privacy, Analytics |
| **Deployment** | General, Email, Network, Integrations, Backup & restore |

A tab with nothing to set on your gateway isn't listed. Each tab keeps its
tuning settings under **Advanced settings**. A built-in setting is shown under a
plain name with its variable beside it, and the search finds it by either. Each
setting shows whether it's required and whether it needs a restart.

### How the two layers combine

Think of the model catalog as the baseline. Stored runtime models, routes,
overrides, weights and availability apply on top of it, and changing them never
edits the catalog.

## Settings stored in the database

### Confirming a security-relevant change

Some changes are security-relevant, so Admin asks you to confirm who you are
before it saves them:

- a secret;
- an application document;
- a sign-up setting or abuse limit;
- a switch that decides who may sign in, whether inference needs a key, what is
  logged or what an account may spend.

You confirm with an authenticator code if your account has one, otherwise with
your password. An account that signs in only through single sign-on signs in
there again, which confirms one change within five minutes. `ADMIN_TOKEN` can't
confirm. A save that would need two confirmations sends nothing, so save such
changes one at a time.

Saves are conditional. If someone else saved after you started editing, yours
is refused and the tab reloads the latest values, keeping your unsaved changes.

### Backup and restore

**Backup** exports every application document, setting, provider, runtime route
and override, without secret values. **Backup with secrets** includes them,
after you confirm again.

Restore previews the security-relevant changes and applies the bundle in one
transaction. A secret the bundle leaves out keeps its value. A restore removes
stored settings the bundle doesn't name, except the application documents and
the `CATALOG_SECRET_*` credentials; reset those yourself.

This bundle isn't a database backup. To back up accounts, sessions and request
history too, run `make backup BACKUP=/private/path/gateway.dump` and check it
with `make restore-check BACKUP=/private/path/gateway.dump`; see
[Database](database.md#backup).

### When a change applies

Ordinary settings apply within about ten seconds. The model catalog, routing
policy, alert rules and credentials used by catalog routes apply after a
backend restart, and Admin marks them so. Plan restarts with care: a restart
interrupts requests in flight, streams included.

### Settings that apply without a restart

A live group is a set of settings that every backend process applies together,
without a restart, once an operator has activated it. There's one group so far,
`alerts.runtime`, which holds the alert channel and the failed-request alert:

| Settings | What they choose |
|---|---|
| `SLACK_ALERTS_WEBHOOK_URL`, `SLACK_WEBHOOK_URL`, `WECOM_ALERTS_WEBHOOK_URL` | The one channel alerts go to |
| `FAILED_REQUEST_ALERT_THRESHOLD`, `FAILED_REQUEST_ALERT_WINDOW_MINUTES`, `FAILED_REQUEST_ALERT_COOLDOWN_MINUTES`, `FAILED_REQUEST_ALERT_RATE`, `FAILED_REQUEST_ALERT_RATE_MIN_COUNT` | When the failed-request alert pages |

Once the group is active, a save reaches every process within about ten
seconds. If a process finds two conflicting channels or a value out of range,
it keeps its current values and reports the group invalid. So to move from
Slack to WeCom, clear the Slack webhooks and set the WeCom one in the same save.
Clearing every webhook pauses alerting. The failed-request alert runs only while
`SLACK_WEBHOOK_URL` or `WECOM_ALERTS_WEBHOOK_URL` is set.

The Alerts category shows, for each registered process, whether it has applied
the saved revision. A process that has been silent for over a minute counts as
unknown. **Applied** doesn't mean a message got through; use **Send test
notification** to check that. `ALERTS_ENABLED` and `ALERT_RULES` still apply
only after a restart.

#### Activating a live group

A group stays inactive, with its settings marked **Restart required**, until
an operator activates it. Activate it once every backend process runs a build
that supports it:

1. Deploy the build everywhere, and check that each process registered:
   `python -m serving.config.manage live status`.
2. Preview the activation:
   `python -m serving.config.manage live preview alerts.runtime`.
   Values saved while a restart was pending apply as soon as you activate.
3. Activate with the version the preview printed and your number of backend
   processes:
   `python -m serving.config.manage live activate alerts.runtime --expect <epoch>:<revision> --expect-instances <N>`.
   It refuses if the configuration changed since the preview, a process
   doesn't support the group, or the count differs.
4. Check `live status` until every process has applied the latest revision.

To turn the group off, run
`live deactivate alerts.runtime --expect <epoch>:<revision>`; running processes
keep their last values until they restart. After you restore a whole database,
run
`python -m serving.config.manage live reset-epoch --expect <epoch>:<revision>`
so that every process registers again.

### Without the console

If you can't reach the console, for example after a settings change locks you
out, use the recovery CLI. It reads the same database and applies the same
validation:

```bash
python -m serving.config.manage list
python -m serving.config.manage get SITE_NAME
python -m serving.config.manage set SITE_NAME "Team gateway"
python -m serving.config.manage document models /private/path/catalog.json
python -m serving.config.manage status
```

A file passed to `document` is imported once, not read at runtime. The CLI
never prints a secret value.

Give `set` a secret on standard input with `--value-file -` (or in a file with
`--value-file PATH`), never as an argument. An argument is visible in the
process list, on the host as well as in the container, and stays in shell
history. One trailing line ending (LF or CRLF) is dropped, and an empty or
blank value is refused, so an unset variable or an empty pipe stores nothing.
`read -rs` keeps the value off the screen, and `docker exec` needs `-i`, not
`-it`, to pass the pipe through:

```bash
read -rs VALUE
printf '%s' "$VALUE" | docker exec -i hybridinference-backend \
  python -m serving.config.manage set API_KEY_SECRET --value-file -
```

Without a pipe, on a terminal (`docker exec -it ... set KEY --value-file -`),
`set` asks for the value and hides it as you type. A secret given as an
argument is still stored, but with a warning.

### Missing settings

When required configuration is missing, the console shows **Ask admin to
configure**. From there, administrators can open Settings or Models, or create
a model in Routing. The gateway never quietly picks a borrowed provider, model
or key.

A provider key or URL the catalog references never counts as missing. Until
it's set, the route that needs it is skipped (with its model, unless the route
is `optional: true`), and the backend log names it.

## Running with your configuration

```bash
make up
make doctor
make smoke MODEL=team-chat
```

`make doctor` diagnoses the services, readiness, schema and missing
configuration; set `ADMIN_ACCESS_TOKEN` for it to also report the running
processes' pending restarts. `make smoke MODEL=<id>` also sends an inference
request to that model. Set `GATEWAY_API_KEY` when it needs authentication, and
keep in mind that it's real inference and uses quota.

## Email and SMS delivery providers

`EMAIL_PROVIDER` defaults to `smtp` and `SMS_PROVIDER` to `none`. The built-in
mail transports are `smtp` and `cloudflare` (Cloudflare Email Sending). Neither
comes configured, and setup and Admin show only the selected one's settings.
Other providers come from [extension modules](#extension-providers); a gateway
that doesn't load one neither offers nor lists it. Selecting a provider that
isn't available is a configuration error: delivery never falls back to another.

To set up mail, open **Admin → Settings → Email**, choose the service, then fill
in its settings. **Send test email** sends a fixed message through the saved
settings, to an address you enter or to your own. When mail isn't sent, the
console tells you why (settings still missing, an SMTP server that refused the
login or TLS, or what a Cloudflare error code means), without ever including a
credential. Broadcasts record the same reason for each recipient they didn't
reach.

`SMS_AUTH_ENABLED` turns on sign-up, sign-in and binding with a mobile number,
once an SMS provider is configured. A number bound in **Settings** signs the
account in with a code alone. That's why binding one also asks for the
account's password, or a new sign-in at its identity provider, and tells the
account's verified email. The owner removes a number the same way, which signs
out the account's other sessions; they can't remove it if it's the account's
only way in. An administrator can remove one in **Admin → Users**.

### SMTP

The backend checks the server's certificate before it sends the password. Port
465 uses TLS from the first byte; any other `SMTP_PORT` must offer STARTTLS.
The certificate must be valid for `SMTP_HOST` and issued by an authority the
backend trusts. If it isn't, the backend refuses it and the log says why. For a
private authority, set `SSL_CERT_FILE` in the backend's environment to a bundle
that includes it and the system's authorities.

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

The token can send mail from every domain on that account, so treat it as a
secret; the configuration API redacts it. Both values are read on every send,
so a rotated token applies at once.

A message counts as sent once Cloudflare reports it delivered or queued. A
refusal, bounce or suppressed recipient fails the send, and the log records
Cloudflare's error code. Sends aren't retried, because a timeout can come after
Cloudflare has already accepted the message. On the Workers Free plan,
Cloudflare delivers only to verified addresses.

The `smtp` transport can also send through Cloudflare, at
`smtp.mx.cloudflare.net`, port 465, user `api_token`, with the token as the
password.

### Extension providers

A trusted module listed in `BACKEND_EXTENSIONS` can add an email or SMS
provider with `register_email_provider` or `register_sms_provider`
(`serving.utils.delivery`), and its settings with `register_config_entries`
(`serving.config.app_config_registry`). Those settings get the usual
precedence, validation and secret masking, and the module reads them with
`config_value()`.

### Tencent Cloud SES and SMS

List `serving.integrations.tencent_cloud` in `BACKEND_EXTENSIONS` to add
`EMAIL_PROVIDER=tencent_ses` and `SMS_PROVIDER=tencent`. If your deployment
used Tencent before the module became optional, add it to the list when you
upgrade; the settings are unchanged.

| For | Settings |
|---|---|
| Both | `TENCENT_CLOUD_SECRET_ID`, `TENCENT_CLOUD_SECRET_KEY`, and `TENCENT_CLOUD_TOKEN` for temporary credentials |
| Email | `TENCENT_SES_REGION`, `TENCENT_SES_FROM_EMAIL` (approved in that region), optional `TENCENT_SES_FROM_NAME` |
| Email templates | `TENCENT_SES_TEMPLATE_VERIFICATION` and `TENCENT_SES_TEMPLATE_PASSWORD_RESET` (required for account mail); `TENCENT_SES_TEMPLATE_APPROVAL`, `TENCENT_SES_TEMPLATE_REJECTION`, `TENCENT_SES_TEMPLATE_ADMIN_SIGNUP`, `TENCENT_SES_TEMPLATE_NOTICE` (unset disables) |
| SMS | `SMS_REGION`, `SMS_SDK_APP_ID`, `SMS_SIGN_NAME`, `SMS_TEMPLATE_ID` |

Reference templates are in
`apps/backend/serving/integrations/tencent_cloud/ses-templates/`. Before you
submit them for approval, replace the example domain with your console's
domain; the verification and reset links must match `FRONTEND_URL`. Template
data is limited to 800 UTF-8 bytes, so an oversized or HTML-only notice fails;
use SMTP for long or free-form HTML mail. A failed SES send never falls back to
SMTP and isn't retried.

The verification template also carries the link that adds an address to an
account that already exists (**Account Settings → Email Address**), under a
subject that says so. Word it for both cases, as the reference template is:
whoever receives that link didn't sign up, and a welcome would tell them they
had.

The SMS template takes the code and its lifetime in minutes, in that order. It
sends to mainland China numbers only: set `SMS_ALLOWED_PREFIXES=+86`, and set
`SMS_DEFAULT_COUNTRY_CODE=86` to accept numbers without a country code. Keep
credentials, signatures and template IDs in deployment configuration, outside
source control.
