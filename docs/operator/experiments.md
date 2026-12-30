# Experiments

An **experiment** tries a change to the gateway on real traffic without users
seeing it: a new engine, another model or router, or an extra instruction in
the prompt. For a sampled share of one model's requests, the gateway runs the
request again **in shadow**, with one part changed (the experiment's
**variant**), discards the shadow's answer and records both outcomes side by
side. The user's answer, bill and quota come from their own request alone; the
shadow costs them only the work of handling it in the same process
([what a shadow can change for users](#what-a-shadow-can-change-for-users)).

```{note}
The gateway runs shadows of requests to `/v1/chat/completions`,
`/completion`, `/v1/responses` and `/v1/messages`, and of chat and Responses
batch items. Neither `/v1/completions` nor its batch items are shadowed: their
prompt reaches the engine untemplated, which no chat shadow reproduces. The
{download}`design record <../agents/specs/2026-12-06-experiments-design.md>`
explains why, and what may follow.
```

Manage experiments in **Admin → Experiments**
([The Experiments tab](#the-experiments-tab)) or the [Admin API](#admin-api).

A distribution can accept outside proposals through a [research platform](research-platform.md). The `oe-` prefix stays reserved for those records. The gateway enforces a stricter policy and only an administrator can start one.

## Turn experiments on

Experiments default to off. To enable them, set `features.experiments: true`
in `SITE_CONFIGURATION` or turn on **Experiments** under **Admin → Settings →
General → Site & features**. Sites already using experiments can instead opt
in before an upgrade as described below.

Until then the **Experiments** tab is hidden, every `/admin/experiments` route
and the research platform's `/internal/research` API return 404, and no
request is copied, whatever `experiments_enabled` and the stored experiments
say. Turning the feature off again takes effect immediately on the worker that
handles the save (cancelling its shadows in flight within about a second on
the watch loop) and propagates to other replicas on the `SITE_CONFIGURATION`
refresh (up to about ten seconds) plus the one-second watch loop, while
keeping every experiment and result. If a worker cannot refresh
`SITE_CONFIGURATION`, runtime settings, or stored experiments from the
database for 60 seconds, it fails closed, stops copying new requests, and
cancels shadows in flight with `config_stale`. With the feature on,
`experiments_enabled` is the kill switch ([An experiment](#an-experiment)).

### Rolling upgrades and rollback

Pre-flag gateway and console releases validate `SITE_CONFIGURATION.features`
and `/site-config`'s `features` strictly (`extra="forbid"`), and pre-flag
gateway workers do not check `features.experiments` — they gate shadow traffic
solely on `experiments_enabled` in `site_settings`.

**Keep existing experiments available.** Before the first upgrade, set
`HI_EXPERIMENTS_DEFAULT_ON=1` on every gateway and console server. Older
releases ignore it. Leave `features.experiments` absent from the database
during the mixed release and throughout the rollback window. The gateway
advertises the default and effective policy separately in `/site-config` under
`experiments_policy`. Older consoles ignore this field. This preserves API
access without changing `experiments_enabled`, individual states or results.

Before switching traffic, confirm that the new worker reports
`feature_enabled: true`, has loaded the current sampling switch and has a
fresh experiment snapshot. Verify the same running and stopped experiments and
historical results after the switch. To roll back with the key still absent,
keep the environment setting and return to the previous images. An explicit
site value overrides the deployment default. If a site override was written,
use the shutdown and drain procedure below. With the deployment default on,
remove the key in the JSON editor after the drain and expect the API to remain
available with sampling off.

**Sites without a deployment default** should follow these steps.

- **Upgrading**: roll out the updated backend and frontend releases across all
  replicas first before setting `features.experiments: true` in
  `SITE_CONFIGURATION`. Deployments that do not use experiments leave
  `features.experiments` unset (off by default), which stays compatible with
  both pre-flag and updated replicas.
- **Rolling back**: order matters. Turning off or removing
  `features.experiments` hides **Admin → Experiments** (making every
  `/admin/experiments/*` route return `404`) while keeping
  `experiments_enabled` and any running experiments in `site_settings`. If you
  remove `features.experiments` first while `experiments_enabled` is still
  `true`, you can no longer turn `experiments_enabled` off through the Admin
  API without re-enabling `features.experiments`, and any replica rolled back
  to a pre-flag release will immediately resume copying user requests. Always
  follow these four steps before rolling back any replica to a pre-flag
  release:

  1. While `features.experiments: true` is still enabled, turn
     `experiments_enabled` off (`false`) in **Admin → Experiments** (or via
     `PATCH /admin/experiments/settings`).
  2. Wait for `experiments_enabled: false` to propagate across every gateway
     replica (runtime settings refresh takes up to about ten seconds, plus the
     one-second watch loop) and verify per-worker confirmation and drain
     directly on **every** replica rather than relying on stored database
     state (`settings.enabled` and `experiments[*].active` reflect the
     database, not whether a given worker has refreshed its local cache). Note
     that `enabled: false` and `watching: false` alone can also occur during a
     60-second stale fail-closed outage while a worker's local cache still
     holds `experiments_enabled: true`, so they do **not** prove the worker
     received `experiments_enabled: false`. On each replica, query either:

     - `GET /admin/experiments` directly against that replica, confirming
       `settings.enabled: false`, no active experiments, and the answering
       worker's live `worker` block reports `worker.runner_configured == true`,
       `worker.site_config_valid == true`, `worker.site_config_fresh == true`,
       `worker.settings_fresh == true`, `worker.snapshot_fresh == true`,
       `worker.kill_switch_loaded == true`, `worker.kill_switch_off == true`,
       `worker.enabled == false`, `worker.watching == false`,
       `worker.running == 0`, `worker.unwritten == 0`, and
       `worker.finished == true`, while verifying every expected replica's
       `worker.instance` is accounted for (for example against your replica
       inventory or `GET /admin/config/live`); or
     - `GET /internal/handoff` directly against that replica when
       `HANDOFF_TOKEN` (at least 32 characters; the endpoint returns `404`
       without it) is configured, confirming
       `experiments.runner_configured == true`,
       `experiments.site_config_valid == true`,
       `experiments.site_config_fresh == true`,
       `experiments.settings_fresh == true`,
       `experiments.snapshot_fresh == true`,
       `experiments.kill_switch_loaded == true`,
       `experiments.kill_switch_off == true`, `experiments.enabled == false`,
       `experiments.watching == false`, `experiments.running == 0`,
       `experiments.unwritten == 0`, and `experiments.finished == true`.

     If any required field above is missing, `false`, stale, invalid, or
     unconfigured (for example `worker` is missing, `runner_configured`,
     `site_config_valid`, `site_config_fresh`, `settings_fresh`,
     `snapshot_fresh`, `kill_switch_loaded`, or `kill_switch_off` is `false`,
     multiple workers share one port without confirming every live
     `instance_id`, a replica is unreachable, or database refreshes are
     failing), or any worker still reports `watching: true`, `enabled: true`,
     `running > 0`, `unwritten > 0`, or `finished: false`, **pause the
     rollback** until every live worker is confirmed quiesced with fresh
     configuration and a loaded local `experiments_enabled: false`.
  3. Remove `features.experiments` completely from `SITE_CONFIGURATION`
     (toggling the **Experiments** switch off under **Admin → Settings →
     General → Site & features** omits the key; confirm in the **JSON** view
     that neither `true` nor `false` remains).
  4. Wait for `SITE_CONFIGURATION` refresh (about ten seconds) to propagate
     across all replicas and verify directly on **every** replica that
     `GET /site-config` omits `features.experiments` and
     `GET /admin/experiments` returns `404` (and, when `HANDOFF_TOKEN` is
     configured, `GET /internal/handoff` reports
     `experiments.feature_enabled: false` and `experiments.watching: false`)
     before rolling back any backend or frontend replica to a pre-flag
     release. If any replica still advertises `features.experiments` or is
     unreachable, **pause the rollback** until propagation is confirmed on
     every replica.

## Variants

A variant's `kind` is `engine`, which serves the shadow somewhere else
(`{"kind": "engine", "target": <target>}`), or `prompt`, which also adds text
to the shadow's prompt ([Prompt variants](#prompt-variants)). A release that
doesn't know a row's `kind` never runs it. Pick the target by what you want to
compare:

| To compare | Target |
|---|---|
| A new engine or provider for a model | `{"mode": "route", "model": <source>, "route_id": ...}` on a route given weight `0`, so users never reach it |
| A staging gateway | The same, on the model's staging route at weight `0` |
| Another model | `{"mode": "route", "model": <other>}`, with a `route_id`, or without one for a weighted pick among its routes with a weight above `0` |
| Another router | `{"mode": "router", "model": <other>}`: the other model's own router picks, as for its own traffic |

A `route_id` is the id `GET /admin/routing/provider-routes` lists for the
route: the one it was given there, or else its endpoint id, such as
`glm-4.6:local-12003`.

A router target's router learns from the shadows, so it must never route
users' requests:

- The model must be admin-only (required role `admin`), with its own routes
  and router, and not reserved for an application
  (`API_KEY_AUTHORIZATION_RESERVED_MODELS`), since that serves the
  application's users whatever its role.
- None of its routes may share an endpoint id with any route, at any weight,
  of a model users reach: health, claims and circuit alerts are kept by
  endpoint id, so its router would act on the users' route.
- It takes no `/v1/messages` requests, which go to one route without a router;
  a save with `messages` in its `surfaces` is refused, running or not.

### Prompt variants

A prompt variant adds text to the shadow's prompt, such as "Be concise." after
the user's message, and sends the shadow to a target like an engine variant.
The user's unchanged request is the baseline.

```json
{"kind": "prompt",
 "target": {"mode": "route", "model": "glm-4.6", "route_id": "glm-4.6:candidate"},
 "system": null,
 "user": {"at": "end", "text": "Be concise."}}
```

`system` adds to the system prompt and `user` to the last user message; set
at least one, the other `null`. Each is `{"at": "start" | "end", "text": ...}`
with 1 to 2,000 characters, not only whitespace, added exactly as written:

| API | `system` adds to | `user` adds to |
|---|---|---|
| `chat`, `/completion` | The leading `system` or `developer` messages: `start` the first, `end` the last; a new first `system` message when there is none | The last `user` message |
| `responses` | `instructions`, set when there are none | `input` when it is text, else its last `user` message item |
| `messages` | `system`, set when there is none | The last `user` turn not made only of `tool_result` blocks; text at its `start` goes after those blocks, which must lead the turn |

- The last user message is the last one a person wrote; tool results (chat
  `tool` messages, Responses `function_call_output` items, Messages `user`
  turns of only `tool_result` blocks) are skipped.
- The text is joined to what's there by a blank line, or added as its own
  `text` part (`input_text` for Responses) to content made of parts.
- A request with no place for the change is declined as `prompt_not_editable`,
  never run half-changed. A prompt that the added text pushes past the
  target's context window is declined as `capability`.
- A `system` change gives a request without a system prompt one. A model whose
  chat template has no system role then returns an error, counted against the
  target; change the user message for such models.
- A route target on the source model may leave out `route_id`, for a weighted
  pick among the source's live routes. Those serve users, so a running
  experiment needs `allow_shared_capacity` ([Engine targets](#engine-targets)).
- Only adding text is supported: no replacing or removing parts of a prompt,
  and no parameter changes such as `temperature`. The shadow's
  `prompt_tokens` include the added text.

#### Prompt caching can skew the comparison

A prompt reuses a server's cache only up to where it stops matching earlier
prompts, and the added text ends the match: with `user` at the `start`, a
later turn's shadow matches the earlier turn's only up to the changed message;
a `system` change matches users' own requests only up to the added text, which
matters on routes shadows share with users. Compare both arms'
`cache_read_tokens` (where the provider reports it) before you credit a
latency or cost difference to the instruction.

## An experiment

Each experiment is a `site_settings` row, `experiment:<experiment_id>`, read
strictly. A row the gateway can't read never runs, and Admin lists it so you
can delete it.

| Field | Default | Meaning |
|---|---|---|
| `experiment_id` | | 1–48 lowercase letters, digits or hyphens, starting and ending with a letter or digit; not `settings` |
| `name`, `notes` | | A label, and free text |
| `source_model` | | The model whose requests are sampled, by its canonical id: an alias is refused |
| `variant` | | What the shadow changes, as above |
| `rate` | | The share of the source's requests sampled, above `0` and at most `1` |
| `sample_by`, `salt` | `conversation`, a new salt | What a sample is: a whole `conversation`, every request of a `caller`, or each `request`. Lowering the rate keeps a subset of the samples, and experiments sharing a salt sample the same requests |
| `filters` | every API its variant serves, every role, `interactive` only | `surfaces`, the APIs whose requests are sampled: `chat` (`/v1/chat/completions`), `completions` (`/completion`), `messages` (`/v1/messages`, for a route target) and `responses` (`/v1/responses`), at least one. Then `include_roles`, `exclude_roles`, `exclude_users`, `exclude_projects`, `exclude_organizations`, `research_consent_only`, `stream` (`any`, `stream`, `non_stream`), `source` (`interactive`, `batch`, `any`) and `max_prompt_chars` |
| `caps` | 4, USD 10, none, 300 s | `max_in_flight` shadows at once per process (at most 64, and never more than `experiments_max_in_flight` allows), `daily_budget_usd` and `daily_requests` per UTC day across processes, `timeout_s` per shadow (at most 900). `null` lifts a daily cap |
| `priority` | `lowest` | `lowest` sends shadows at the lowest upstream priority, `faithful` at the user's |
| `store_text` | `false` | Keep the prompt and both answers; see [Results](#results) |
| `state` | `stopped` | `running` or `stopped` |
| `expires_at` | 7 days after creation | A running experiment stops at this time, at most 30 days ahead |
| `allow_shared_capacity` | `false` | Accept a target that competes with users' requests; see [Engine targets](#engine-targets). Shadows are then capped at 2 at once per process |
| `version` | | Raised by every save. Each result records the version it ran under |

Three global settings live on the Experiments tab and endpoints, not the
Settings page:

| Setting | Default | Meaning |
|---|---|---|
| `experiments_enabled` | off | The kill switch. Off, nothing runs in shadow; experiments and results are kept |
| `experiments_max_in_flight` | `8` | Shadows one process runs at once, across every experiment (at most 256). It also bounds each experiment's own `max_in_flight` |
| `experiments_retention_days` | `30` | Days a result is kept (at most 365) |

A deployment holds at most 50 experiments, stopped and research ones included,
and at most 3 run at once on one source model. A save past either limit returns
`422`: delete or stop another first.

With N processes, in-flight caps allow N times as many shadows. Daily caps sum
all processes' shadows from the results table, read every minute, so they can
overshoot by what other processes run meanwhile. A save applies at once in its
own process and within about ten seconds in the others. A process that can't
reload site configuration, runtime settings, or experiments for a minute fails
closed and treats them all as stopped.

## Engine targets

A running experiment saves only if its target won't compete with users;
otherwise the save returns `422` with the reason:

- the source or target model, or the named route, doesn't exist, or several of
  the model's routes share the `route_id`;
- the target model is a `model_type: completion` model, which takes no chat
  request;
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
or engine, for experiments that must run on production capacity. Each shadow
then holds one of the key's outbound slots while it runs, and a 429 or failure
it gets lowers the key's shared limit or mutes the key as for any request. On
a shared engine it adds load, bounded by two shadows per process and by the
lowest priority where the engine schedules by priority.

A stopped experiment may name any target, with its problem in
`variant_problem`. A running one whose target stops qualifying (say, the route
gets weight) is listed inactive, `variant_unavailable`. Saved experiments also
report `warnings`:

| Warning | Meaning |
|---|---|
| `new_upstream` | The target reaches a host none of the source's live routes uses |
| `staging_target` | The target is a staging route: the staging gateway keeps what it receives under its own retention, beyond this gateway's account deletion |
| `text_not_stored` | `store_text` is set, but this deployment doesn't store full content |
| `circuit_open` | The target's circuit is open in this process |
| `unpriced_target` | A daily budget is set, but the target has no price, so its shadows count as free |

## Starting and stopping

A save that would run more or run something else returns `403`
(`error_code` `ADMIN_CONFIRMATION_REQUIRED`) until the body includes your
`password`, or `""` if your account confirms with an authenticator code or a
fresh single sign-on. That covers:

- starting an experiment, or running a stopped or expired one again;
- for a running experiment: another variant or source, another sampling unit or
  salt, a higher rate, looser filters (more surfaces among them), a higher or
  lifted cap, a later expiry, `faithful` priority, text storage or shared
  capacity;
- turning `experiments_enabled` on, and raising either limit.

Stopping, deleting, narrowing, editing a stopped experiment, switching off and
lowering a limit need no confirmation, so `ADMIN_TOKEN` can always stop
experiments and never start them. Other checks run first, so a refused save
spends no password attempt.

Saves are optimistic: send the `version` you edit as `expected_version`
(`null` to create) and get `409` if it changed since. A stop that races
another save is retried. Saves, stops, deletions and setting changes are
audited as `experiments.create`, `.update`, `.stop`, `.delete` and
`.settings`, and starting or widening an experiment, turning experiments on
and raising limits are also reported as
[dangerous administrator actions](deployment.md#administrator-activity).
Reading a sample's text is audited as `experiments.sample.read` against the
account whose request it is.

Experiments and the three settings are in the configuration backup; restoring
them is a security-relevant change, and a restored running experiment must end
within 30 days, as for a save.

## How a request is copied

A request is copied on arrival, after authentication and admission (key,
quota, concurrency) and before any of its own handling. A request refused
there has no answer to compare, so it's never copied.

### Which requests an experiment takes

An experiment takes requests naming its source model or an alias of it (on
`/v1/messages`, Anthropic model names and context markers such as `[1m]` are
read as the Messages API reads them). Requests naming an auto model are never
copied, even when auto mode picks the source model. The first running
experiment, in `experiment_id` order, whose sampling and filters accept a
request takes it; no other experiment copies it, and a request none takes
leaves no row.

Never copied:

- a synthetic probe;
- a request pinned with `X-Route-Pin`;
- a body that isn't a JSON object naming a model (the request itself is served
  as usual);
- the playground, embeddings, `/v1/messages/count_tokens` and Messages batch
  items;
- any request while the process hasn't read the route table for a minute, or
  has 4,096 samples waiting for an arm.

### How the shadow runs

The shadow runs in its own task, so the user's answer never waits for it;
only `timeout_s` ends it, not a disconnect or the gateway's timeout. It
replays the bytes the client sent through the gateway's handling of that API,
in the same stream mode, so only the variant's part differs, and fetches any
remote media the request links to again. A Responses request reads its
`previous_response_id` history as its owner. The shadow runs:

- under its own request id, `shd_` and 24 hex digits, recorded with the
  experiment's id and version in `metadata.experiment` of the user's
  `api_logs` row;
- as the user (their id, role or `free`, and access), named
  `experiment <experiment_id>`, with an affinity key moved into the
  experiment's namespace, so a conversation's shadows keep to one key and
  endpoint of the target without sharing the user's;
- with no spend check, project, spend reservation or concurrency slot: nothing
  is billed or counted against the user, and its would-be cost uses the
  target's price;
- at the lowest upstream priority (the user's with `faithful`), without
  waiting for an upstream slot: if none is free it ends as `no_capacity`.

A route target runs on exactly that route, at any weight, outside every router,
recording no endpoint health or routing state. On a Nimbus route it requests
a lease with the terms the target model's router plans for it. A model
target without a route picks among its weighted routes, the same way for every
request of a sample unit. A router target goes through that model's live
router, which learns from the shadows and may set the upstream priority itself
(as a Fixed router does), so `metadata.upstream_priority` is what the shadow
asked for. The shadow's row records the target's model and endpoint, priced at
the target's price.

A `/v1/messages` (or `/anthropic/v1/messages`) shadow touches none of the
user's route's health, prefill or admission state, and keeps its
`anthropic-beta` header. A Messages request the small-call reroute could send
to another model isn't shadowed (`rerouted` below). With `source` taking batch
items, chat and Responses items naming a model are copied the same way; the
shadow runs as a batch item, without stored Responses history, and the user's
arm comes from the item's row.

### Declined samples and shadow statuses

A sample the gateway doesn't run is declined, and its row says why:

| `decline_reason` | Why |
|---|---|
| `target_unavailable` | The target no longer qualifies (see [Engine targets](#engine-targets)), or a router target's router isn't running in this process |
| `rerouted` | A `/v1/messages` request the small-call reroute could send to another model: the reroute is on (`reasoning_small_call_reroute_enabled`), and the request asks a reasoning model for a small answer |
| `capability` | The target lacks what the request uses: tools, structured output, an input modality, a context window as long as the prompt (with a prompt variant's text added), or, for a route behind an admission process, which serves only streams, a request that goes upstream as a stream. A target naming no route picks among the routes that have it |
| `prompt_not_editable` | A prompt variant's request has no place for its change: no user message, or a part of the prompt of a shape no API takes |
| `backoff` | The target is backing off: a shadow to it timed out, failed to connect or lost its connection, reported an error in its stream, got 429 or 5xx, or found no capacity. The wait is 30 seconds, doubling to 15 minutes; a shadow that succeeds ends it |
| `daily_budget`, `daily_requests` | The experiment reached a daily cap |
| `global_cap`, `experiment_cap`, `target_cap` | Enough shadows are running already: in this process (`experiments_max_in_flight`), of this experiment, or to this shared-capacity target |

A shadow that ran ends with one of these statuses:

| `status` | Meaning |
|---|---|
| `ok` | It answered |
| `error` | It failed: with an HTTP status (`error_class` `http_<code>`), a broken connection, or an error in its stream |
| `timeout` | It ran past `timeout_s`, or its upstream timed out |
| `no_capacity` | Nothing reached the target: no free upstream slot or key, an engine declining it, every circuit open |
| `not_sent` | The gateway wouldn't send it, for a reason in the request itself: its media, keys kept for roles above its caller's, or a prompt with no place for a prompt variant's change (`prompt_not_editable`). The target isn't backed off |
| `cancelled` | The gateway stopped it; `error_class` says why: `experiment_stopped`, `experiment_expired`, `experiment_deleted`, `experiments_off`, `config_stale`, `draining` or `shutdown` |

Shadows stop within about a second on the worker that handles the change (and
after settings refresh, up to about ten seconds, plus the one-second watch
loop on other replicas) when their experiment is stopped, expires or is
deleted, when `features.experiments` or `experiments_enabled` is switched off,
or when the process hasn't reloaded site configuration, runtime settings, or
experiments for a minute (`config_stale`). A draining process copies nothing
more and cancels shadows still running after five seconds (two on shutdown);
the release waits until every shadow has ended and its row is written
(`experiments_unwritten`), except rows that were dropped.

### What a shadow can change for users

A shadow's answer, status and errors never reach the user; a failed shadow
just becomes its row. Its cost to users is load. Handling it in the gateway's
process adds about as much load as the request it copies (a millisecond or two
at the median, in a local test copying every request of a model), so the rate
sets the latency cost. A slow target holds one upstream connection per shadow
until the timeout, and once the in-flight caps are reached new samples are
declined, not queued. Beyond that, shadows reach users only through capacity
shared with `allow_shared_capacity` ([Engine targets](#engine-targets)).

| The user's request | Its shadow |
|---|---|
| Logs its `api_logs` row | Keeps the row it would have logged, as its arm of the result |
| Charges its cost to the user's spend, quota and project | Prices the request and charges no one |
| Stores its Responses turn | Reads the user's stored history and stores nothing |
| Logs a rejection row when it is refused | Logs none |
| Changes the routing state of the user's routers: endpoint health, claims, affinity, prefill load, feedback | Reaches its target through no router users' requests go through, and a route target through none at all |
| Holds a concurrency slot | Holds none |
| Raises alerts from its error logs | Raises none |

Router mode is the deliberate exception: the target model's router learns from
its shadows and fires its circuit alerts (hence the
[router target rules](#variants)).

As a safety net, every store a shadow must not write also checks: a shadow's
write is skipped, counted, and logged once per experiment and kind as
`experiment_isolation_breach`, the only shadow log line that reaches the alert
rules. It should never fire. The experiments list reports the counts in this
process as `isolation_breaches`, by kind: `api_log`, `spend`, `shared_spend`,
`response_save` and `rejection`.

## Results

Each sample leaves one row in `experiment_results`, never in `api_logs`, so no
billing, rollup or alert counts a shadow. The row puts the user's outcome (the
*primary* arm) beside the shadow's: status, endpoint, latency, time to first
token, tokens, cost, finish reason and error. Declined samples get a row too,
with their [`decline_reason`](#declined-samples-and-shadow-statuses). Rows are
keyed by the shadow's request id, with the user's in `primary_request_id` once
known, and record the experiment's `version` and the variant's `kind`, so you
can read results for one version.

Both arms are measured from the `api_logs` row the same code builds (for the
shadow, the row its replay would have logged), each from its own start;
`shadow_started_after_ms` is how long after the user's request the shadow
started. An arm that ends without a row is recorded with the status it got,
such as `503` when no route could take it; a batch item cut short is `504` at
its deadline, else `499`.

The answers are compared by text, which **Details** also show when text is
kept: the content with each tool call on its own line, such as
`[tool_call] get_weather({"city": "Paris"})`, or else the reasoning (Messages:
thinking). Tool-call arguments are re-serialized as JSON, so ids and spacing
don't matter. A Messages answer's finish reason is its `stop_reason`, such as
`end_turn`.

The shadow's arm is written when it ends; the user's completes the row. A
sample waits for the user's arm until 30 seconds after their request ended,
and at most as long as a request may run plus a minute
(`REQUEST_TIMEOUT_SECONDS` plus `STREAM_REQUEST_TIMEOUT_SECONDS`, or the hour a
batch item may take if longer, or six hours without a stream cap); a later arm
is lost. Rows are written one at a time from a queue of 2,048, and when the
database can't keep up the oldest is dropped, never a request's own row.

### Text and retention

The prompt and both answers are kept only when the experiment sets
`store_text` and the deployment stores full content (`DB_STORE_FULL_CONTENT`),
bounded as request logs are; otherwise each answer keeps its length and a
keyed hash, enough to count identical answers. A declined sample keeps no
text, since there is no second answer to compare. A prompt variant's sample
keeps the user's prompt as sent. Rows are deleted after
`experiments_retention_days`, with the experiment (an hourly job removes
leftovers an hour later), or when an account they refer to is permanently
deleted.

Images, audio, video and files sent inline as base64 are not kept with the
prompt: a marker such as `data:image/png;base64,[omitted: 183204 chars]` stands
for each. If the request was logged, the request log has them, up to its own size
limit and retention, under the sample's `primary_request_id`.

### The summary

The summary compares the arms over the last 1, 6, 24, 168 or 720 hours (from
the experiment's creation at the earliest), for every version or one:

- a 2×2 table of outcomes and each arm's success rate, with the paired
  difference and its 95% confidence interval;
- for latency, time to first token, throughput, completion tokens, answer
  length and cost: each arm's mean, median, 90th and 99th percentiles, over the
  samples both arms answered, and the paired difference with its 95% confidence
  interval;
- identical answers, the shadows' cost, declines by reason, shadow statuses,
  breakdowns by API, stream mode and endpoint, and a time series;
- the versions with results in the window, and their counts.

Throughput (`decode_tps`) is the output speed once an answer has begun: the
tokens after the first, over the time after the first token. Like the Decode
column under **Admin → Requests**, it covers streamed requests with at least 2
seconds of output and 8 tokens, since shorter ones give implausible speeds. A
sample counts only when both arms qualify, so throughput has fewer pairs than
the other measurements.

A summary is cached for 20 seconds, each process computes one at a time, and
one whose query runs past 15 seconds returns `503`.

## The Experiments tab

**Admin → Experiments** has two sections, **Experiments** and **Results**.
**Experiments** shows the kill switch, the two limits and each experiment's
variant, warnings, today's shadows and cost against its caps, and whether it
runs or why not, with a warning if the serving process hasn't reloaded
experiments for a minute. Unreadable stored experiments are listed above, for
deletion. An experiment marked **Isolation breach** had shadow writes stopped
by the guards, listed in a notice above the table: report each one as a bug.

### The editor

For a prompt variant you enter the system and user text, each at its start or
end. The table shows that text beside the target, and the start confirmation
shows it in full, noting when a researcher wrote it. The route picker offers
every route of the target model, weight-`0` and staging routes included,
marked disabled or serving users. For a router target it flags routes whose
endpoint id a user-facing model's route shares, and leaves the Messages API
unchecked. A new experiment copies every API its target serves; an API the
console doesn't know, saved by a newer gateway, is kept.

If another administrator saved the experiment since you opened it, your
changes are kept: save again to replace their version, or choose
**Load the stored experiment**. An experiment deleted while you edit it is
recreated from your changes. Starting an expired experiment opens the editor
for a new expiry.

### Reading results

**Results** shows one experiment's [summary](#the-summary) over 1 hour to 30
days, for every version or one, and its samples, newest first, by outcome;
**Details** shows both arms in full. The picker lists running experiments
first. The URL keeps the view
(`?experiment=<experiment_id>&window=7d&version=3`).

## Admin API

Every endpoint is behind admin authentication, under `/admin/experiments`:

| Endpoint | Purpose |
|---|---|
| `GET` | Every experiment, whether it runs now according to stored settings (`active`, `inactive_reason`), its warnings, its spend today, whether this process applied the stored version (`applied_here`), and the writes of its shadows the isolation guards stopped in this process (`isolation_breaches`); the stored global settings (`settings`); the answering worker's live runtime status (`worker`, including `instance`, `runner_configured`, `site_config_valid`, `site_config_fresh`, `settings_fresh`, `snapshot_fresh`, `kill_switch_loaded`, `kill_switch_off`, `feature_enabled`, `enabled`, `watching`, `draining`, `running`, `in_flight`, `pending_pairs`, `unwritten`, `finished`); unreadable rows |
| `GET` / `PATCH .../settings` | The three global settings; a `PATCH` returns `409` if a setting it changes was changed since it was read |
| `GET` / `PUT .../{experiment_id}` | Read, create or replace an experiment |
| `POST .../{experiment_id}/stop` | Stop an experiment |
| `DELETE .../{experiment_id}` | Delete an experiment and its results, or a row listed as unreadable; deleting again returns `deleted: false` |
| `GET .../{experiment_id}/summary` | The comparison; `hours` (default `24`), `version` and `refresh` |
| `GET .../{experiment_id}/pairs` | Samples, newest first, without text: `outcome` (`all`, `both_ok`, `shadow_failed`, `primary_failed`, `both_failed`, `declined`, `aborted`, `incomplete`, `answers_differ`), `hours`, `version`, `limit` (up to 200) and the `next_cursor` of the previous page |
| `GET .../{experiment_id}/pair?shadow_request_id=` | One sample, by its shadow's request id, with its text if any was kept |

An `inactive_reason` is `stopped`, `expired`, `experiments_disabled`,
`variant_unavailable` or `snapshot_stale` (this process hasn't reloaded the
experiments for a minute).
