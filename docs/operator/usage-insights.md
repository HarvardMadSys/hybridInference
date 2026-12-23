# Usage Insights

Usage Insights asks a language model what your users do with the gateway. Three admin-only features use it: **Analyze usage** (a report on a random sample of stored requests, site-wide or for one account), [User portraits](user-portraits.md), and month summaries of an account's portraits.

```{note}
All three send sampled user prompts, or text derived from them, to the engine you choose below. Only administrators can start them or read the results.
```

## What runs the analyses

Choose one engine for all three under **Usage Insights** in **Admin → Settings → Analytics**:

| Engine | What it calls |
|---|---|
| This gateway's API (the default) | A model this gateway serves, through its own API, with an API key stored in the section. The call is marked as a synthetic probe, so it isn't logged or sampled again. |
| External agent on this host | A CLI selected from the deployment's agent bridge. The prompts go to that agent's provider, under the account the CLI is signed in with. |

The portraits page can override the model for the gateway engine only. Each result records the model it ran on, or `agent:model`.

## External agents

Your distribution installs and configures the host bridge and the CLIs it
offers. The gateway has no default discovery directory. Set
`USAGE_INSIGHTS_AGENTS_DIR` to the directory containing the bridge's `url`
and `token` files, or supply `USAGE_INSIGHTS_AGENTS_URL` and
`USAGE_INSIGHTS_AGENTS_TOKEN` directly. The latter override their respective
files. Check this wiring before upgrading a site that relied on automatic
discovery. Without both values the agent engine stays unavailable.

Once a bridge is found, the settings section lists the agents it detects, with version and sign-in state. **Re-detect** looks again. **Test all agents** sends each a one-word prompt with no user data and shows the answer and latency; agents not installed or signed in are reported without a call.

Agents get longer timeouts: 100 seconds (against 55 for the gateway) for analyses an administrator waits on, and 10 minutes for the daily portrait sweep.

## Reference

| What | Where |
|---|---|
| Admin endpoints | `GET/PUT /admin/usage-insights/settings`, `POST /admin/usage-insights/analyze`, `POST /admin/usage-insights/samples`, `GET /admin/usage-insights/agents`, `POST /admin/usage-insights/agents/test` |
| Settings | `usage_insights_api_key`, `usage_insights_model`, `usage_insights_engine`, `usage_insights_agent`, `usage_insights_agent_model` in `site_settings` |
| Code | `apps/backend/serving/admin/usage_insights_engine.py`; dashboard: `apps/frontend/src/app/dashboard/admin/UsageInsightsSettingsSection.tsx` |
