# Accounting Currency

Read this page if you run a gateway and want to know how it counts money: which currency its ledger uses, how it charges a request, what callers see about cost, and how to move the ledger from USD to CNY.

Every gateway starts with a USD ledger, and most never change it. If you never migrate, you keep USD and your API responses carry no currency fields.

To count model prices, charges and quotas in CNY instead, you run an offline, audited migration. After it, the currency is fixed for good: editing the site configuration or restarting the gateway won't change it.

## How amounts are kept

Every rule that depends on the currency lives in one place, `serving.accounting.AccountingPolicy`. Code asks the policy instead of comparing currency codes. The table shows what differs between the two ledgers.

| | USD ledger (default) | CNY ledger |
|---|---|---|
| Ledger columns | the `*_usd` columns | the native `*_amount` columns (`NUMERIC(24, 12)`) |
| `*_usd` columns | the ledger itself | USD equivalents at the fixed rate, kept by the `accounting_sync_amounts` triggers |
| Arithmetic of a charge, a gate and a reservation | binary floats | exact decimals of the configured prices |
| One counter or reservation increment rounds to | `0.000001` (half away from zero) | `0.000000000001` (half away from zero) |
| Request log `cost_usd` | `DECIMAL(12, 8)` | the USD equivalent of `cost_amount` |
| Flat estimate, reservation ceiling, per-request ceiling | `0.01`, `5`, `1000` USD | the same USD constants at the fixed rate |

The gateway computes a request's cost once, from its prices and usage, and rounds it only where it's counted. That's why sub-cent token prices add up exactly on a CNY ledger.

CNY amounts are never converted to USD and back. The `*_usd` equivalents are derived one way only, for the contracts that promise USD.

The rate (`usd_to_currency_rate`, CNY per USD) is fixed when you migrate, together with the date and source you record. It isn't a live exchange rate, and recorded amounts are never re-read at another rate.

## Model prices

A model's or route's `pricing` and `pricing_schedule` are in the currency its `pricing_currency` names (default `USD`). Token prices are per million tokens, `request` is per request and `image` is per image.

- A price in the ledger currency is charged as written.
- A USD price on a CNY ledger is converted at the fixed rate.
- Any other combination, such as a CNY price on a USD ledger, is refused.

Automatic DeepSeek prices are never converted either. A USD ledger reads them from the [English pricing page](https://api-docs.deepseek.com/quick_start/pricing/), a CNY ledger from the [Chinese pricing page](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/), and a price snapshot in a currency other than the ledger's is refused. See [Automatic DeepSeek prices](adding-models.md#automatic-deepseek-prices).

## API contracts

One rule holds everywhere: a `*_usd` field always means USD, whatever the ledger. What else a response carries depends on the ledger:

- USD ledger: responses have no `currency` field and no native amounts. A budget refusal (429) adds `X-Accounting-Currency: USD` and `X-RateLimit-Cost-Currency: USD`, which give the unit of the `X-RateLimit-*-Cost` headers.
- CNY ledger: responses add exact native amounts with `currency` beside their USD fields (`cost`, `quota`, `spent`, `remaining`, `daily_limit`, `budget_daily`, `usage_today` and the like), and the `*_usd` fields carry USD equivalents. The model catalog adds `prices` and `currency`; its `pricing` stays USD.
- Writes: send a native amount with the ledger `currency`, for example `{"budget_daily": "50", "currency": "CNY"}`. `budget_daily_usd` still means USD. Another currency, or both a native amount and its USD alias, is refused.

Some contracts stay in USD on every ledger, so clients such as new-api, one-api, sub2api and the cloud agent keep working unchanged: the OpenAI-compatible billing endpoints (`/v1/usage`, `/v1/dashboard/billing/*`), `/internal/agent-grants/{id}/usage` (`spent_usd`), batch `cost_usd`, `upstream_cost_usd`, RouteWise budgets and diagnostics, and the `X-RateLimit-*-Cost` headers. Provider balances keep their provider's units.

The role default quotas (`user_daily_quota_<role>`) are stored in USD, but on a CNY ledger Admin shows and accepts them in CNY. `GET /site-config` reports `accounting.currency`. The console shows the amounts the API supplies and never converts or relabels them.

## Charging

Every request is charged at one billing point, in the ledger currency, through one spend ledger. That covers chat completions, Responses, Anthropic `/v1/messages`, embeddings, the console playground, batches, inference grants and requests made on behalf of another user.

A request goes through three steps:

1. **Admission** checks the API key's budgets, then its project's budgets, then the account's daily and monthly quotas.
2. It **reserves** an estimate between the flat minimum and the reservation ceiling.
3. When it finishes, the **cost** goes to the account, key and project counters.

A failed or cancelled request is charged what the billing point recorded, or nothing if it produced no billable usage.

When the client or the request timeout cuts a stream off, the request is still charged for what the upstream already did. That includes text a processor stripped from the stream, such as `<think>` blocks.

Hidden reasoning needs a floor, because the gateway can't see it. Examples are Anthropic thinking, or the reasoning an OpenAI-compatible upstream does without streaming it. After reasoning the stream didn't show, a cut-off stream is charged at least what the upstream can have generated: the output cap the gateway sent or, if lower, `HIDDEN_REASONING_TOKENS_PER_SECOND` (**Admin → Settings → Routing**, 2,000 by default) for each second since the request went upstream.

A stream that runs to its end is charged the usage the upstream reports, so a route that hides reasoning needs `include_usage_in_stream`. [Authentication and quota](../developer/architecture.md#2-authentication-and-quota) gives the rules.

The design record {download}`2026-11-01-projects-and-api-keys-design.md <../agents/specs/2026-11-01-projects-and-api-keys-design.md>` describes projects, multiple API keys and per-key budgets. [User tags](user-tags.md) can lower an account's quotas further.

## Cost and quota in each response

Callers don't need to poll a balance endpoint after each call. A response from `/v1/chat/completions`, `/v1/responses` or `/v1/embeddings` says in its `usage` what the request was charged and how much the caller may still spend. A chat stream says it in its usage chunk, and a Responses stream in its `response.completed` event.

```json
"usage": {
  "prompt_tokens": 1000,
  "completion_tokens": 500,
  "total_tokens": 1500,
  "cost_usd": 0.002,
  "quota": {
    "scope": "account",
    "window": "day",
    "quota_usd": 10.0,
    "spent_usd": 2.502,
    "remaining_usd": 7.498,
    "reset_at": "2026-12-01T00:00:00+00:00"
  }
}
```

- `cost_usd` is what the request was charged against the caller's limits, including any structured-output retry the gateway made for it. It is the cost its request log shows, except that a cost above the per-request ceiling is counted, and reported, as the ceiling. A free model's is `0`. A request whose price is unknown has no `cost_usd`.
- `quota` is the caller's tightest limit after this charge: of the key's, the project's and the account's daily and monthly limits, the one with the least left, with the fields of the 429 for that limit. An organization's limit is never reported, and without user authentication there is no `quota`.
- `quota`'s spend is counted the way admission counts it, without the estimates of requests still running. It errs towards counting a cost twice rather than missing it: when requests follow each other closely, a cost written to the counters while this request was admitted can be counted twice. In shared mode it is the counters as read.
- On a CNY ledger, `usage` adds `cost` and `currency`, and `quota` adds `quota`, `spent`, `remaining` and `currency`, as exact native amounts.

The gateway removes cost fields that an upstream put in its own `usage`, such as OpenRouter's `cost` or another gateway's `cost_usd` and `quota`. Anthropic `/v1/messages` responses don't carry these fields.

## Shared accounting

In shared mode, reservations and reconciliations are kept in `spend_reservations.amount` and `spend_reconciliations.amount`, in the ledger currency, with USD equivalents. A settlement's digest includes the currency and the rate. A crash reconciliation refuses log rows charged in another currency (`metadata.spend_currency`).

Each process reports protocol `2`, its mode, currency and rate in its `config_instances` capabilities. `python -m serving.shared_spend status` lists a process with an older protocol, or another currency or rate, as `unsupported` (and under `other_policy`). Don't let such a process join the ledger. A process that holds a cost not known to be written can't be sealed for a handoff.

## Migrating to CNY

Migrating happens in two parts: the schema, which every deployment gets, and the conversion, which only you start.

`python -m migrations upgrade` applies `0022_ledger_currency`. It adds the native columns, their triggers, the dashboard rollup's native sum and the audit table, and converts nothing. The previous release keeps running on it, and the database stays a USD ledger. If you're setting up a new CNY deployment, run the steps below before it serves traffic.

`ops/accounting_currency.py` converts the ledger. It issues no DDL and doesn't fetch a rate: you give it a positive `--usd-to-currency-rate`, an ISO `--rate-date` and a nonempty `--rate-source`. It refuses `--apply` unless:

- the schema is at this release's head;
- no other client is connected;
- shared accounting is in `local` mode, with no shared reservations, settlements or reconciliations.

To convert the ledger:

1. Before the maintenance window, choose and record the rate, take a database backup and test the restore, and keep the previous configuration.
2. Stop incoming traffic and drain in-flight requests. Stop every gateway worker, rollup, scheduled job, maintenance process, database console and backup connection, and disable automatic restarts. You have to do this yourself: the command terminates no connection and can't stop a scheduler from opening a new one.
3. Preview, from the repository root:

   ```bash
   PYTHONPATH=apps/backend uv run python ops/accounting_currency.py \
     --currency CNY \
     --usd-to-currency-rate "${ACCOUNTING_RATE:?Set the approved CNY per USD rate}" \
     --rate-date "${ACCOUNTING_RATE_DATE:?Set the approved ISO rate date}" \
     --rate-source "${ACCOUNTING_RATE_SOURCE:?Set the approved rate source}"
   ```

   The preview is read-only. It shows both policies and, for each monetary column, the row counts, the USD total and the proposed native total. Logs and their rollups describe overlapping usage, so reconcile each table on its own.
4. Run the same command with `--apply`. In one serializable transaction it fills every native amount at the rate, records `accounting:policy` and `accounting:migration` in `site_settings` and writes an audit row to `accounting_currency_migrations`. It leaves the `*_usd` values alone. Keep the JSON result and check that `applied` and `migration_complete` are true. Running the same policy again returns `already_applied` and changes nothing; any other policy, including another rate, is refused.
5. Before the gateway starts, declare the currency in `SITE_CONFIGURATION`, for example with `python -m serving.config.manage set SITE_CONFIGURATION '<json>'` in the backend image:

   ```json
   {"schema_version": 1, "distribution": {"id": "<id>"}, "accounting": {"currency": "CNY"}}
   ```

   The declaration alone never migrates a database. Startup refuses a declaration that differs from the ledger (an absent one means USD), an invalid policy, a CNY policy without its completion marker, and a database missing the native columns, triggers or audit table. Once the gateway runs, Admin refuses a currency change.
6. Before reopening traffic, check that `/site-config`, the catalog `prices` and the usage and quota fields carry CNY, and check one controlled request and one quota change against the ledger.

## Compatibility and rollback

Images older than `0022_ledger_currency` know only USD and would charge a CNY tariff as dollars. That can't happen, because none of them starts on this release's database: its compatibility floor, `0030_legacy_orgs_unused` since `0042_drop_legacy_objects`, is later.

If `--apply` fails, it rolls back its transaction. Keep services stopped, fix the cause and run it again with the same inputs.

Once applied, a CNY policy can't be reversed or given another rate in place. To go back, stop every client, restore the pre-migration backup and the previous configuration, and account for the writes accepted after the backup. Never imitate a rollback by editing the declaration or the policy rows, or by applying an inverse rate. No schema downgrade is involved: the downgrade of `0022_ledger_currency` keeps every column.

## Databases built by a distribution

This section is for you if your distribution's own revisions already created these objects, with the same `accounting_sync_amounts` function, columns and triggers. Then:

1. Keep its released revisions (files, ids and parents), so a database that ran them never runs them again.
2. Add one empty merge revision: `down_revision = ("<distribution head>", "0022_ledger_currency")`.
3. Upgrade. `0022_ledger_currency` checks the function digest (`SYNC_FUNCTION_SHA256`), adds only what is missing and converts no amount. It replaces only the `account_quotas` and `organizations` bridge functions, which `0030_legacy_orgs_unused` drops later. It refuses a CNY database whose shared reservations or reconciliations lack native amounts. It doesn't raise the compatibility floor, so the distribution's previous image keeps starting.
4. Keep `accounting.currency` declared in `SITE_CONFIGURATION`.
