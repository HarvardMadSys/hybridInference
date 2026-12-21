# Glossary

Terms used across the guides, roughly in the order you'll meet them.

## Requests and models

Model id
: The name a client sends in the `model` field, such as `example-chat`: the
  gateway's public name for a model, whatever providers call it.

Alias
: Another name for a model id, listed in the model's `aliases`.

Model registry
: The `MODEL_CATALOG` setting, the database document listing every model id
  and its routes. See [Configuration](operator/configuration.md).

API key and provider key
: Clients show the gateway an API key; the gateway shows a provider a provider
  key. They are never the same credential.

## Routes and providers

Route
: One way to serve a model id: an entry in the model's `route` list with an
  adapter kind, base URL, credential and weight. Several routes let the
  gateway balance and fail over.

Endpoint
: The server a route sends requests to. The route is the configuration entry.

`endpoint_id`
: The key for one model's endpoint, used by circuit breakers, latency profiles
  and weight overrides: `<model-id>:<location>`, such as `glm-4.6:local-12003`
  or `glm-4.6:zai-api`. The suffix comes from the host and port or the adapter
  kind, so it doesn't say who runs the server.

Provider
: The service behind a route, such as OpenRouter, DeepSeek or your own vLLM
  server. A route's `provider` labels its traffic in reports.

Kind
: A route's `kind`, which selects its adapter: `openai_compat`, `vllm`,
  `openrouter`, `anthropic` and so on.

Adapter
: The code that speaks one provider's API and returns OpenAI-shaped
  responses. Self-hosted servers use the generic OpenAI-compatible one.

Upstream
: The far end of a route, which the gateway calls for an answer.

## Choosing a route

Router
: The per-model logic, set with `router`, that picks each request's route.
  `fixed` (the default) picks by weight and falls back to other routes.
  `routewise` balances latency and cost. `nimbus` checks whether a local
  engine can serve the request in time and sends overflow to cloud routes.

Weight
: A route's share of traffic under `fixed`. Weight `0` keeps a route
  configured but sends it nothing, not even fallbacks.

Fallback
: Trying a model's remaining routes, in order, after one fails.

Circuit breaker
: A per-endpoint switch that stops traffic after repeated failures and lets
  one test request through after a cooldown.

Offload route
: A route reserved for requests the model's other routes can't start in time.
  See [Queue-wait offload](operator/routing.md#queue-wait-offload).

Experiment
: A sample of one model's requests replayed in shadow with one change (the
  variant), comparing outcomes with what users got. See [Experiments](operator/experiments.md).

Routing file
: The optional `ROUTING_POLICY` setting: default router, health-probe
  settings and a local/remote weight split. See
  [The routing file](operator/configuration.md#the-routing-file).

## Accounts and sign-in

Single sign-on (SSO)
: Signing in to the console with an account your organization manages. See
  [Single Sign-On](operator/sso.md).

Identity provider
: The organization's system that signs members in and tells the gateway who
  they are over OpenID Connect (OIDC).

Link
: The record letting an identity at an identity provider sign in to an
  account. An account can have links to several identity providers.

API key authorization
: A user approves an application in the console, and the application gets an
  API key on the user's account. See
  [API Key Authorization](operator/api-key-authorization.md).

Organization
: A group owning SSO connections and its members' accounts, with a monthly
  limit and its own administrators. See
  [Organizations](operator/organizations.md).

SSO connection
: One `SSO_PROVIDERS` entry, owned by at most one organization.

Member
: An account with a link through one of an organization's SSO connections,
  whose `domains` include its email.

Organization administrator
: A member who sees and manages the organization's members. Separate from the
  deployment's `admin` role.

## Deployments

Distribution
: One deployment's code, assets and Compose settings, in
  `distributions/<name>/`; its application settings live in the database.
  `distributions/example/` is the tutorial.

Overlay
: The `distributions/<name>/` directory, mounted over the neutral image
  instead of built into it.

Manifest
: The retired `distributions/<name>/distribution.yaml`, replaced by Admin's
  `SITE_CONFIGURATION` document. Nothing reads it.

Operational store
: The Postgres tables for accounts, API keys and everything you change in the
  admin console.

Content ring
: The tables beside `api_logs` that hold each request's content, in 16 slots by
  UTC day, with each message and tool list stored once per account and day.
  You read it through the `api_logs_full` view. See
  [Where request content is stored](operator/database.md#where-request-content-is-stored).

Setting
: A named value the gateway reads, such as `SMTP_PASSWORD` or a `${VAR}` in
  the model registry. With a database, settings are stored there and edited
  on Admin's Settings tab; the environment only seeds them. See
  [Settings stored in the database](operator/configuration.md#settings-stored-in-the-database).

Live group
: Settings that every backend process validates and applies together, without
  a restart, when an operator activates the group. `alerts.runtime` is the only
  one. See
  [Settings that apply without a restart](operator/configuration.md#settings-that-apply-without-a-restart).

First-run setup
: Creating a new deployment's first administrator by entering the one-time
  setup code from the backend log at the console's `/setup` page. See [First-run setup](operator/installation.md#first-run-setup).

Runtime model
: A model created in the admin console instead of the model registry. It
  exists only in the operational store.

Console
: The Next.js web app, with the user dashboard, playground and admin console.
  It also forwards API paths to the gateway; see
  [The public path table](developer/public-path-table.md).

Site UI module
: A distribution's React components for the public pages, compiled into its
  console image. See [Site UI Modules](developer/site-ui-modules.md).

Backend extension
: A trusted Python module loaded at startup that adds an adapter kind, a Cloud
  Agent access rule or a quota source. See
  [Backend Extensions](developer/backend-extensions.md).
