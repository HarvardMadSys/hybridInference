# Glossary

These are the terms the user, operator and developer guides use, roughly in
the order you'll meet them.

## Requests and models

Model id
: The name a client sends in the `model` field, such as `example-chat`. It's
  the gateway's public name for a model, whatever any provider calls it.

Alias
: Another name for the same model id, declared in the model's `aliases`.

Model registry
: The `MODEL_CATALOG` setting: the database document that lists every model id
  and its routes. See [Configuration](operator/configuration.md).

API key and provider key
: An API key is what a client shows the gateway; a provider key is what the
  gateway shows a provider. They're never the same credential.

## Routes and providers

Route
: One way of serving a model id: an entry in the model's `route` list that
  names an adapter kind, a base URL, a credential and a weight. With several
  routes, the gateway can balance traffic and fail over between them.

Endpoint
: The server a route sends requests to. "Endpoint" means the server; "route"
  means the configuration entry.

`endpoint_id`
: The key for one endpoint of one model, written `<model-id>:<location>`, such
  as `glm-4.6:local-12003` for local port 12003 or `glm-4.6:zai-api` for a
  hosted API. Circuit breakers, latency profiles and weight overrides are keyed
  on it. The suffix comes from the host and port or the adapter kind, so it
  doesn't tell you who runs the server.

Provider
: The service behind a route, such as OpenRouter, DeepSeek or your own vLLM
  server. A route's `provider` is the label its traffic is reported under.

Kind
: A route's `kind`, which picks its adapter: `openai_compat`, `vllm`,
  `openrouter`, `anthropic` and so on.

Adapter
: The code that speaks one provider's API. It builds the request, holds the
  provider key and turns the response into the OpenAI shape. Self-hosted
  servers use the generic OpenAI-compatible adapter.

Upstream
: Whatever the gateway calls to produce an answer: the far end of a route.

## Choosing a route

Router
: The per-model logic, chosen with `router`, that picks a route for each
  request. `fixed` (the default) draws a route by weight and falls back to the
  others when it fails; `routewise` trades latency against cost.

Weight
: A route's relative share of traffic under `fixed`. A route with weight `0`
  stays configured but gets no traffic, not even as a fallback.

Fallback
: Trying the model's remaining routes, in order, when a route fails.

Circuit breaker
: A per-endpoint switch. It stops traffic to an endpoint after repeated
  failures, then lets one test request through after a cooldown.

Offload route
: A route set aside for the requests a model's other routes can't start in
  time. See [Queue-wait offload](operator/routing.md#queue-wait-offload).

Experiment
: A sampled share of one model's requests, run again in shadow with one part
  of the gateway changed (the experiment's variant). The shadow answers are
  thrown away, and their outcomes are compared with what users got. See
  [Experiments](operator/experiments.md).

Routing file
: The optional `ROUTING_POLICY` setting, which holds the default router,
  health-probe settings and a local/remote weight split. See
  [The routing file](operator/configuration.md#the-routing-file).

## Accounts and sign-in

Single sign-on (SSO)
: Signing in to the console with an account your organization manages,
  instead of a password the gateway keeps. See [Single Sign-On](operator/sso.md).

Identity provider
: The organization's system that signs its members in and tells the gateway,
  over OpenID Connect (OIDC), who they are.

Link
: The record that lets an identity at an identity provider sign in to one
  account. An account can hold links to several identity providers.

API key authorization
: A user approving an application in the console, after which the application
  gets an API key on the user's own account. [API Key
  Authorization](operator/api-key-authorization.md) explains how to allow an application.

Organization
: A record that owns SSO connections and the accounts of its members, with a
  monthly limit and its own administrators. [Organizations](operator/organizations.md)
  explains how to set one up.

SSO connection
: One entry of `SSO_PROVIDERS`, seen from the organization that owns it. A
  connection belongs to at most one organization.

Member
: An account that belongs to an organization. Its email is in the `domains` of
  one of the organization's SSO connections, and it has a link through that
  connection.

Organization administrator
: A member who sees the usage of the organization's members and manages them.
  This role is separate from the deployment's `admin` role.

## Deployments

Distribution
: One deployment's code, assets and Compose settings, kept in
  `distributions/<name>/`. Its application settings (identity, branding, model
  catalog) live in the database. `distributions/example/` is the tutorial.

Overlay
: The `distributions/<name>/` directory itself, mounted over the neutral image
  rather than built into it.

Manifest
: The retired configuration file `distributions/<name>/distribution.yaml`. Its
  settings now live in Admin's `SITE_CONFIGURATION` document, and nothing reads
  the file.

Operational store
: The Postgres tables that hold accounts, API keys and everything you change
  in the admin console.

Content ring
: The tables beside `api_logs` that hold each request's content, in 16 slots by
  UTC day, with each message and tool list stored once per account and day.
  You read it through the `api_logs_full` view. See
  [Where request content is stored](operator/database.md#where-request-content-is-stored).

Setting
: A value the gateway reads by name, such as `SMTP_PASSWORD` or a `${VAR}` the
  model registry names. With a database, settings are stored there and edited
  on the admin console's Settings tab; the environment only supplies their
  starting values. See
  [Settings stored in the database](operator/configuration.md#settings-stored-in-the-database).

Live group
: A set of settings the gateway applies together, without a restart, once an
  operator activates the group. Every backend process validates the set,
  switches to it and reports that it has. `alerts.runtime` is the only one
  today. See
  [Settings that apply without a restart](operator/configuration.md#settings-that-apply-without-a-restart).

First-run setup
: How a new deployment gets its first administrator. The backend logs a
  one-time setup code, and whoever enters it on the console's `/setup` page
  creates the account. See [First-run setup](operator/installation.md#first-run-setup).

Runtime model
: A model created in the admin console rather than in the model registry. It
  exists only in the operational store.

Console
: The Next.js web app: sign-up and sign-in, the user dashboard, the playground
  and the admin console. It also forwards API paths to the gateway; see
  [The public path table](developer/public-path-table.md).

Site UI module
: A distribution's own React components for the public pages, compiled into
  its console image. See [Site UI Modules](developer/site-ui-modules.md).

Backend extension
: A trusted Python module loaded at startup that adds an adapter kind, a Cloud
  Agent access rule or a quota source. See
  [Backend Extensions](developer/backend-extensions.md).
