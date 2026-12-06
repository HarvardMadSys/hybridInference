# Experiments

An **experiment** tries a change to the gateway on real traffic without users
seeing it. For a sampled share of one model's requests, the gateway runs the
request a second time, **in shadow**, with one part of the gateway changed (the
experiment's **variant**), throws the shadow's answer away, and records both
outcomes side by side. The user's answer, latency, bill and quota come from
their own request alone.

```{note}
This release stores and manages experiments and reads their results; the
gateway does not run shadows yet. Taking the copy as a request arrives,
replaying it in shadow, the console's Experiments tab and `/v1/messages`
follow in later releases, as the
{download}`design record <../agents/specs/2026-12-06-experiments-design.md>`
lays out.
```

## Variants

A variant says what the shadow changes, and its `kind` says which part of the
gateway that is. This release has one kind, `engine`, which serves the shadow
somewhere else: `{"kind": "engine", "target": <target>}`, with one of four
kinds of target.

| To compare | Target |
|---|---|
| A new engine or provider for a model | `{"mode": "route", "model": <source>, "route_id": ...}` on a route given weight `0`, so users never reach it |
| A staging gateway | The same, on the model's staging route at weight `0` |
| Another model | `{"mode": "route", "model": <other>}`, with a `route_id` or without one for a weighted pick among its routes with a weight above `0` |
| Another router | `{"mode": "router", "model": <other>}`: the other model's own router picks, as for its own traffic |

A router target must be a model only administrators may use (required role
`admin`), with its own routes and router: its router learns from the shadows,
and must not route anyone's requests on that. A model reserved for an
application (`API_KEY_AUTHORIZATION_RESERVED_MODELS`) serves that
application's users whatever role it requires, so it is never a router target.
None of a router target's routes may have the endpoint id of any route of a
model users reach, whatever that route's weight: routing keeps health, claims
and circuit alerts by endpoint id, so the target's router would act on the
users' route.

A row whose `kind` a process does not know is unreadable there and never runs,
so an older release never runs a variant it only half understands. The design
record lists the kinds that may follow, such as request parameters, an auto
mode tier or another gateway, and where each would act.

## An experiment

Each experiment is a `site_settings` row, `experiment:<experiment_id>`,
holding JSON that the gateway reads strictly: a row it cannot read never runs,
and Admin lists it so it can be deleted (`serving/config/experiments.py`).

| Field | Default | Meaning |
|---|---|---|
| `experiment_id` | | 1–48 lowercase letters, digits or hyphens, starting and ending with a letter or digit; not `settings` |
| `name`, `notes` | | A label, and free text |
| `source_model` | | The model whose requests are sampled, by its canonical id: an alias is refused |
| `variant` | | What the shadow changes, as above |
| `rate` | | The share of the source's requests sampled, above `0` and at most `1` |
| `sample_by`, `salt` | `conversation`, a new salt | What a sample is: a whole `conversation`, every request of a `caller`, or each `request`. Lowering the rate keeps a subset of the samples, and experiments sharing a salt sample the same requests |
| `filters` | every API and role, `interactive` only | `surfaces`, the APIs whose requests are sampled: `chat` (`/v1/chat/completions`), `completions` (`/v1/completions` and `/completion`) and `responses` (`/v1/responses`), at least one. Then `include_roles`, `exclude_roles`, `exclude_users`, `exclude_projects`, `exclude_organizations`, `research_consent_only`, `stream` (`any`, `stream`, `non_stream`), `source` (`interactive`, `batch`, `any`) and `max_prompt_chars` |
| `caps` | 4, USD 10, none, 300 s | `max_in_flight` shadows at once per process (at most 64), `daily_budget_usd` and `daily_requests` per UTC day across processes, `timeout_s` per shadow (at most 900). `null` lifts a daily cap |
| `priority` | `lowest` | `lowest` sends shadows at the lowest upstream priority, `faithful` at the user's |
| `store_text` | `false` | Keep the prompt and both answers; see [Results](#results) |
| `state` | `stopped` | `running` or `stopped` |
| `expires_at` | 7 days after creation | A running experiment stops at this time, at most 30 days ahead |
| `allow_shared_capacity` | `false` | Accept a target that competes with users' requests; see [Engine targets](#engine-targets). Shadows are then capped at 2 at once per process |
| `version` | | Raised by every save. Each result records the version it ran under |

Three settings apply to every experiment. Only the endpoints below change
them; they are not on the Settings page.

| Setting | Default | Meaning |
|---|---|---|
| `experiments_enabled` | off | The kill switch. Off, nothing runs in shadow; the experiments and their results are kept |
| `experiments_max_in_flight` | `8` | Shadows one process runs at once, across every experiment (at most 256) |
| `experiments_retention_days` | `30` | Days a result is kept (at most 365) |

In-flight caps count per process, so N processes run up to N times as many
shadows. A save applies in the process that made it at once and in the others
within about ten seconds. A process that cannot reload the experiments for a
minute treats all of them as stopped.

## Engine targets

A running experiment is saved only if its target can take shadows without
competing with users. The save answers `422`, naming the reason, when:

- the source or target model, or the named route, does not exist, or several of
  the model's routes share the `route_id`;
- an administrator disabled the route or its provider;
- the route sends each request to several endpoints (a hedged route): name one
  of them instead;
- the route already serves users' requests (a weight above `0` on a model users
  may use), or shares a provider key, or a self-hosted engine (by host and
  port), with a route that does;
- a router target is a model users may use, or one of its routes has the
  endpoint id of a route of a model users reach;
- the target names no route and its model has none with a weight above `0`.

`allow_shared_capacity` accepts a target that serves users or shares their key
or engine, for an experiment that must run on production's own capacity: a
shadow then holds one of the key's outbound slots, or adds load to the engine,
for as long as it runs. A stopped experiment may name any target; the list
reports what is wrong with it in `variant_problem`, and a running experiment
whose target stops qualifying (say, the route is given weight) is listed as
inactive, `variant_unavailable`.

A saved experiment also carries `warnings`:

| Warning | Meaning |
|---|---|
| `new_upstream` | The target reaches a host none of the source's live routes uses |
| `staging_target` | The target is a staging route: the staging gateway keeps what it receives under its own retention, beyond this gateway's account deletion |
| `text_not_stored` | `store_text` is set, but this deployment does not store full content |
| `circuit_open` | The target's circuit is open in this process |
| `unpriced_target` | A daily budget is set, but the target has no price, so its shadows count as free |

## Starting and stopping

A save that runs more, or something else, than the stored experiment asks the
signed-in administrator to confirm: it answers `403` with `error_code`
`ADMIN_CONFIRMATION_REQUIRED` until the body carries their `password`, or `""`
when the account confirms with an authenticator code or a fresh single sign-on.
That is starting an experiment, or running a stopped or expired one again, and
for a running experiment: another variant or source, another sampling unit or
salt, a higher rate, looser filters (more surfaces among them), a higher or
lifted cap, a later expiry, `faithful` priority, text storage or shared
capacity. Turning `experiments_enabled` on and raising either limit ask too.
Stopping, deleting, narrowing, editing a stopped experiment, switching off and
lowering a limit never ask, so `ADMIN_TOKEN` can always stop experiments and
never start them. Every other check runs first, so a save that would be refused
spends no password attempt.

Saves are optimistic. A save names the `version` it edits in
`expected_version`, or `null` to create an experiment, and answers `409` if the
stored experiment changed since. Stopping retries a stop that raced another
save.

Saves, stops, deletions and setting changes are audited as
`experiments.create`, `.update`, `.stop`, `.delete` and `.settings`; starting
or widening an experiment, turning experiments on and raising their limits are
reported as
[dangerous administrator actions](deployment.md#administrator-activity). The
experiments and the three settings are in the configuration backup, and
restoring them is a security-relevant change. A restored experiment that would
run must end within 30 days, as a save requires.

## Results

Each sample leaves one row in `experiment_results`, never in `api_logs`, so
nothing that bills, rolls up or alerts on requests counts a shadow. The row
holds the user's outcome (the *primary* arm) beside the shadow's: status,
endpoint, latency, time to first token, tokens, cost, finish reason and error.
A sample the gateway declined to run (a full cap, a spent budget, a target
backing off) keeps a row too, with a `decline_reason`, so what was dropped
under load stays visible.

A row is keyed by the shadow's request id, given when the sample is taken; the
user's request id (`primary_request_id`) is filled in once it is known. The row
also records the experiment's `version` when the sample was taken and the
variant's `kind`, so results can be read for one version, for instance since
the last edit.

The prompt and both answers are kept only when the experiment sets
`store_text` and the deployment stores full content (`DB_STORE_FULL_CONTENT`),
bounded as request logs are. Otherwise each answer keeps its length and a keyed
hash, enough to count identical answers. Rows are deleted after
`experiments_retention_days`; deleting an experiment deletes its results, and
an hourly job removes any left behind an hour later. An account's permanent
deletion removes the rows that name it.

The summary compares the arms over the last 1, 6, 24, 168 or 720 hours, from the
experiment's creation at the earliest, for every version or for one:

- a 2×2 table of outcomes and each arm's success rate, with the paired
  difference and its 95% confidence interval;
- for latency, time to first token, completion tokens, answer length and cost:
  each arm's mean, median, 90th and 99th percentiles, over the samples both
  arms answered, and the paired difference with its 95% confidence interval;
- how many answers were identical, the shadows' cost, the declines by reason,
  the shadows' statuses, breakdowns by API, stream mode and endpoint, and a time
  series;
- the versions that have results in the window, with their counts, whichever
  version is chosen.

A summary is reused for 20 seconds, one is computed at a time per process, and
one whose query runs past 15 seconds answers `503`.

## Admin API

All behind admin authentication, under `/admin/experiments`:

| Endpoint | Purpose |
|---|---|
| `GET` | Every experiment, whether it runs now (`active`, `inactive_reason`), its warnings, its spend today, and whether this process applied the stored version (`applied_here`); the global settings; unreadable rows |
| `GET` / `PATCH .../settings` | The three global settings; a `PATCH` answers `409` if a setting it changes was changed since it was read |
| `GET` / `PUT .../{experiment_id}` | Read, create or replace an experiment |
| `POST .../{experiment_id}/stop` | Stop an experiment |
| `DELETE .../{experiment_id}` | Delete an experiment and its results, or a row listed as unreadable; deleting again answers `deleted: false` |
| `GET .../{experiment_id}/summary` | The comparison; `hours` (default `24`), `version` and `refresh` |
| `GET .../{experiment_id}/pairs` | Samples, newest first, without text: `outcome` (`all`, `both_ok`, `shadow_failed`, `primary_failed`, `both_failed`, `declined`, `aborted`, `incomplete`, `answers_differ`), `hours`, `version`, `limit` (up to 200) and the `next_cursor` of the previous page |
| `GET .../{experiment_id}/pair?shadow_request_id=` | One sample, by its shadow's request id, with its text if any was kept |

An `inactive_reason` is `stopped`, `expired`, `experiments_disabled`,
`variant_unavailable` or `snapshot_stale` (this process has not reloaded the
experiments for a minute).
