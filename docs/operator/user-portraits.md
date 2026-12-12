# User portraits

As an administrator, you can have the gateway write a short **portrait** of each account that spends more than a set amount in a UTC day. A model writes it: who the account appears to be, what it did that day, its topics, and a risk level. This page explains when portraits are written, what they contain and which settings control them.

You read portraits in two places:

- **Admin → Users → Portraits** lists them.
- An account's detail panel shows its days under **Daily portraits**: its [past month](#past-month) (the numbers and a model-written summary), every day in brief (risk, spend, requests, topics), then the full portraits of the latest N days. You pick N (3 by default, at most 90) and the browser remembers it. Picking a day in the list opens it in full.

Portraits are kept until their account is deleted.

```{note}
The feature is **off** until an administrator turns it on. Portraits are for administrators only: every route that reads them requires an administrator, and no user-facing page, route or export reads them, so an account never sees its own portrait.

Portraits are built from the text of the account's requests: a random sample of its user turns goes to an analysis model. If you run this on real traffic, say so in your privacy policy, and use a portrait as input to a human decision, not as grounds for automated enforcement. Portraits, and an account's month summary, are deleted with their account.
```

## When an account is portrayed

Every 10 minutes, one replica sweeps the current UTC day and the previous one, so an account that crosses the line just before midnight isn't missed. An account is portrayed once a day, when its spend that day reaches **Daily spend** (USD, default `1.00`, read from `user_daily_cost`) and it has no portrait for that day yet.

Accounts cross the line at different times, so the model calls spread out over the day instead of arriving in one batch. At most **Accounts per day** accounts get a portrait each day (the biggest spenders first), and one sweep handles at most 20.

For each account the sweep:

1. measures the day so far from `api_logs`: requests, errors, tokens, cost, active hours, sessions, the requests whose conversation carries tool calls and the most tool calls in one conversation, top models and clients. Synthetic probes are left out;
2. draws up to 25 random requests with stored content from that day. They are rendered exactly as **Usage Insights** renders them: the client, the system-prompt opener and the user turns, each cut to 600 characters;
3. sends the stats, the sample and the account's previous portrait to the analysis model, which answers in JSON (`portrait`, `labels`, `summary`, `topics`, `risk`, `concerns`). Because the model sees the previous portrait and labels, it refines them from day to day rather than rewriting them;
4. stores one `user_portraits` row per account and day.

The analysis runs on the [Usage Insights](usage-insights.md) engine chosen in Admin → Settings → Usage Insights. By default that's a model this gateway serves, called through its own API with the **Usage Insights** API key and marked as a synthetic probe, so the calls are neither logged nor sampled again. It can be an external agent on the host instead. The portraits use the Usage Insights model unless the portraits page sets its own, which applies only to the gateway. Three accounts are analysed at a time.

## Labels

Besides the day's topics, the model gives each account up to six short **labels** about the account itself: who it is (`student`, `researcher`), how it uses the gateway (`agentic coding`, `batch pipeline`), and its main field (`rust`, `data science`). It sees the previous labels and keeps those that still hold, so they stay stable from day to day.

An account's current labels are those of its latest portrait. The Users list shows them beside each account's tags, as dashed violet chips, and the portraits page shows them on every card and lets you search them.

Labels aren't user tags. They carry no limits, nothing reads them to decide anything, and the portraits never add, change or remove a tag. Like the portraits, only administrators see them.

Each portrait row has one of these statuses:

| Row status | Meaning |
|---|---|
| `ok` | The model's portrait, summary, topics and risk are stored. |
| `no_content` | The account had no stored prompts that day (full-content logging off, or only embeddings). Only its stats are stored, and the model is not called. |
| `error` | The model call failed or its answer was not usable. `error` says why. A sweep tries again after 30 minutes, at most 3 attempts in all. |

To run a sweep yourself, use **Portray this day now** on the portraits page. It sweeps any of the last 31 days in the background and also retries accounts that ran out of attempts. With **Rewrite existing portraits**, it writes every account over the line again. Only one sweep runs at a time. Settings changes and manual runs are recorded in the audit log.

## Past month

At the top of an account's **Daily portraits**, **Past 30 days** sums up the latest 30 UTC days, today included:

- **The numbers.** Active days, spend and requests come from `user_daily_cost`, so they count every day, including those under the portrait line. The days with a portrait give the rest: how many there are, the days at each risk level, the topics with the number of days each came up, and the top models.
- **A model-written summary.** **Summarize** sends the period's daily portraits to the analysis model and shows its answer: an overview of the period, a few bullets on its main projects and changes, an overall risk level and the concerns behind it. Each portrait contributes its day's stats, summary, topics, risk and concerns, along with the latest portrait of who the account is. The model never reads the account's requests here, only what the daily portraits already say.

A summary is written only when you ask for one, and you wait for it, so the call gets the same time limit as **Usage Insights → Analyze**: 55 seconds through the gateway, 100 through an agent. It runs on the same engine as the daily portraits, and works whether or not the sweep is on. An account with no portrait with content in the period can't be summarized.

An account keeps one summary (`user_portrait_summaries`), and **Rewrite summary** replaces it. A failed call keeps the earlier one. When portraits are written after the summary, the block says how many, so you can tell it's out of date. Each written summary is recorded in the audit log (`user_portraits_month_summary`). Like the portraits, a summary is deleted with its account.

## Settings

You edit these on the portraits page; each is a `site_settings` row:

| Key | Default | Meaning |
|---|---|---|
| `user_portraits_enabled` | `false` | Portray accounts |
| `user_portraits_min_daily_cost` | `1.0` | The spend in a UTC day (USD) at which an account is portrayed |
| `user_portraits_max_users` | `100` | The most accounts portrayed per day (1–1000), biggest spenders first |
| `user_portraits_model` | unset | The analysis model for the portraits; unset uses the Usage Insights model |

## Reference

| What | Where |
|---|---|
| The sweep | `apps/backend/serving/admin/user_portraits.py` |
| The past month | `apps/backend/serving/admin/user_portrait_summaries.py` |
| Admin endpoints | `GET/PUT /admin/user-portraits/settings`, `GET /admin/user-portraits/runs`, `GET /admin/user-portraits?day=`, `GET /admin/user-portraits/users/{user_id}`, `GET /admin/user-portraits/users/{user_id}/days`, `GET/POST /admin/user-portraits/users/{user_id}/month`, `GET /admin/user-portraits/labels?user_ids=`, `POST /admin/user-portraits/run` (`apps/backend/serving/servers/routers/admin/user_portraits.py`) |
| Tables | `user_portraits`, `user_portrait_runs` (revision `0034_user_portraits`); `user_portrait_summaries` (revision `0035_user_portrait_summaries`) |
| Dashboard | `apps/frontend/src/components/features/admin/UserPortraitsTab.tsx`; an account's panel: `apps/frontend/src/app/dashboard/admin/users/UserPortraitsPanel.tsx`, `UserPortraitMonth.tsx` |
