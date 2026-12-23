# User portraits

The gateway can have a model write a short **portrait** of each account that spends more than a set amount in a UTC day: who the account appears to be, what it did, its topics and a risk level. **Admin → Users → Portraits** lists them. An account's detail panel shows, under **Daily portraits**, its [past month](#past-month), every day in brief, and the full portraits of the latest N days (3 by default, at most 90).

```{note}
The feature is **off** until an administrator turns it on. Only administrators can read portraits; no user-facing page, route or export does.

Portraits are built from a random sample of the account's user turns, sent to an analysis model. If you run this on real traffic, say so in your privacy policy, and use a portrait as input to a human decision, not as grounds for automated enforcement. Portraits and month summaries are kept until the account is deleted.
```

## When an account is portrayed

Every 10 minutes one replica sweeps the current and previous UTC day. An account gets one portrait a day once that day's spend reaches **Daily spend** (USD, default `1.00`, from `user_daily_cost`). At most **Accounts per day** accounts are portrayed daily, biggest spenders first, at most 20 per sweep and three at a time. Every account tried that day keeps its place in the count, also when the portrait failed or there was no content to describe, so one that overtakes it later in the day gets none once the places are taken.

For each account the sweep:

1. measures the day from `api_logs` (requests, errors, tokens, cost, active hours, sessions, tool-call use, top models and clients), leaving out synthetic probes;
2. draws up to 25 random requests with stored content, rendered as **Usage Insights** renders them: client, system-prompt opener and user turns, each cut to 600 characters;
3. sends these and the previous portrait to the analysis model, which returns JSON (`portrait`, `labels`, `summary`, `topics`, `risk`, `concerns`) refining the previous portrait;
4. stores one `user_portraits` row per account and day.

| Row status | Meaning |
|---|---|
| `ok` | The model's portrait, summary, topics and risk are stored. |
| `no_content` | No stored prompts that day (full-content logging off, or only embeddings). Only stats are stored; the model isn't called. |
| `error` | The model call failed or returned something unusable; `error` says why. Retried after 30 minutes, up to 3 attempts. |

The analysis runs on the [Usage Insights](usage-insights.md) engine, by default a model this gateway serves, called with the **Usage Insights** API key as a synthetic probe, so the calls aren't logged or sampled again. The portraits page can set its own model for the gateway engine.

**Portray this day now** sweeps any of the last 31 days in the background, retrying accounts that ran out of attempts; **Rewrite existing portraits** redoes every account over the line. One sweep runs at a time; one cut off by a restart is shown as interrupted and doesn't block the next. Settings changes and manual runs are audited.

## Labels

The model also gives each account up to six short **labels** about who it is (`student`, `researcher`), how it uses the gateway (`agentic coding`, `batch pipeline`) and its field (`rust`, `data science`), keeping old labels that still hold. Current labels come from the latest portrait and appear as dashed violet chips in the Users list and on portrait cards, where you can search them. Labels aren't user tags: they set no limits, nothing acts on them, and portraits never change an account's tags.

## Past month

**Past 30 days**, at the top of **Daily portraits**, covers the latest 30 UTC days:

- **Figures.** Active days, spend and requests come from `user_daily_cost`, so they include days below the portrait line. Risk levels, topics and top models come from the days with a portrait.
- **Summary.** **Summarize** sends the period's daily portraits (not the requests) to the analysis model, which returns an overview, the main projects and changes, an overall risk level and its concerns.

A summary is written only on request and has the same time limit as **Usage Insights → Analyze** (55 seconds through the gateway, 100 through an agent). It works whether or not the sweep is on, but needs at least one portrait with content in the period. Each account keeps one summary (`user_portrait_summaries`): **Rewrite summary** replaces it, a failed call keeps the old one, and the block shows how many portraits are newer. Summaries are audited as `user_portraits_month_summary`.

## Settings

Edit these on the portraits page. Each is a `site_settings` row:

| Key | Default | Meaning |
|---|---|---|
| `user_portraits_enabled` | `false` | Portray accounts |
| `user_portraits_min_daily_cost` | `1.0` | The spend in a UTC day (USD) at which an account is portrayed |
| `user_portraits_max_users` | `100` | The most accounts portrayed per day (1–1000), biggest spenders first |
| `user_portraits_model` | unset | The analysis model for portraits; unset uses the Usage Insights model |

## Reference

| What | Where |
|---|---|
| Admin endpoints | `GET/PUT /admin/user-portraits/settings`, `GET /admin/user-portraits/runs`, `GET /admin/user-portraits?day=`, `GET /admin/user-portraits/users/{user_id}`, `GET /admin/user-portraits/users/{user_id}/days`, `GET/POST /admin/user-portraits/users/{user_id}/month`, `GET /admin/user-portraits/labels?user_ids=`, `POST /admin/user-portraits/run` |
| Tables | `user_portraits`, `user_portrait_runs` (revision `0034_user_portraits`); `user_portrait_summaries` (revision `0035_user_portrait_summaries`) |
| Code | `apps/backend/serving/admin/user_portraits.py`, `user_portrait_summaries.py`; `apps/backend/serving/servers/routers/admin/user_portraits.py`; dashboard: `apps/frontend/src/components/features/admin/UserPortraitsTab.tsx`, `apps/frontend/src/app/dashboard/admin/users/UserPortraitsPanel.tsx` |
