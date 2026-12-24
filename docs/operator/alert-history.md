# Alert history

Alert history records what alerting did (breaches, recoveries, decisions not to notify, delivery attempts and results, admin test notifications) so you can see why an alert didn't arrive or arrived twice. It covers the gateway's own `alert_slack()` alerts and whatever an external status monitor submits to the [ingestion endpoint](#ingestion-api). People and agents read it through a scoped, read-only API.

History never changes what is sent, with one exception: concurrency, credential and client-error alerts are held for the [daily alert report](deployment.md#daily-alert-report), which is built from history. Without history they page as before.

## What "kept" means

History is best effort. Facts wait in a bounded in-memory buffer until a background writer commits them to PostgreSQL, so a crash, a slow shutdown or a long database outage loses some. Refused facts are counted into a `history_gap` record, which can be lost too. Every read response therefore says `completeness: best_effort`, `unknown_gaps_possible: true` and `late_arrivals_possible: true`.

History starts the first time the gateway runs with a database and capture on; earlier channel messages aren't imported. Nothing deletes it on a timer, so plan capacity and backups, and see [Erasure](#erasure).

## Turning it off

Without a database (`DB_ENABLED=false`) nothing is recorded and the read API returns "not configured". With one, `ALERT_HISTORY_ENABLED` decides; credentials only control who may read and which sources may submit. Set these under **Settings → Alerts** in the admin console, or in the environment:

| Setting | Default | Meaning |
|---|---|---|
| `ALERT_HISTORY_ENABLED` | `true` | Capture backend history and accept source submissions. Needs a restart. |
| `ALERT_HISTORY_DEPLOYMENT_ID` | `default` | Deployment id on every row, used to scope readers. Needs a restart. |
| `ALERT_HISTORY_READ_CREDENTIALS` | empty | JSON list of read-only credentials (see [Credentials](#credentials)). |
| `ALERT_HISTORY_WRITER_CREDENTIALS` | empty | JSON list of source credentials. |

A stored `ALERT_HISTORY_ENABLED` wins over the environment; the default is never stored. `false`, `0`, `no` or `off` turns capture off, and so, with a warning, does a blank value or a non-boolean environment value. A non-boolean stored value is ignored with a warning.

With capture off, stored history stays readable, status shows the backend as `disabled`, and the ingestion endpoint returns `404` even to a valid writer. Each record's environment comes from `DEPLOYMENT_ENV`, or is inferred from `BASE_URL` as for alert cards.

History lives in `alert_history_sources` and `alert_history_events`. Each gateway process uses up to four extra PostgreSQL connections in a separate pool, writes its source row every 30 seconds plus one row per fact, and needs about 10 seconds at shutdown (see [Buffer, writer and shutdown](#buffer-writer-and-shutdown)). If the database is down, history waits; the gateway still starts and alerts.

## What a record holds

Each fact is one row: source identity (`source`, `source_namespace`, `source_instance_id`, `process_id`), deployment and environment; `occurred_at` (source clock) and `recorded_at` (database clock at commit); `kind`, alert type, redacted alert key, rule id and `rule_version` (a hash of the rule configuration); allowlisted `facts`; and for decisions and deliveries the reason, channel, outcome, error code and duration. Delivery attempts add a redacted snapshot of the rendered message.

The kinds are `condition_triggered`, `condition_ended`, `notification_decision`, `suppression_summary`, `delivery_attempt`, `delivery_result`, `resolution_retry_terminated`, `history_gap` and `history_conflict` (written only by the store). A backend `condition_ended` has `end_basis` `observed_healthy` (the metric cleared) or `no_samples` (the stale sweep closed it for lack of data).

A delivery outcome is `accepted` (the channel confirmed; for WeCom, HTTP 2xx and `errcode == 0`), `rejected` (an explicit refusal), `not_sent` (nothing went out) or `unknown` (it may have been sent, as after a timeout or cancellation). An attempt without a result reads as `unknown`.

### What is never kept

Only allowlisted fields are copied (counts, rates, thresholds, provider, model and endpoint labels, stable reasons); anything else, such as upstream error text, request paths, IP addresses or request ids, is dropped and listed in `limitations` as `omitted:<field>`. Kept strings are also scrubbed of credentials, tokens, URL paths, e-mail and IP addresses and long opaque runs, recorded as `redacted:<field>`. Ingestion redacts again regardless of the source.

Account identifiers are never stored in the clear: `cost_overrun:<user>:<day>` becomes `cost_overrun:[subject]:<day>`, with the account's erasure-fence digest in `subject_digests`. Without a fence secret the digest isn't kept either, and the record says `subject_unfenced`.

### Episodes

A backend episode is one breach as one process saw it, from the first breached evaluation to the observation that ended it. Workers don't merge episodes or close each other's. Retries of a failed recovery card attach to the ended episode; a new breach opens a new episode and ends those retries (`resolution_retry_terminated`, `superseded_by_new_episode`).

- A decision not to notify is recorded once per episode and reason; repeats are counted in non-overlapping 30-second windows (`suppression_summary` with `count`, `bucket_start`, `bucket_end` and first and last times).
- A firing held for the daily report is recorded as `report_only_client_error`, `report_only_concurrency` or `report_only_credential`.
- A breach its producer held back (for example by policy or cooldown) is still recorded with that decision.
- Admin test notifications have `origin: test`, link to their audit row by `test_id` (`audit_ref`) and open no episode.

## Reading

Admins use their login or `ADMIN_TOKEN`; agents use a scoped reader token. Every endpoint is read-only.

| Endpoint | Returns |
|---|---|
| `GET /admin/alert-history/status` | One entry per source and target environment (see [Status](#status)); admins also see the answering worker's buffer under `this_process`. |
| `GET /admin/alert-history/events` | Events that occurred in `[since, until)` (default the last 24 hours, at most 7 days per query), filtered by `source`, `source_namespace`, `deployment_id`, `target_environment`, `kind`, `alert_type`, `model_id`, `endpoint_id`, `channel`, `outcome`, `origin`. |
| `GET /admin/alert-history/episodes/{episode_id}` | One backend episode's records. |
| `GET /admin/alert-history/source-incidents/{source}/{incident_id}?source_namespace=…` | A source incident across its generations. |
| `GET /admin/alert-history/request-evidence/{request_id}` | Time, model, endpoint, status code, latency and error class of a request referenced by a record in your scope. |

Pages hold at most 200 records (default 50 for events, 200 for timelines), keyed on `(recorded_at, record_id)` behind an opaque cursor.

Don't treat the API as a change feed. `recorded_at` is the insert time, not commit order, so a record that commits after your cursor passed its `recorded_at` never appears on a later page. To collect a window completely, rescan its `occurred_at` range and deduplicate by `record_id`; even that misses records that arrive arbitrarily late. Sort by `occurred_at` for display.

Timelines also return a `summary` of the whole timeline in your scope (`records`, `generation_count`, `trigger_recorded`, `end_recorded`) and up to 100 `generations` (`generations_truncated` beyond). `end_recorded: false` only means no end record was committed yet.

If the database can't be read, list endpoints return `503 history_unavailable` and status says `database: unavailable`, never an empty history. Request evidence waits for any erasure of the request's owner and finds nothing afterwards; request logs have their own retention, so evidence can expire before the alert record.

### Status

`sources` has one entry per `(source, source_namespace, target_environment)` that is configured or has reported:

- `connection`: `reporting` (last report within `stale_after_sec`), `stale`, `never_reported`, `disabled` (capture off), or `unknown` (database unreadable);
- `stale_after_sec`: 180 for the backend (which reports every 30 seconds), else the writer credential's value;
- `first_recorded_at`, `last_recorded_at`, `last_successful_write_at` and `last_report_at`;
- `instance_count` (a lower bound when `instance_count_is_floor`), the 20 most recent `instances`, and `instances_truncated`. An instance is `running`, `stopped` (it sent a stop record: a backend shutdown, or a completed invocation with `stop_reason: invocation_complete` and its `lost_at_stop`) or `unknown` (silent with no stop record; it may have crashed).

The response also has `targets_truncated` beyond 200 targets, and `known_gaps`: up to 50 gap and conflict records from the last 7 days, with `known_gaps_truncated` and a pointer to the events endpoint.

## Credentials

Credential lists store only each token's SHA-256. Keep the token in the consumer's secret store:

```bash
TOKEN="ahw_$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf %s "$TOKEN" | sha256sum   # the 64 hex digits go into "sha256"
```

A reader credential fixes what its token may read:

```json
[{"id": "agent-readonly-1",
  "sha256": "<64 hex digits>",
  "deployment_ids": ["example-deployment"],
  "target_environments": ["production"],
  "expires_at": "2027-01-31T00:00:00Z"}]
```

A writer credential fixes the identity of everything its token submits:

```json
[{"id": "monitor-writer-1",
  "sha256": "<64 hex digits>",
  "source": "status_monitor",
  "source_namespace": "example-monitor",
  "deployment_id": "example-deployment",
  "target_environments": ["production", "staging"],
  "stale_after_sec": 1800,
  "expires_at": "2027-01-31T00:00:00Z"}]
```

`stale_after_sec` is optional (default 180, 60 to 86400): set it to the reporting interval plus a margin, or a source that reports every 20 minutes shows `stale` between runs.

- Tokens shorter than 32 characters are refused, and `expires_at` needs an explicit offset.
- `source: backend` is reserved for the gateway.
- Ids and hashes are unique across both lists, and credentials for one `(source, source_namespace)` must share a deployment.
- Reader tokens work only on the read endpoints and writer tokens only on ingestion; no other route accepts either.

Saving a list that doesn't parse, or that shares an id or hash with the other list, is refused. A gateway doesn't start with a list in its environment that doesn't parse, unless a valid one is stored.

Credentials fail closed. If a stored list doesn't parse, or a worker's settings snapshot (re-read every 10 seconds) was last confirmed more than 30 seconds ago, no history token is accepted; admins still get in with their own credentials. So a revoked credential stops working everywhere within about 30 seconds.

To rotate, add the new credential beside the old (same `source` and `source_namespace` for a writer), switch the consumer, confirm in status, then remove the old entry. Removing an entry revokes it.

## Ingestion API

```
POST /internal/alert-history/events
Authorization: Bearer <writer token>
Content-Type: application/json
```

A request holds at most 50 events and 256 KiB, each event at most 64 KiB. Only `200` means the batch committed; any other response, or none, means "not known to be saved", so resend the same events with the same ids. The console proxy forwards only this path of `/internal` (see [Public path table](../developer/public-path-table.md)) and adds no authentication. The gateway returns `404` while history is off or no writer is configured.

A minimal request, with one event and the sending instance's status:

```json
{"schema_version": 1,
 "events": [{
  "origin_record_id": "inc:inc_7f3a:g2:triggered",
  "kind": "condition_triggered",
  "occurred_at": "2026-10-26T08:15:30.125Z",
  "target_environment": "production",
  "source_instance_id": "monitor-2026-10-26T08:00:00Z-a1b2"}],
 "source_status": {
  "source_instance_id": "monitor-2026-10-26T08:00:00Z-a1b2",
  "target_environment": "production",
  "observed_at": "2026-10-26T08:15:31.200Z",
  "pending_count": 0}}
```

An event requires `origin_record_id` (1–200 characters of `[A-Za-z0-9._:@/-]`, one per fact, fixed by the source before the first submission), `kind`, `occurred_at` (an RFC 3339 string with an explicit offset, at most 400 days in the past and 5 minutes in the future) and `target_environment` (one of the credential's). Optional fields: `origin` (`live`, `test`), `source_instance_id`, `severity`, `alert_type`, `rule_id`, `rule_version`, `source_event_id`, `source_incident_id`, `generation`, `action_id`, `attempt_id`, `observation_scope`, `model_id`, `endpoint_id`, `end_basis`, `decision_reason`, `count`, `bucket_start`/`bucket_end`, `channel`, `outcome`, `error_code` (a stable code, never free text), `duration_ms`, `facts` (a flat object of at most 32 keys with string, number, boolean or null values), `message` (`title`, `body`, `format`, `format_version`, `redacted`, `truncated`, `omitted_fields`) and `external_ref` (`system`, `ref`).

Any other field is a `422`, including `source`, `source_namespace` and `deployment_id`, as is an identifier containing a credential or an address. Sources can't send request references, since the gateway can't verify who owns them.

Omit `source_instance_id` for a fact a source observes again in later runs, so a replay stays a byte-identical duplicate. Such an event is kept with `association_incomplete: true` and `no_source_instance` in `limitations`.

### Facts

Numbers, booleans and nulls are kept under any well-formed name; strings pass validation up to 500 characters. A string fact is kept only under a recognized name, of one of three kinds:

- Codes: the value must be a lowercase code token, `[a-z0-9][a-z0-9_.:-]{0,99}` (for example `control_plane_rpc`, `stale_result_not_applied`, `manual_reconciliation_required`); anything else under these names is dropped: `action_status`, `action_status_after`, `action_type`, `basis`, `check`, `claim_mode`, `commit`, `commit_state`, `control_plane_action`, `cycle_owner`, `db_kind`, `default_owner`, `delivery_owner`, `end_trigger`, `endpoint_id_omitted`, `error_type`, `gate`, `handoff_outcome`, `incident_key_form`, `incident_state`, `lifecycle_action`, `lifecycle_state`, `mode`, `model_id_omitted`, `notification`, `observation_basis`, `phase`, `previous_state`, `probe`, `producer_source`, `reason`, `record_role`, `recovery_notification`, `region`, `role`, `rule_version`, `source_event_id_form`, `state`, `status`, `store`, `task_name`, `transition`, `transport`, `trigger`, `window`.
- Identifiers: kept as sent, never partly redacted, in the identifier characters `[A-Za-z0-9._:@/-]`, mixed case, at most 200 characters; dropped if they contain an e-mail address, a URL, `bearer`/`authorization`/`password`/`secret`/`api_key` or a known token shape: `monitor_incident_key` (for example `status-monitor:model:Example-Org/Example-Model-1`, `fp:4f2185d2122b562b`).
- Labels: printable, cut to 200 characters, redacted: `alert`, `availability`, `budget`, `endpoint_id`, `first_at`, `first_lost_at`, `hour`, `hourly_spend`, `last_at`, `last_lost_at`, `model`, `over_by`, `provider`, `quota`, `rate`, `spend`, `top_endpoints`, `top_error_types`, `top_providers`, `top_status_codes`.

Other string facts (notes, error messages, prompts, request bodies), and any fact whose name marks a secret, are dropped and listed as `omitted:<name>`. The same rules apply to `source_status.rules_snapshot` (at most 64 keys and 16 KiB). The names follow the status monitor's field inventory; adding one is a contract change on both sides.

### Identity, deduplication and the answer

An event's identity is `(source, source_namespace, origin_record_id)`, the first two from the credential. The server hashes the validated, redacted event's canonical JSON into `payload_digest` (keys sorted, timestamps in UTC microseconds, null and absent fields dropped). The same identity and digest is a duplicate: nothing is written and the original `record_id` comes back. The same identity with another digest is a conflict: the stored fact stays, and the loser is kept as a `history_conflict` row with only its digest and kind. Validation and scope errors fail the whole request; duplicates and conflicts are reported per item.

Derive ids from the source fact, for example `inc:<incident>:g<generation>:triggered` or `act:<action>:a<n>:result`, never from submission time, a per-retry random value or the message text, or retries won't deduplicate.

```json
{"committed": true, "recorded_at": "2026-10-26T08:15:31.402113Z",
 "source": "status_monitor", "source_namespace": "example-monitor",
 "results": [{"index": 0, "origin_record_id": "inc:inc_7f3a:g2:triggered",
              "status": "inserted", "record_id": "…"}],
 "source_status": "recorded"}
```

Errors have the shape `{"error": {"type": …, "message": …}}`:

| Status | `type` | When |
|---|---|---|
| `401` | `unauthorized` | Missing, unknown or expired token |
| `403` | `scope_denied`, `wrong_credential_kind` | A target environment outside the credential, or a reader token |
| `404` | `alert_history_not_configured` | History is off, or no writer credential is configured |
| `408` | `request_timeout` | The body did not arrive within 10 seconds |
| `413` | `payload_too_large` | The body is over 256 KiB |
| `415` | `unsupported_media_type` | The body is not `application/json` |
| `422` | `invalid_request` | Invalid or unparseable body, JSON nested deeper than 16 levels, a string that is not valid Unicode (half of a surrogate pair without the other half, such as a lone `\ud800` escape), or an event over 64 KiB. `error.details` gives the index, field path and code, never the submitted value |
| `429` | `too_many_requests` | Too many concurrent submissions |
| `503` | `history_unavailable`, `history_auth_unavailable` | The batch could not be committed, or credentials cannot be verified. Both include `Retry-After`; resend the same body |

Sources bound their retries by their own budget and report what they gave up on as a `history_gap`.

### Source status

`source_status` is the sending instance's heartbeat and may be sent with empty `events`. It requires `source_instance_id`, `target_environment` and `observed_at`; `release_id`, `started_at`, `sync_watermark`, `pending_count`, `pending_reported_at`, `dropped_count`, `last_error_code`, `rules_snapshot_hash` and `rules_snapshot` (flat, like `facts`) are optional. Stored timestamps never move backwards, and the API shows the snapshot as last reported, not live.

A short-lived producer (one cron run, RPC or alarm) should close its instance in its final status so it reads as `stopped`, not a crashed `unknown`: send `stopped_at` (RFC 3339 with an offset), `stop_reason: "invocation_complete"` and `lost_at_stop` (0 to 10^9, the records it knows it lost).

- Send all three or none, and only with `pending_count: 0`; otherwise it's a `422`.
- `stopped_at` may not precede `started_at` or lie more than 5 minutes ahead.
- Only a committed `200` with `source_status: "recorded"` confirms the stop.

Example lifecycle event:

```json
{"schema_version": 1, "events": [{
  "origin_record_id": "inc:inc_7f3a:g2:triggered",
  "kind": "condition_triggered",
  "occurred_at": "2026-10-26T08:15:30.125Z",
  "target_environment": "production",
  "source_instance_id": "monitor-2026-10-26T08:00:00Z-a1b2",
  "source_incident_id": "inc_7f3a", "generation": 2,
  "observation_scope": "model", "alert_type": "model_unavailable",
  "severity": "error", "rule_id": "model_probe", "rule_version": "3",
  "model_id": "example-model-1",
  "facts": {"failed_probes": 3, "probe_window_sec": 180}}]}
```

Example delivery result:

```json
{"schema_version": 1, "events": [{
  "origin_record_id": "act:act_91:a1:result",
  "kind": "delivery_result",
  "occurred_at": "2026-10-26T08:15:31.010Z",
  "target_environment": "production",
  "source_incident_id": "inc_7f3a", "generation": 2,
  "action_id": "act_91", "attempt_id": "act_91:1",
  "channel": "wecom", "outcome": "rejected",
  "error_code": "wecom_errcode_45009", "duration_ms": 412}]}
```

## Buffer, writer and shutdown

Each process queues at most 2,000 records or 8 MiB; a full buffer refuses new records. The writer flushes up to 50 records or 256 KiB every second, backs off 1 to 30 seconds (with jitter) on failure, and drops and counts a single unwritable record without failing its batch. The 30-second heartbeat's pending snapshot (`pending_count`, `pending_bytes`, `oldest_pending_at`) describes what stays queued after the batch written with it.

After the producers stop, shutdown waits up to 5 seconds for tasks still in or entering the alert path (request handlers, detached circuit-breaker and health-route alert tasks, scheduler jobs, sends awaiting a result), then gets 5 more seconds to write open summary windows, drain the buffer, write the stop record and close the pool. Anything left is logged, counted in `lost_at_stop` and lost, so give the process manager a stop timeout of about 10 seconds. Each new process is a new source instance; one with no stop record shows as `unknown`.

## Erasure

Hard-deleting an account deletes every history row whose `subject_digests` include it, in the transaction that sets its erasure fence. Every history write checks the fence in its own transaction, so no record about an erased account is written afterwards, and writes during an erasure wait for it. Backups and restores treat history like any other table.

## Limitations

- Buffers, open episodes and summary windows live in each worker's memory and are lost on a crash.
- The suppression summary has no metric peak: the alert path sees decisions, not the metric.
- There is no commit-ordered feed; rescan and deduplicate by `record_id` (see [Reading](#reading)).
- Request references are kept only for an authenticated caller, and only with a fence secret.
