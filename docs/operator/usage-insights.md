# Usage Insights

Usage Insights asks a language model what your users do with the gateway. If you're an administrator, this page shows you how to choose the model or agent that runs those analyses and how to connect an agent on the host. Three features use it, all for administrators only:

- **Analyze usage**, in an account's detail panel: a report on a random sample of stored requests, site-wide or for one account.
- **User portraits**: the daily portrait of each account that spends enough in a day; see [User portraits](user-portraits.md).
- **Month summaries** of an account's portraits, in the same panel.

```{note}
Each of them sends sampled user prompts, or text written from them, to the engine you choose below. Only administrators can start them or read the results.
```

## What runs the analyses

You choose one engine for all three in **Admin → Settings → Usage Insights**:

| Engine | What it calls |
|---|---|
| This gateway's API (the default) | A model this gateway serves, through its own API, with an API key of its own that the section stores. The call is marked as a synthetic probe, so it is neither logged nor sampled again. |
| External agent on this host | An agent CLI signed in on the deployment's host, such as Claude Code (`claude-p`), Antigravity (`agy`) or Grok, with a model it offers. The prompts go to that agent's provider, under the account the CLI is signed in with. |

The portraits page can set its own model, but that applies only to the gateway engine. Each result records the engine it ran on: the model, or `agent:model` for an agent.

## External agents

The backend can't run the host's CLIs itself, so an agent bridge on the host does it; freeInference's `ops/agent_bridge` is one. The bridge runs each agent headless, in a fresh private directory, with every tool disabled, and returns only the answer. That way a sampled prompt can't make an agent run commands or read files.

You don't need to configure the bridge in the gateway. The bridge leaves its address and token in the deployment's data directory, as the files `url` and `token` in `var/data/agent-bridge/` (`/app/var/data/agent-bridge/` in the container). The backend reads them on every call, so it finds a bridge by itself.

A deployment without that directory can set `USAGE_INSIGHTS_AGENTS_URL` and `USAGE_INSIGHTS_AGENTS_TOKEN` instead. Neither ever comes from a request.

Each request to the bridge opens a connection of its own and closes it after the answer. The token and the prompts go only to whatever listens on the bridge's address at the time, never down a connection kept open from before.

Until it finds a bridge, the settings section offers only the gateway. Once it finds one, it lists the agents the bridge detects on the host, with each one's version and whether it's signed in:

- **Re-detect** asks the bridge to look again.
- **Test all agents** sends every detected agent a one-word prompt with no user data, using its default model (or the configured model, for the agent in use), and shows each answer and how long it took. An agent that isn't installed or signed in is reported without a call.

An agent is slower than an API call, so it gets more time. An analysis an administrator waits for (Analyze usage, a month summary) gives an agent 100 seconds, against 55 for the gateway. The daily portrait sweep gives it 10 minutes.

## Reference

| What | Where |
|---|---|
| The engine | `apps/backend/serving/admin/usage_insights_engine.py` |
| Admin endpoints | `GET/PUT /admin/usage-insights/settings`, `POST /admin/usage-insights/analyze`, `POST /admin/usage-insights/samples`, `GET /admin/usage-insights/agents`, `POST /admin/usage-insights/agents/test` |
| Settings | `usage_insights_api_key`, `usage_insights_model`, `usage_insights_engine`, `usage_insights_agent`, `usage_insights_agent_model` in `site_settings` |
| Dashboard | `apps/frontend/src/app/dashboard/admin/UsageInsightsSettingsSection.tsx` |
