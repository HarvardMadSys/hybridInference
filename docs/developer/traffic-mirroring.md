# Traffic mirroring

A **mirror test** compares a second target with what users are served now, on
real traffic, without users seeing it. For a sampled share of one model's
requests, the gateway also sends a copy to the test's target, throws the copy's
answer away, and records both outcomes side by side. The user's answer,
latency, bill and quota come from their own request alone.

```{note}
This release stores and manages mirror tests and reads their results; the
gateway does not copy requests yet. The request path, the console page and
`/v1/messages` follow in later releases, as the
{download}`design record <../agents/specs/2026-12-03-traffic-mirroring-design.md>`
lays out.
```

A test copies to one of four kinds of target:

| To compare | Target |
|---|---|
| A new engine or provider for a model | `{"mode": "route", "model": <source>, "route_id": ...}` on a route given weight `0`, so users never reach it |
| A staging gateway | The same, on the model's staging route at weight `0` |
| Another model | `{"mode": "route", "model": <other>}`, with a `route_id` or without one for a weighted pick among its routes with a weight above `0` |
| Another router | `{"mode": "router", "model": <other>}`: the other model's own router picks, as for its own traffic |

A router target must be a model only administrators may use (required role
`admin`), with its own routes and router: its router learns from the copies,
and must not route anyone's requests on that. A model reserved for an
application (`API_KEY_AUTHORIZATION_RESERVED_MODELS`) serves that
application's users whatever role it requires, so it is never a router target.

## A test

Each test is a `site_settings` row, `traffic_mirror:<test_id>`, holding JSON
that the gateway reads strictly: a row it cannot read never runs, and Admin
lists it so it can be deleted (`serving/config/traffic_mirrors.py`).

| Field | Default | Meaning |
|---|---|---|
| `test_id` | | 1–48 lowercase letters, digits or hyphens, starting and ending with a letter or digit; not `settings` |
| `name`, `notes` | | A label, and free text |
| `source_model` | | The model whose requests are sampled, by its canonical id: an alias is refused |
| `target` | | Where copies go, as above |
| `rate` | | The share of the source's requests sampled, above `0` and at most `1` |
| `sample_by`, `salt` | `conversation`, a new salt | What a sample is: a whole `conversation`, every request of a `caller`, or each `request`. Lowering the rate keeps a subset of the samples, and tests sharing a salt sample the same requests |
| `filters` | every role, `interactive` only | `include_roles`, `exclude_roles`, `exclude_users`, `exclude_projects`, `exclude_organizations`, `research_consent_only`, `stream` (`any`, `stream`, `non_stream`), `source` (`interactive`, `batch`, `any`) and `max_prompt_chars` |
| `caps` | 4, USD 10, none, 300 s | `max_in_flight` copies at once per process (at most 64), `daily_budget_usd` and `daily_requests` per UTC day across processes, `timeout_s` per copy (at most 900). `null` lifts a daily cap |
| `priority` | `lowest` | `lowest` sends copies at the lowest upstream priority, `faithful` at the user's |
| `store_text` | `false` | Keep the prompt and both answers; see [Results](#results) |
| `state` | `stopped` | `running` or `stopped` |
| `expires_at` | 7 days after creation | A running test stops copying at this time, at most 30 days ahead |
| `allow_shared_capacity` | `false` | Accept a target that competes with users' requests; see [Targets](#targets). Copies are then capped at 2 at once per process |

Three settings apply to every test. Only the endpoints below change them; they
are not on the Settings page.

| Setting | Default | Meaning |
|---|---|---|
| `traffic_mirroring_enabled` | off | The kill switch. Off, nothing is copied; the tests and their results are kept |
| `traffic_mirror_max_in_flight` | `8` | Copies one process runs at once, across every test (at most 256) |
| `traffic_mirror_retention_days` | `30` | Days a result is kept (at most 365) |

In-flight caps count per process, so N processes run up to N times as many
copies. A save applies in the process that made it at once and in the others
within about ten seconds. A process that cannot reload the tests for a minute
treats all of them as stopped.

## Targets

A running test is saved only if its target can take copies without competing
with users. The save answers `422`, naming the reason, when:

- the source or target model, or the named route, does not exist, or several of
  the model's routes share the `route_id`;
- an administrator disabled the route or its provider;
- the route sends each request to several endpoints (a hedged route): copy to
  one of them instead;
- the route already serves users' requests (a weight above `0` on a model users
  may use), or shares a provider key, or a self-hosted engine (by host and
  port), with a route that does;
- a router target is a model users may use, or the target names no route and
  its model has none with a weight above `0`.

`allow_shared_capacity` accepts a target that serves users or shares their key
or engine, for a test that must run on production's own capacity: a copy then
holds one of the key's outbound slots, or adds load to the engine, for as long
as it runs. A stopped
test may name any target; the list reports what is wrong with it in
`target_problem`, and a running test whose target stops qualifying (say, the
route is given weight) is listed as inactive, `target_unavailable`.

A saved test also carries `warnings`:

| Warning | Meaning |
|---|---|
| `new_upstream` | The target reaches a host none of the source's live routes uses |
| `staging_target` | The target is a staging route: the staging gateway keeps what it receives under its own retention, beyond this gateway's account deletion |
| `text_not_stored` | `store_text` is set, but this deployment does not store full content |
| `circuit_open` | The target's circuit is open in this process |
| `unpriced_target` | A daily budget is set, but the target has no price, so its copies count as free |

## Starting and stopping

A save that copies more, or elsewhere, than the stored test asks the signed-in
administrator to confirm: it answers `403` with `error_code`
`ADMIN_CONFIRMATION_REQUIRED` until the body carries their `password`, or `""`
when the account confirms with an authenticator code or a fresh single sign-on.
That is starting a test, or running a stopped or expired one again, and for a
running test: another target or source, another sampling unit or salt, a
higher rate, looser filters, a higher or lifted cap, a later expiry, `faithful`
priority, text storage or shared capacity. Turning `traffic_mirroring_enabled`
on and raising either limit ask too. Stopping, deleting, narrowing, editing a
stopped test, switching off and lowering a limit never ask, so `ADMIN_TOKEN`
can always stop mirroring and never start it. Every other check runs first, so
a save that would be refused spends no password attempt.

Saves are optimistic. A save names the `version` it edits in
`expected_version`, or `null` to create a test, and answers `409` if the stored
test changed since. Stopping retries a stop that raced another save.

Saves, stops, deletions and setting changes are audited as
`routing.traffic_mirrors.create`, `.update`, `.stop`, `.delete` and
`.settings`; starting or widening a test, turning mirroring on and raising its
limits are reported as
[dangerous administrator actions](deployment.md#administrator-activity). The
tests and the three settings are in the configuration backup, and restoring
them is a security-relevant change. A restored test that would run must end
within 30 days, as a save requires.

## Results

Each sample leaves one row in `traffic_mirror_results`, never in `api_logs`,
so nothing that bills, rolls up or alerts on requests counts a copy. The row
holds the user's outcome (the *primary* arm) beside the copy's: status,
endpoint, latency, time to first token, tokens, cost, finish reason and error. A
sample the gateway declined to copy (a full cap, a spent budget, a target
backing off) keeps a row too, with a `decline_reason`, so what was dropped
under load stays visible.

The prompt and both answers are kept only when the test sets `store_text` and
the deployment stores full content (`DB_STORE_FULL_CONTENT`), bounded as
request logs are. Otherwise each answer keeps its length and a keyed hash,
enough to count identical answers. Rows are deleted after
`traffic_mirror_retention_days`; deleting a test deletes its results, and an
hourly job removes any left behind an hour later. An account's permanent
deletion removes the rows that name it.

The summary compares the arms over the last 1, 6, 24, 168 or 720 hours, from the
test's creation at the earliest:

- a 2×2 table of outcomes and each arm's success rate, with the paired
  difference and its 95% confidence interval;
- for latency, time to first token, completion tokens, answer length and cost:
  each arm's mean, median, 90th and 99th percentiles, over the samples both
  arms answered, and the paired difference with its 95% confidence interval;
- how many answers were identical, the copies' cost, the declines by reason,
  the copies' statuses, breakdowns by stream mode and endpoint, and a time
  series.

A summary is reused for 20 seconds, one is computed at a time per process, and
one whose query runs past 15 seconds answers `503`.

## Admin API

All behind admin authentication, under `/admin/routing/traffic-mirrors`:

| Endpoint | Purpose |
|---|---|
| `GET` | Every test, whether it copies now (`active`, `inactive_reason`), its warnings, its spend today, and whether this process applied the stored version (`applied_here`); the global settings; unreadable rows |
| `GET` / `PATCH .../settings` | The three global settings; a `PATCH` answers `409` if a setting it changes was changed since it was read |
| `GET` / `PUT .../{test_id}` | Read, create or replace a test |
| `POST .../{test_id}/stop` | Stop a test |
| `DELETE .../{test_id}` | Delete a test and its results, or a row listed as unreadable; deleting again answers `deleted: false` |
| `GET .../{test_id}/summary` | The comparison; `hours` (default `24`) and `refresh` |
| `GET .../{test_id}/pairs` | Samples, newest first, without text: `outcome` (`all`, `both_ok`, `mirror_failed`, `primary_failed`, `both_failed`, `declined`, `aborted`, `incomplete`, `answers_differ`), `hours`, `limit` (up to 200) and the `next_cursor` of the previous page |
| `GET .../{test_id}/pair?request_id=` | One sample, by the user's request id, with its text if any was kept |

An `inactive_reason` is `stopped`, `expired`, `mirroring_disabled`,
`target_unavailable` or `snapshot_stale` (this process has not reloaded the
tests for a minute).
