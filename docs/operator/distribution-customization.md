# Distribution customization

A [distribution](../glossary.md#deployments) is one deployment of HybridInference.
It has its own code, assets and Compose settings, plus the application settings
it keeps in the database, such as its name, branding, models and feature
switches. If you're setting one up, this page helps you decide how far to
customize it, shows you the site configuration document, and walks you through
an upgrade.

Out of the box, the standard application gives you home, account and terms
pages, a dashboard, API-key management, the Playground, request history and the
admin console. Pick the smallest kind of customization that covers what you
need; the **Cost** column below shows what each kind takes to apply. To see the
standard site running locally, try the [Quickstart](router-tutorial.md).

## What you can customize

| What you can customize | Where | Cost |
|---|---|---|
| Site name, public URL, support email, and feature restrictions such as public registration and RAG | `SITE_CONFIGURATION` in Admin | Applies on settings refresh |
| Logo, favicon, links, API example, team and sponsors, data-policy notice | `SITE_BRANDING` in Admin; optional images mounted through `SITE_ASSETS_DIR` | Applies on settings refresh |
| Research consent: the research version of the default terms, with confirmations for research participation and data sharing, asked at sign-up and at the next sign-in of an account that has not given it | `signup_research_consent` in Admin, on the Sign-up tab; the `SIGNUP_RESEARCH_CONSENT` environment variable seeds it | Applies on settings refresh |
| Models, endpoints, aliases, weights and router settings | Admin Routing, `MODEL_CATALOG` and `ROUTING_POLICY` (see [Configuration](configuration.md)) | Catalog and policy changes need a backend restart; route edits apply online |
| Cloud Agent link and `/agents` proxy | Frontend environment: `AGENT_PUBLIC_URL`, `AGENT_WEB_INTERNAL_URL`, `AGENT_CONTROL_PLANE_INTERNAL_URL` | Recreate the frontend container |
| Link to another deployment's OpenInfra page | Frontend environment: `OPENINFRA_PUBLIC_URL` | Recreate the frontend container |
| The home page, the frame and wording of the account pages, the legal text and sign-up confirmations, public page titles and language | A [Site UI module](../developer/site-ui-modules.md) | Build a frontend image with the module |
| Adapters, Cloud Agent access rules and quota reporting | [Backend extensions](../developer/backend-extensions.md) listed in `BACKEND_EXTENSIONS` | Restart the backend; rebuild if the code is packaged in the image |
| Extra routes, a different console layout, a new authentication flow | Application source, in upstream or a fork you maintain | Rebuild the affected images; outside Site UI API v1 |

Configuration can't change the console's theme, sidebar or layout. A navigation
link also doesn't create the page it points to: you have to provide that page
yourself.

A Site UI module ships inside the console image. Its components, stylesheet and
wording travel with the image, never through `/site-config`, so the pinned pair
of source commits decides what a running image shows. Its dependencies come
from the application's lockfile; the gateway doesn't use a module's own
`node_modules`.

### Research consent

While `signup_research_consent` is on, the gateway refuses a sign-up without
research consent and records the consent with the account. An account that
hasn't consented is asked at its next console sign-in, before it can open any
page but Admin, and is signed out if it declines. That covers:

- accounts that signed up while the setting was off, or before the gateway
  recorded consent;
- accounts that single sign-on or first-run setup created.

API keys keep working either way. Consent is recorded once and carries no terms
version. Nothing withdraws it, and changing the research terms doesn't ask
accounts that have already consented to consent again.

To build a research dataset, export from Admin → Recent Requests with
**Research consent only** (`research_consent=true` on `/admin/export/requests`).
The export then includes only the requests each account sent at or after its
consent, so an account that never consented, and anything it sent before, stays
out. Each account appears by its id alone, without its name or email.

## Configuration-only customization

Keep container wiring and assets in your deployment's own repository, and edit
application settings in Admin; the configuration backup includes them. The JSON
examples in `config/examples/` are for you to copy or import. The gateway never
uses them as runtime defaults.

### The distribution manifest

The distribution manifest is the `SITE_CONFIGURATION` setting: a JSON document
with your deployment's identity, public site and feature policy. **Admin →
Settings → General → Site & features** edits it as a form, with a switch for
each feature below; its **JSON** view shows the whole document.

```json
{
  "schema_version": 1,
  "distribution": {"id": "team", "display_name": "Team gateway", "release": "1"},
  "site": {"public_base_url": "https://gateway.example", "support_email": "support@example.test"},
  "features": {"public_signup": false, "rag": false},
  "deployment": {"target": "production"}
}
```

- `features.public_signup: false` closes sign-up in both the API and the
  console, whatever the ordinary sign-up switch says.
- `features.rag: false` turns off the RAG endpoints.
- `features.organizations: false` turns organizations off:
  **Admin → Organizations**, the organization console and their API routes,
  which then answer 404. Admin refuses the change while an organization
  exists; see [Turn organizations off](organizations.md#turn-organizations-off).
- `features.openinfra: true` publishes, at `/openinfra`, the GPU fleet and
  engine metrics that OpenInfra reporters collect. Collecting is controlled
  separately, by the `OPENINFRA_INGEST_TOKEN` setting; see
  [OpenInfra](openinfra.md).
- `features.public_stats: true` publishes usage statistics; see
  [Public usage statistics](#public-usage-statistics).
- `accounting.currency` defaults to `USD`. Switching to `CNY` needs an offline
  ledger migration first, and once the gateway runs on a ledger Admin refuses
  the change; see [Accounting Currency](accounting.md).

The document doesn't accept file paths. For the rest of the configuration, use
the `MODEL_CATALOG` setting (**Admin → Routing → Models**) and the
`ROUTING_POLICY`, `ALERT_RULES` and `SITE_BRANDING` settings (under **Advanced
settings** on the **Routing**, **Alerts** and **General** tabs of **Admin →
Settings**). Router selection belongs to each model in the catalog.

### Public usage statistics

With `features.public_stats: true`, schedule
`python -m serving.analytics.public_stats` to build the statistics. Run it with
the backend's environment, `DB_*` and `BACKEND_EXTENSIONS` included, for
example through `docker compose exec backend`. Without a stored model catalog,
its snapshot has no per-model section.

The charts and the headline numbers start at the oldest log the retained tables
hold; `--weeks N` limits the charts to the last N weeks. To count rows pruned
before those tables existed, stream their `api_logs` archives through
`python -m serving.analytics.public_stats_backfill`. It refuses any range it
would count twice.

### Activating a manifest

Save the form or the document in Admin Settings. It applies when backend
settings refresh, normally within ten seconds. The gateway doesn't import an old
YAML manifest: store its settings as this document instead, as
[the upgrade notes](configuration.md#model-and-routing-documents-in-the-database)
describe.

If the stored document stops validating, the gateway passes over it and plays
safe until an administrator corrects it:

- the explicit `SITE_*` settings and then neutral defaults apply;
- public sign-up is closed;
- the RAG endpoints answer `503`;
- the console reports the configuration as incomplete.

### Identity, and what the manifest must not contain

The site configuration and branding documents are public, so keep credentials
out of them. The site configuration refuses any credential, even a `${NAME}`
reference. Explicit `SITE_*` settings, such as `SITE_NAME` and
`SITE_SUPPORT_EMAIL`, win over the documents. A deployment that sets neither is
neutral.

`SITE_QUOTA_NOTE` has no document field. Set it to change what users are told
when they run out of quota or ask for more, in the dashboard and in the `429`
message. It replaces "Need more quota? Email `SITE_SUPPORT_EMAIL` and explain
your use case." A deployment that raises and lowers quotas with load, for
example, can say so here. The note is shown as written in every language, so
write it in your users' language.

### Runtime branding

Set the `SITE_BRANDING` document in Admin Settings;
`config/examples/branding.example.json` shows its shape. The console reads it
from `/site-config`, so a change needs no new image. You can mount public images
read-only through `SITE_ASSETS_DIR`.

### The example distribution

`make up DISTRIBUTION=example` selects the local tutorial overlay and seeds its
JSON settings. `make demo DISTRIBUTION=example` adds PostgreSQL and the console;
from then on, the stored settings win. The `EXAMPLE_OVERLAY` marker keeps the
example out of automatic distribution discovery, so you always select it by
name.

## Upgrade checklist

Responsibility is split. This repository maintains the application and the
interfaces it publishes: configuration, Site UI modules and backend extensions.
Your distribution maintains its own configuration, module, deployment and any
fork, and you decide when to upgrade.

### An existing source fork

1. Take stock of your local changes by route and behavior. Sort them into
   branding values, public-page presentation, shared-console changes and
   backend logic.
2. Where they fit, move values into configuration and public-page presentation
   into a Site UI module. This step is optional: you can keep the fork, along
   with its ongoing merge and verification work.
3. List the source changes that remain. Moving a console redesign, extra routes
   or new authentication behavior into the module directory doesn't make them
   supported module features.
4. Merge the upstream version in a separate branch, resolve conflicts against
   the behavior you need, and build the exact frontend and backend pair.
5. Verify the distribution in staging before you promote it. A clean merge or a
   green upstream CI doesn't verify your fork's pages or flows.

### Before promotion

- Pin the upstream version and, for a custom UI, the module version and the
  image digest. Make sure you can recover the matching configuration and asset
  versions.
- Read the configuration and API migration notes for the target version.
- Check the image's `/app/site-ui-manifest.json` to confirm whether it's the
  standard or a custom build, and test packaged and mounted assets over HTTP.
- Check the public routes, configured links, narrow and wide layouts, keyboard
  access, form validation, loading and errors, sign-in and sign-out, and the
  registration policy.
- Check the signed-in console, user and admin permissions, and an inference
  request against the deployed candidate, including any fork behavior.
- Promote only the tested image and configuration together, and keep the
  previous pair for rollback.
