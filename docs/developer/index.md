# Developer Guide

These pages cover changing HybridInference itself: bugs, provider APIs, routing
strategies, distributions in code. To run a gateway, see the
[Operator Guide](../operator/index.md).

The backend is Python 3.11–3.13 in `apps/backend/`: `serving/` (HTTP API,
auth, adapters, storage, observability) and `routing/` (route table,
strategies, endpoint health, fallback). The console is Next.js in
`apps/frontend/`. A deployment keeps its identity, branding and model catalog in
its database, and its code and assets in a *distribution overlay* under
`distributions/` ([Distribution customization](../operator/distribution-customization.md)).

| To | Read |
|---|---|
| Follow a request end to end | [Architecture](architecture.md) |
| Change routers or add a strategy | [Routing Internals](routing-internals.md) |
| Support a new provider API | [Writing a Provider Adapter](provider-adapters.md) |
| Add private backend code to a distribution | [Backend Extensions](backend-extensions.md) |
| Change a distribution's console | [Site UI Modules](site-ui-modules.md) |
| Publish a new path through the console | [The Public Path Table](public-path-table.md) |
| Set up, test and send a patch | [Contributing](contributing.md) |
| Learn how changes are reviewed and merged | [Development process](development-process.md) |
| Translate the docs or console | [Translating the Docs and the Console](translations.md) |
