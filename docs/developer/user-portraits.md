# User portraits (daily scan)

Once a day the gateway can write a short, model-written **portrait** of each account that was active the previous UTC day: who the account appears to be, what it did that day, its topics, and a risk level. Administrators read them in **Admin → Analytics → User portraits**, and each account's recent days in its detail panel under **Daily portraits**.

```{note}
The scan profiles accounts from the text of their requests. It sends a random sample of each active account's user turns to an analysis model every day. It is **off** until an administrator turns it on. A deployment that runs it on real traffic should say so in its privacy policy, and should use a portrait as input to a human decision, not as grounds for automated enforcement. Portraits are deleted with their account.
```

## How a day is scanned

At minute 41 of every hour, one replica checks whether yesterday (UTC) is due: the scan is on, the configured hour has come, and `user_portrait_runs` has no finished run for that day. If it is due, the replica takes an advisory lock and, for the busiest accounts of the day (up to **Accounts per day**):

1. measures the day from `api_logs`: requests, errors, tokens, cost, active hours, sessions, tool calls, top models and clients. Synthetic probes are left out;
2. draws up to 25 random requests with stored content from that day. They are rendered exactly as **Usage Insights** renders them: the client, the system-prompt opener and the user turns, each cut to 600 characters;
3. sends the stats, the sample and the account's previous portrait to the analysis model, which answers in JSON (`portrait`, `summary`, `topics`, `risk`, `concerns`). Handing over the previous portrait lets a portrait be refined from day to day rather than rewritten;
4. stores one `user_portraits` row per account and day.

The analysis model is one this gateway serves. It is called through the gateway's own API, with the **Usage Insights** API key (Admin → Settings → Usage Insights), and is marked as a synthetic probe, so the calls are neither logged nor sampled again. The scan uses the Usage Insights model unless the portraits page sets its own. Three accounts are analysed at a time.

| Row status | Meaning |
|---|---|
| `ok` | The model's portrait, summary, topics and risk are stored. |
| `no_content` | The account had no stored prompts that day (full-content logging off, or only embeddings). Only its stats are stored, and the model is not called. |
| `error` | The model call failed or its answer was not usable. `error` says why. |

The schedule scans each day once. **Scan this day now** on the portraits page scans any of the last 31 days in the background. It writes the accounts that have no portrait yet or whose last attempt failed, or every account with **Rewrite existing portraits**. Only one scan runs at a time. Settings changes and manual runs are recorded in the audit log.

## Settings

All of these are `site_settings` rows, edited on the portraits page:

| Key | Default | Meaning |
|---|---|---|
| `user_portraits_enabled` | `false` | Scan every day |
| `user_portraits_hour_utc` | `2` | The UTC hour from which yesterday is scanned |
| `user_portraits_max_users` | `50` | The most accounts scanned per day (1–500), busiest first |
| `user_portraits_model` | unset | The analysis model for the scan; unset uses the Usage Insights model |

## Reference

| What | Where |
|---|---|
| The scan | `apps/backend/serving/admin/user_portraits.py` |
| Admin endpoints | `GET/PUT /admin/user-portraits/settings`, `GET /admin/user-portraits/runs`, `GET /admin/user-portraits?day=`, `GET /admin/user-portraits/users/{user_id}`, `POST /admin/user-portraits/run` (`apps/backend/serving/servers/routers/admin/user_portraits.py`) |
| Tables | `user_portraits`, `user_portrait_runs` (revision `0034_user_portraits`) |
| Dashboard | `apps/frontend/src/components/features/admin/UserPortraitsTab.tsx` |
