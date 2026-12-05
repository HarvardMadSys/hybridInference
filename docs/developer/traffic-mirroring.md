# Traffic mirroring

A **mirror test** compares a second target with what users are served now, on
real traffic, without users seeing it. For a sampled share of one model's
requests, the gateway also sends a copy to the test's target, throws the copy's
answer away, and records both outcomes side by side. The user's answer,
latency, bill and quota come from their own request alone.

```{note}
The gateway copies requests to `/v1/chat/completions`, `/v1/completions`,
`/completion` and `/v1/responses`. `/v1/messages` follows in a later release,
as the
{download}`design record <../agents/specs/2026-12-03-traffic-mirroring-design.md>`
lays out.
```

Administrators run tests from **Admin → Routing → Mirrors**
([The Mirrors page](#the-mirrors-page)), or through the
[Admin API](#admin-api).

A test copies to one of four kinds of target:

| To compare | Target |
|---|---|
| A new engine or provider for a model | `{"mode": "route", "model": <source>, "route_id": ...}` on a route given weight `0`, so users never reach it |
| A staging gateway | The same, on the model's staging route at weight `0` |
| Another model | `{"mode": "route", "model": <other>}`, with a `route_id` or without one for a weighted pick among its routes with a weight above `0` |
| Another router | `{"mode": "router", "model": <other>}`: the other model's own router picks, as for its own traffic |

A `route_id` names a route as the provider routes API lists it
(`GET /admin/routing/provider-routes`): the id the route was given there, or
otherwise its endpoint id, such as `glm-4.6:local-12003`.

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

Three settings apply to every test. The Mirrors page and the endpoints below
change them; they are not on the Settings page.

| Setting | Default | Meaning |
|---|---|---|
| `traffic_mirroring_enabled` | off | The kill switch. Off, nothing is copied; the tests and their results are kept |
| `traffic_mirror_max_in_flight` | `8` | Copies one process runs at once, across every test (at most 256) |
| `traffic_mirror_retention_days` | `30` | Days a result is kept (at most 365) |

In-flight caps count per process, so N processes run up to N times as many
copies. The daily caps add up every process's copies through the results
table, which each process reads every minute, so a test can run over them by
what the other processes copy in between. A save applies in the process that
made it at once and in the others within about ten seconds. A process that
cannot reload the tests for a minute treats all of them as stopped.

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

## How a request is copied

Each request is offered to the tests of its model once every check it had to
pass is done (authentication, model access, pricing), just before it is sent.
Synthetic probes, requests pinned with `X-Route-Pin`, the playground and a
gateway that logs no requests are never copied. The first running test, in
`test_id` order, whose sampling picks the request and whose filters let it
through takes it; no other test copies it. A request no test takes leaves no
row. Nor is one taken while the process has not read the route table for a
minute, or holds 4,096 samples waiting for an arm.

The copy runs in a task of its own, apart from the user's request: their
answer never waits for it, and neither a disconnect nor the gateway's timeout
ends it, only the test's `timeout_s`. It sends the same messages and
parameters in the same stream mode, and it runs:

- under a request id of its own, `mir_` and 24 hex digits, which the user's
  `api_logs` row records in `metadata.traffic_mirror` beside the `test_id`;
- as user `traffic_mirror:<test_id>`, with the caller's role (`free` when there
  is none), and with the conversation's affinity key and session id in the
  test's own namespace, so a conversation stays on one route of the target
  without moving the user's own;
- without the user's key, project, spend reservation or quota: nothing is
  billed, and its would-be cost is worked out from the target's price;
- at the lowest upstream priority, or with `faithful` at the user's, and
  without waiting for an upstream slot: a copy that finds none free ends as
  `no_capacity`.

A route target runs on exactly that route, whatever its weight, outside every
router: it records no endpoint health and changes no routing state. A route
behind a Nimbus admission process is sent the terms the target model's router
plans for it. A router target goes through that model's live router, which
learns from the copies as from any request and is told how each one ended,
unless it was cancelled or ran past `timeout_s`. That router may set the
upstream priority itself, as a Fixed router does, so a row's
`metadata.upstream_priority` is what the copy asked for.

A sample the gateway does not copy is declined, and its row says why; the
user's `api_logs` row records `declined` and the reason in place of a request
id:

| `decline_reason` | Why |
|---|---|
| `target_unavailable` | The target no longer qualifies (see [Targets](#targets)), or a router target's router is not running in this process |
| `capability` | The target lacks what the request uses: tools, structured output, an input modality, or a context window as long as the prompt. A target naming no route picks among the routes that have it |
| `backoff` | The target is backing off: a copy to it timed out, failed to connect or lost its connection, reported an error in its stream, answered 429 or 5xx, or found no capacity. The wait is 30 seconds, doubling to 15 minutes; a copy that succeeds ends it |
| `daily_budget`, `daily_requests` | The test reached a daily cap |
| `global_cap`, `test_cap`, `target_cap` | Enough copies are running already: in this process, of this test, or to this shared-capacity target |

A copy that was sent ends with one of these statuses:

| `status` | Meaning |
|---|---|
| `ok` | It answered |
| `error` | It failed: with an HTTP status (`error_class` `http_<code>`), a broken connection, or an error in its stream |
| `timeout` | It ran past `timeout_s`, or its upstream timed out |
| `no_capacity` | Nothing reached the target: no free upstream slot or key, an engine declining it, every circuit open |
| `not_sent` | The gateway would not send it, for a reason of the request's own: its media, or keys kept for roles above its caller's. The target is not backed off |
| `cancelled` | The gateway stopped it; `error_class` says why: `test_stopped`, `test_expired`, `test_deleted`, `mirroring_off`, `config_stale`, `draining` or `shutdown` |

Copies stop within about a second when their test is stopped, expires or is
deleted, when mirroring is switched off, and when the process has not reloaded
the tests for a minute. A process draining for a release copies nothing more
and cancels the copies still running five seconds later; one shutting down
gives them two. The release waits until every copy has ended and every row is
written (`traffic_mirror_unwritten`), but never for a row that was dropped.

### What a copy can change for users

Nothing, unless its test shares capacity with them. The user's answer, status
and timing come from their own request alone. A copy that fails becomes its
row. A slow or hanging target holds one upstream connection per copy until the
test's timeout, and once the in-flight caps are reached new samples are
declined, never queued, so the load does not grow with the slowness. A route
target records no health, so users' routes keep their circuits and weights,
and a copy writes no `api_logs` row, so billing, dashboards and request alerts
never see it.

A test that sets `allow_shared_capacity` accepts two effects. On a shared
provider key, a copy holds one of the key's outbound slots while it runs, and
a 429 it receives lowers the key's shared limit. On a shared engine, a copy
adds load, bounded by the cap of two copies per process and by the lowest
priority where the engine schedules by priority.

## Results

Each sample leaves one row in `traffic_mirror_results`, never in `api_logs`,
so nothing that bills, rolls up or alerts on requests counts a copy. The row
holds the user's outcome (the *primary* arm) beside the copy's: status,
endpoint, latency, time to first token, tokens, cost, finish reason and error. A
declined sample keeps a row too, with its
[`decline_reason`](#how-a-request-is-copied), so what was dropped under load
stays visible.

The user's arm is read from the row their request logs; a request that ends
without logging one reports its status instead: a `503` when no route could
take it, and for a batch item cut short, which its batch settles, a `504` at
the item's deadline or a `499` otherwise. The copy's arm is written as soon as the copy ends, and the user's
completes the row when it comes. A sample waits for its user's arm as long as
their request may run, plus a minute: `REQUEST_TIMEOUT_SECONDS` and
`STREAM_REQUEST_TIMEOUT_SECONDS` together, or the hour a batch item may take if
that is longer, and six hours when the stream cap is removed. It is then
written as it stands, and an arm that comes later is lost. Latency counts from
the start of the user's request for their arm, as `api_logs` does, and from the
copy's send for the copy, which also records how long after the fork it was
sent (`mirror_started_after_ms`). Rows are written one at a time by a queue of
2,048; when the database cannot keep up the oldest is dropped, never a
request's own row.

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

## The Mirrors page

**Admin → Routing → Mirrors** shows the kill switch and the two limits, and
warns when the process that answered has not reloaded the tests for a minute.
Below them, each test shows what it copies and where, its warnings, whether it
copies now or why not, its copies and their cost today against its caps, and
its expiry, with **Results**, **Edit**, **Start** or **Stop**, and **Delete**.
A stored test the gateway cannot read is listed above the tests, to be
deleted.

The editor offers every route of the target model, weight-`0` and staging
routes included, and says which are disabled and which serve users. It checks
what it can before saving, and shows the gateway's reason when a save is
refused. A save that copies more or elsewhere asks for your password, or the
code or single sign-on your account confirms with, as described under
[Starting and stopping](#starting-and-stopping). When another administrator
saved the test since you opened it, your changes are kept: saving again
replaces their version, or **Load the stored test** starts again from it. A
test deleted while you edit it is created again from your changes. Starting an
expired test opens the editor, to set a new expiry first.

**Results** compares the two arms over 1 hour, 6 hours, 24 hours, 7 days or 30
days, as described under [Results](#results), and lists the samples, newest
first, by outcome. A sample's **Details** show both arms in full, with the
prompt and both answers when the test kept them.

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
