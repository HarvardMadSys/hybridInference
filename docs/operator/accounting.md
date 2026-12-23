# Accounting Currency

The gateway keeps prices, charges and quotas in one ledger currency. It starts in USD, with no currency fields in API responses. Switching to CNY takes an offline, audited migration, after which the currency is fixed for good.

## How amounts are kept

| | USD ledger (default) | CNY ledger |
|---|---|---|
| Ledger columns | the `*_usd` columns | the native `*_amount` columns (`NUMERIC(24, 12)`) |
| `*_usd` columns | the ledger itself | USD equivalents at the fixed rate, kept by the `accounting_sync_amounts` triggers |
| Arithmetic of a charge, a gate and a reservation | binary floats | exact decimals of the configured prices |
| One counter or reservation increment rounds to | `0.000001` (half away from zero) | `0.000000000001` (half away from zero) |
| Request log `cost_usd` | `DECIMAL(12, 8)` | the USD equivalent of `cost_amount` |
| Flat estimate, reservation ceiling, per-request ceiling | `0.01`, `5`, `1000` USD | the same USD constants at the fixed rate |

CNY amounts are never converted to USD and back; `*_usd` equivalents are derived one way. The rate (`usd_to_currency_rate`, CNY per USD) is fixed at migration with the date and source you record, not a live exchange rate.

## Model prices

`pricing` and `pricing_schedule` are in the model's or route's `pricing_currency` (default `USD`): tokens per million, `request` per request, `image` per image. Ledger-currency prices are charged as written, USD prices on a CNY ledger are converted at the fixed rate, and anything else is refused.

Automatic DeepSeek prices are never converted: a USD ledger reads the [English pricing page](https://api-docs.deepseek.com/quick_start/pricing/), a CNY ledger the [Chinese one](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/), and a snapshot in another currency is refused. See [Automatic DeepSeek prices](adding-models.md#automatic-deepseek-prices).

## API contracts

A `*_usd` field always means USD.

- USD ledger: no `currency` field and no native amounts. A budget refusal (429) adds `X-Accounting-Currency: USD` and `X-RateLimit-Cost-Currency: USD`, the unit of the `X-RateLimit-*-Cost` headers.
- CNY ledger: responses add exact native amounts with `currency` beside the USD fields (`cost`, `quota`, `spent`, `remaining`, `daily_limit`, `budget_daily`, `usage_today` and the like). The model catalog adds `prices` and `currency`; `pricing` stays USD.
- Writes send a native amount with the ledger `currency`, for example `{"budget_daily": "50", "currency": "CNY"}`; `budget_daily_usd` still means USD. Another currency, or both a native amount and its USD alias, is refused.

These stay in USD on every ledger, for clients such as new-api, one-api, sub2api and the cloud agent: the OpenAI-compatible billing endpoints (`/v1/usage`, `/v1/dashboard/billing/*`), `/internal/agent-grants/{id}/usage` (`spent_usd`), batch `cost_usd`, `upstream_cost_usd`, RouteWise budgets and diagnostics, and the `X-RateLimit-*-Cost` headers. Provider balances keep their provider's units.

Role default quotas (`user_daily_quota_<role>`) are stored in USD, but Admin shows and takes them in CNY on a CNY ledger. `GET /site-config` reports `accounting.currency`.

## Charging

Every request (chat, Responses, Anthropic `/v1/messages`, embeddings, playground, batches, inference grants, on-behalf requests) is charged at one billing point:

1. **Admission** checks the API key's budgets, then its project's, then the account's daily and monthly quotas.
2. The request **reserves** an estimate between the flat minimum and the reservation ceiling.
3. When it finishes, its **cost** goes to the account, key and project counters.

A failed or cancelled request pays what the billing point recorded, or nothing; a cut-off stream pays for what the upstream did, including stripped `<think>` blocks. A non-streamed request cut off by the client or the gateway's timeout after it went upstream, embeddings included, pays for its estimated input.

The gateway can't see hidden reasoning (Anthropic thinking, or reasoning an OpenAI-compatible upstream doesn't stream), so a stream cut off after it is charged at least the output cap the gateway sent or, if lower, `HIDDEN_REASONING_TOKENS_PER_SECOND` (**Admin → Settings → Routing**, 2,000 by default) per second since the request went upstream. A completed stream pays the usage the upstream reports, so routes that hide reasoning need `include_usage_in_stream`. See [Authentication and quota](../developer/architecture.md#2-authentication-and-quota).

Per-key and per-project budgets: {download}`2026-11-01-projects-and-api-keys-design.md <../agents/specs/2026-11-01-projects-and-api-keys-design.md>`. [User tags](user-tags.md) can lower quotas further.

## Cost and quota in each response

`/v1/chat/completions`, `/v1/responses` and `/v1/embeddings` report the charge and remaining quota in `usage` (for streams, in the usage chunk or `response.completed` event).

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

- `cost_usd` is the charge, including any structured-output retry, as the request log shows it, but capped at the per-request ceiling. Free models report `0`; unknown prices omit it.
- `quota` is the key, project or account limit (daily or monthly) with the least left after this charge, with that limit's 429 fields. Organization limits are never reported; without user authentication there is no `quota`.
- `quota` counts spend as admission does, without running requests' estimates; back-to-back requests may count a cost twice, never miss one. In shared mode it is the counters as read.
- On a CNY ledger, `usage` adds `cost` and `currency`, and `quota` adds `quota`, `spent`, `remaining` and `currency`.

Upstream cost fields in `usage` (OpenRouter's `cost`, another gateway's `cost_usd` and `quota`) are stripped. Anthropic `/v1/messages` responses have none.

## Shared accounting

In shared mode, `spend_reservations.amount` and `spend_reconciliations.amount` are in the ledger currency, settlement digests cover currency and rate, and crash reconciliation refuses log rows charged in another currency (`metadata.spend_currency`).

`python -m serving.shared_spend status` lists a process with an older protocol (current is `2`) or another currency or rate as `unsupported` (and under `other_policy`); don't let it join the ledger. A process holding a cost not known to be written can't be sealed for a handoff.

## Migrating to CNY

`python -m migrations upgrade` applies `0022_ledger_currency`, which adds the native columns, their triggers, the dashboard rollup's native sum and the audit table but converts nothing; the previous release keeps running and the ledger stays USD. The conversion happens only when you run `ops/accounting_currency.py`. For a new CNY deployment, do it before serving traffic.

The tool issues no DDL and fetches no rate: you pass a positive `--usd-to-currency-rate`, an ISO `--rate-date` and a nonempty `--rate-source`. It refuses `--apply` unless the schema is at this release's head, no other client is connected, and shared accounting is in `local` mode with no shared reservations, settlements or reconciliations.

1. Before the maintenance window, choose and record the rate, back up the database and test the restore, and keep the previous configuration.
2. Stop traffic and drain in-flight requests. Stop every gateway worker, rollup, scheduled job, maintenance process, database console and backup connection, and disable automatic restarts; the tool closes no connections itself.
3. Preview, from the repository root:

   ```bash
   PYTHONPATH=apps/backend uv run python ops/accounting_currency.py \
     --currency CNY \
     --usd-to-currency-rate "${ACCOUNTING_RATE:?Set the approved CNY per USD rate}" \
     --rate-date "${ACCOUNTING_RATE_DATE:?Set the approved ISO rate date}" \
     --rate-source "${ACCOUNTING_RATE_SOURCE:?Set the approved rate source}"
   ```

   The read-only preview shows both policies and, per monetary column, row counts, the USD total and the proposed native total. Reconcile each table separately, since logs and rollups overlap.
4. Run the same command with `--apply`. In one serializable transaction it fills every native amount, records `accounting:policy` and `accounting:migration` in `site_settings` and writes an audit row to `accounting_currency_migrations`, leaving `*_usd` values alone. Keep the JSON result and check that `applied` and `migration_complete` are true. Rerunning the same policy returns `already_applied`; any other policy or rate is refused.
5. Before the gateway starts, declare the currency in `SITE_CONFIGURATION`, for example with `python -m serving.config.manage set SITE_CONFIGURATION '<json>'` in the backend image:

   ```json
   {"schema_version": 1, "distribution": {"id": "<id>"}, "accounting": {"currency": "CNY"}}
   ```

   The declaration never migrates anything. Startup refuses a declaration that differs from the ledger (none means USD), an invalid policy, a CNY policy without its completion marker, or missing native columns, triggers or audit table.
6. Before reopening traffic, check that `/site-config`, catalog `prices` and usage and quota fields show CNY, and check one controlled request and one quota change against the ledger.

## Compatibility and rollback

Images older than `0022_ledger_currency` would charge CNY as dollars, but none starts on this database: its compatibility floor (`0030_legacy_orgs_unused` since `0042_drop_legacy_objects`) is later.

A failed `--apply` rolls back; keep services stopped, fix the cause and rerun with the same inputs. An applied CNY policy can't be reversed or re-rated in place: to go back, stop every client, restore the pre-migration backup and configuration, and account for writes accepted since. Never fake a rollback by editing the declaration or policy rows or applying an inverse rate. The schema downgrade keeps every column.

## Databases built by a distribution

If your distribution's own revisions already created these objects, with the same `accounting_sync_amounts` function, columns and triggers:

1. Keep its released revisions (files, ids and parents) so they never run twice.
2. Add one empty merge revision: `down_revision = ("<distribution head>", "0022_ledger_currency")`.
3. Upgrade. `0022_ledger_currency` checks the function digest (`SYNC_FUNCTION_SHA256`), adds only what is missing, converts nothing, and replaces only the `account_quotas` and `organizations` bridge functions (dropped later by `0030_legacy_orgs_unused`). It refuses a CNY database whose shared reservations or reconciliations lack native amounts, and doesn't raise the compatibility floor, so the previous image keeps starting.
4. Keep `accounting.currency` declared in `SITE_CONFIGURATION`.
