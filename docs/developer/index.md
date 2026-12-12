# Developer Guide

This guide is for you if you want to change HybridInference itself: fix a bug,
teach the gateway a new provider's API, add a routing strategy, or customize a
distribution in code. If you only want to run a gateway, the
[Operator Guide](../operator/index.md) is the better place to start.

The backend is Python 3.11–3.13 under `apps/backend/`. Inside it, `serving/`
holds the HTTP API, authentication, adapters, storage and observability, and
`routing/` holds the route table, the strategies, endpoint health and fallback.
The console is a Next.js app under `apps/frontend/`.

A deployment keeps its identity, branding and model catalog in its own
database, and its code and assets in a *distribution overlay* under
`distributions/`. So a fresh clone isn't anybody's gateway until you make it
yours; see [Distribution customization](../operator/distribution-customization.md).

| If you want to | Read |
|---|---|
| Follow a request from HTTP through to an upstream call | [Architecture](architecture.md) |
| Change how routers choose and execute an endpoint, or write a new strategy | [Routing Internals](routing-internals.md) |
| Support a provider whose API the gateway can't speak yet | [Writing a Provider Adapter](provider-adapters.md) |
| Add private backend code to a distribution | [Backend Extensions](backend-extensions.md) |
| Change the console's look and pages for a distribution | [Site UI Modules](site-ui-modules.md) |
| Publish a new path through the console | [The Public Path Table](public-path-table.md) |
| Set up a checkout, run the tests and send a patch | [Contributing](contributing.md) |
| See how a change is reviewed and merged, and what's reviewed every week and month | [Development process](development-process.md) |
| Translate the docs or the console | [Translating the Docs and the Console](translations.md) |
