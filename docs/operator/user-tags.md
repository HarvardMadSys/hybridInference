# User tags and the `unattended` tag

A user tag holds a group of accounts to extra limits: daily and monthly cost quotas, a model allowlist and a concurrent-request cap. Members are added by hand or by an automatic rule. Manage tags under **Users → User tags** in the admin console, or through the [admin API](#admin-api).

The built-in `unattended` tag catches accounts active every hour for twelve hours, which is a script, cron job or forgotten agent, not a person. It has no limits until you set some.

## How limits combine

Each member is held to the strictest of its own limit and those of every tag it has:

| Limit | Combines as |
|---|---|
| Daily cost quota | Lowest of the account's and each tag's; an account with none counts as the 1000 USD default. |
| Monthly cost quota | Lowest of the account's (none means no limit) and each tag's. |
| Concurrent requests | Lowest of the account's cap (its override, else its role's) and each tag's, even for an unlimited role. Applies to each concurrency budget separately: ordinary requests, concurrency-exempt models and token counting. |
| Models | Only models on every tag's allowlist, on top of the usual role, model, key and project checks. No allowlist allows all; allowlists with nothing in common allow none. |

Tags only narrow, so they never conflict; to give a group more, raise the accounts' own limits.

The limits cover API keys, cloud-agent inference grants, requests made on a user's behalf (`X-On-Behalf-Of`) and the console playground; batch work obeys quotas and allowlists but uses the batch scheduler's per-role concurrency. `/v1/models` and console pickers hide disallowed models, and `GET /v1/key` shows the tag's concurrency cap. Changes apply within 30 seconds in every process.

Amounts are in the [ledger currency](accounting.md). A write states the currency it was read in and is refused (409) if the ledger currency has changed since. A quota in a currency the ledger has no rate for is enforced as 0 until re-entered; the console flags such a tag.

## The automatic rule

A rule has a window of *N* hours (1–168) and a threshold of *K* active hours (1–*N*); `unattended` defaults to 12 of 12. Every ten minutes a job tags each account with at least one `api_logs` row in at least *K* of the last *N* rolling hours. Rows written by batch jobs don't count, and service accounts never match (add the tag by hand to limit one). One replica runs it at a time, under a PostgreSQL advisory lock.

**Preview matches** shows whom an unsaved rule would catch (*1 of 6* catches anyone active in the last six hours); **Run rule now** runs it immediately.

The rule only adds members, never removes them: requests refused by the tag aren't logged, so removal would free the very accounts it stopped. Removing a ruled tag from an account keeps the membership as `dismissed`, with no limits, until the account's requests since then match again. The × on a struck-through tag forgets the dismissal; adding the tag by hand makes the membership manual.

## Admin API

Endpoints need admin authentication (a console session or `ADMIN_TOKEN`); writes are audited as `user_tag.*`.

| Method and path | What it does |
|---|---|
| `GET /admin/user-tags` | All tags with limits, rule and member counts, built-in first. |
| `POST /admin/user-tags` | Create a tag: `name` (lowercase letters, digits, `-` and `_`, starting with a letter or digit, at most 32), `description`, the limits and the rule. |
| `PATCH /admin/user-tags/{name}` | Change the fields sent; `null` clears a limit. |
| `DELETE /admin/user-tags/{name}` | Delete a tag and its memberships; the built-in tag returns 409 (turn its rule off instead). |
| `GET /admin/user-tags/{name}/members` | Memberships, applied first; repeatable `source` filters by `manual`, `auto` or `dismissed`. |
| `POST /admin/user-tags/{name}/members` | Add accounts: `{"user_ids": [...]}`; unknown ids are reported, not refused. |
| `DELETE /admin/user-tags/{name}/members/{user_id}` | Remove the tag (kept as dismissed under a rule). |
| `GET /admin/user-tags/{name}/preview` | Accounts the rule matches now; `window_hours` and `min_active_hours` try unsaved bounds. |
| `POST /admin/user-tags/{name}/detect` | Run the rule now (409 when it is off). |

Tag fields: `quota_daily_cost` and `quota_monthly_cost` (with `currency`), `max_concurrent_requests`, `allowed_models` (canonical ids; aliases resolve), `auto_enabled`, `auto_window_hours` and `auto_min_active_hours`. `GET /admin/users` filters by `tag=<name>`; `GET /admin/users/{id}/detail` returns `tag_memberships` and the combined `tag_limits`.

## Storage

Migration `0023_user_tags` adds two tables and seeds `unattended`:

- `user_tags`: one row per tag, with limits (`NULL` for none), rule and `system` for built-in tags.
- `user_tag_members`: `(user_id, tag)` with `source`, `assigned_at` and `assigned_by` (an administrator's user id, or `NULL` for the rule), deleted with its account or tag.
