# Distribution customization

A [distribution](../glossary.md#deployments) is one deployment of HybridInference:
its own code, assets and Compose settings, plus the application settings in its
database. The standard application has home, account and terms pages, a
dashboard, API-key management, the Playground, request history and the admin
console ([Quickstart](router-tutorial.md) runs it locally). Choose the smallest
customization that does what you need.

## What you can customize

| What you can customize | Where | Cost |
|---|---|---|
| Site name, public URL, support email, and feature restrictions such as public registration and RAG | `SITE_CONFIGURATION` in Admin | Applies on settings refresh |
| Logo, favicon, links, API example, team and sponsors, data-policy notice | `SITE_BRANDING` in Admin; optional images mounted through `SITE_ASSETS_DIR` | Applies on settings refresh |
| Research consent | A [consent policy](../developer/backend-extensions.md#consent-policy) and the Admin sign-up switch | Restart to install the policy. The switch applies on settings refresh. |
| Models, endpoints, aliases, weights and router settings | Admin Routing, `MODEL_CATALOG` and `ROUTING_POLICY` (see [Configuration](configuration.md)) | Catalog and policy changes need a gateway restart; route edits apply online |
| Cloud Agent link and `/agents` proxy | Frontend environment: `AGENT_PUBLIC_URL`, `AGENT_WEB_INTERNAL_URL`, `AGENT_CONTROL_PLANE_INTERNAL_URL` | Recreate the frontend container |
| Link to another deployment's OpenInfra page | Frontend environment: `OPENINFRA_PUBLIC_URL` | Recreate the frontend container |
| The home page, the frame and wording of the account pages, the legal text and sign-up confirmations, public page titles and language | A [Site UI module](../developer/site-ui-modules.md) | Build a frontend image with the module |
| Adapters, Cloud Agent access rules and quota reporting | [Backend extensions](../developer/backend-extensions.md) listed in `BACKEND_EXTENSIONS` | Restart the backend; rebuild if the code is packaged in the image |
| Extra routes, a different console layout, a new authentication flow | Application source, in upstream or a fork you maintain | Rebuild the affected images; outside Site UI API v1 |

Configuration can't change the console's theme, sidebar or layout, and a
navigation link doesn't create the page it points to. A Site UI module ships
inside the console image, never through `/site-config`, so the pinned pair of
source commits decides what an image shows. Its dependencies come from the
application's lockfile, not the module's own `node_modules`.

### Research consent

Install the distribution extension before upgrading a site that collects
consent. Upgrade the gateway before its console. While a new console sees an
old gateway's opt-in flag without the terms, its default checklist cannot be
accepted. To roll back, restore the previous console and gateway together
before reverting the extension. No database migration or timestamp backfill
is needed.

The existing `signup_research_consent` switch in Admin → Sign-up still uses
`SIGNUP_RESEARCH_CONSENT` as its seed. A stored value wins. If it is on but
no policy is registered, registration closes and the consent endpoint refuses
writes. Without a policy, research exports and consent-filtered experiments
admit no requests. Switching off collection preserves previous grants and a
registered policy can still evaluate those grants.

With the switch and policy active, sign-up requires research consent, recorded
with the account. Any account without it, including those that signed up
earlier and those created by single sign-on or first-run setup, is asked at its
next console sign-in, can open only Admin until it answers, and is signed out
if it declines. API keys keep working either way. Consent is recorded once,
with no terms version; nothing withdraws it, and changing the research terms
doesn't ask again.

[Site reports](../developer/backend-extensions.md#site-reports) supply two independent export permissions. `include_content=true` requests prompts and responses. `research_consent=true` restricts the export to eligible requests made at or after consent and applies the distribution's field selection. The gateway checks these permissions for direct requests and previously issued download links. Without either permission, administrators can still export ordinary request metadata.

Review every dataset before sharing. Consent filtering alone cannot remove names, addresses or secrets from free text.

## Configuration-only customization

Keep container wiring and assets in your deployment's repository and
application settings in Admin, where the configuration backup covers them.
`config/examples/` holds JSON to copy or import, never runtime defaults.

### The distribution manifest

The manifest is the `SITE_CONFIGURATION` setting, a JSON document with your
deployment's identity, public site and feature policy.
**Admin → Settings → General → Site & features** edits it as a form, with a
switch for each feature; its **JSON** view shows the whole document.

```json
{
  "schema_version": 1,
  "distribution": {"id": "team", "display_name": "Team gateway", "release": "1"},
  "site": {"public_base_url": "https://gateway.example", "support_email": "support@example.test"},
  "features": {"public_signup": false, "rag": false},
  "deployment": {"target": "production"}
}
```

| Key | Effect |
|---|---|
| `features.public_signup: false` | Closes sign-up in the API and the console, whatever the ordinary sign-up switch says |
| `features.rag: false` | Turns off the RAG endpoints |
| `features.rag_public: true` | Lets visitors who aren't signed in ask the docs assistant, at a limited rate; see [Docs RAG Assistant](rag-chat.md#letting-visitors-ask-without-an-account) |
| `features.organizations: false` | Turns off **Admin → Organizations**, the organization console and their API routes, which return 404. Refused while an organization exists; see [Turn organizations off](organizations.md#turn-organizations-off) |
| `features.openinfra: true` | Publishes at `/openinfra` the GPU fleet and engine metrics that OpenInfra reporters collect. The `OPENINFRA_INGEST_TOKEN` setting controls collection; see [OpenInfra](openinfra.md) |
| `features.experiments: true` | Turns on shadow traffic experiments: **Admin → Experiments**, the research experiment API and request shadow sampling. Without it their routes return 404 and no request is copied. Upgrade all backend and frontend replicas before enabling it; before rolling back to a pre-flag release, first turn `experiments_enabled` off while `features.experiments: true` is still active, verify on every replica that the live worker has confirmed `experiments_enabled: false` with a configured runner, valid fresh config/settings/snapshot, and drained shadows (`GET /admin/experiments` `worker` or `GET /internal/handoff` `experiments` — `enabled: false` / `watching: false` alone can occur during a 60s stale fail-closed outage, so pause rollback if any required field is missing, `false`, stale, invalid, unconfigured, or unreachable), then remove `features.experiments` completely (neither `true` nor `false`) and confirm propagation on every replica; see [Rolling upgrades and rollback](experiments.md#rolling-upgrades-and-rollback) |
| `features.public_stats: true` | Allows publication under an installed policy. See [Public usage statistics](#public-usage-statistics). |
| `accounting.currency` | `USD` by default. Switching to `CNY` needs an offline ledger migration first, and Admin refuses it once the gateway runs on a ledger; see [Accounting Currency](accounting.md) |

The document takes no file paths. The rest of the configuration is in
`MODEL_CATALOG` (**Admin → Routing → Models**), where each model picks its
router, and in `ROUTING_POLICY`, `ALERT_RULES` and `SITE_BRANDING`
(**Advanced settings** on the **Routing**, **Alerts** and **General** tabs of
**Admin → Settings**).

### Public usage statistics

Install a [publication policy](../developer/backend-extensions.md#site-reports) and schedule `python -m serving.analytics.public_stats` with the backend's `DB_*` and `BACKEND_EXTENSIONS` settings. The policy selects fields, disclosure thresholds and whether to sample text for language statistics. Without a policy the job exits before opening the database.

`features.public_stats: true` allows the gateway to publish a permitted snapshot at `/public-stats`. The console also needs the matching panel. Turning off publication hides the endpoint without stopping scheduled aggregation. Before stopping the job, check any log retention process that relies on its checkpoints.

Use `--weeks N` to limit the chart window. Without a stored model catalog the snapshot omits the model breakdown. For earlier archives, `python -m serving.analytics.public_stats_backfill` checks for overlap with retained data before counting a range.

### Activating a manifest

Save the form or document in Admin Settings. It applies immediately on the
worker handling the save and when backend settings refresh on other replicas,
normally within ten seconds (experiments also fail closed after 60 seconds if
database refresh fails). Old YAML manifests aren't imported; store their
settings as this document, as
[the upgrade notes](configuration.md#model-and-routing-documents-in-the-database)
describe. If the stored document stops validating, the gateway ignores it until
an administrator fixes it: explicit `SITE_*` settings and then neutral defaults
apply, public sign-up closes, the RAG endpoints return `503`, and the console
reports the configuration as incomplete.

### Identity, and what the manifest must not contain

The site configuration and branding documents are public, and the site
configuration refuses any credential, even a `${NAME}` reference. Explicit
`SITE_*` settings, such as `SITE_NAME` and `SITE_SUPPORT_EMAIL`, override the
documents; a deployment that sets neither is neutral.

`SITE_QUOTA_NOTE` (no document field) replaces what the dashboard and the `429`
message tell users who run out of quota or ask for more, by default "Need more
quota? Email `SITE_SUPPORT_EMAIL` and explain your use case." It's shown as
written in every language, so write it in your users' language.

### Runtime branding

Set the `SITE_BRANDING` document in Admin Settings, shaped like
`config/examples/branding.example.json`. The console reads it from
`/site-config`, so a change needs no new image. You can mount public images
read-only through `SITE_ASSETS_DIR`.

Readers see `data_policy_notice` as written, in every language. To give it in
Chinese too, add `data_policy_notice_translations`, such as
`{"zh-CN": "..."}`. Add it only once the console and the gateway both run a
release that has it: an older one refuses the document.

When `logo_url` or `favicon_url` is empty, the console uses a conventionally
named file from `SITE_ASSETS_DIR` instead, if `/site-assets` serves it: the
first of `logo.svg`, `logo.png` and `logo.webp` for the logo, and of
`favicon.svg`, `favicon.ico` and `favicon.png` for the favicon. A URL set in
`SITE_BRANDING` always wins, and the image's own assets don't count, so a
deployment that mounts neither file keeps a text-only header and the browser's
default icon. The console notices a file added or removed within 30 seconds.

### The example distribution

`make up DISTRIBUTION=example` selects the local tutorial overlay and seeds its
JSON settings; `make demo DISTRIBUTION=example` adds PostgreSQL and the
console, after which the stored settings win. Its `EXAMPLE_OVERLAY` marker
keeps it out of automatic discovery, so select it by name.

## Upgrade checklist

Upstream maintains the application and its published interfaces:
configuration, Site UI modules and backend extensions. You maintain your
distribution's configuration, module, deployment and any fork, and choose when
to upgrade.

### An existing source fork

1. Sort your local changes by route and behavior into branding values,
   public-page presentation, shared-console changes and backend logic.
2. Optionally move values into configuration and public-page presentation into
   a Site UI module; otherwise you keep the fork's merge and verification work.
3. List what remains as source changes. A console redesign, extra routes or new
   authentication don't become supported module features by moving into the
   module directory.
4. Merge upstream in a separate branch, resolve conflicts against the behavior
   you need, and build the exact frontend and backend pair.
5. Verify in staging before you promote; a clean merge or green upstream CI
   doesn't verify your fork's pages or flows.

### Before promotion

- Pin the upstream version and, for a custom UI, the module version and image
  digest, and keep the matching configuration and assets recoverable.
- Read the target version's configuration and API migration notes.
- Check the image's `/app/site-ui-manifest.json` for a standard or custom
  build, and test packaged and mounted assets over HTTP.
- Against the deployed candidate, check public routes, configured links, narrow
  and wide layouts, keyboard access, form validation, loading and errors,
  sign-in and sign-out, the registration policy, the signed-in console, user
  and admin permissions, an inference request, and any fork behavior.
- Promote the tested image and configuration together, and keep the previous
  pair for rollback.
