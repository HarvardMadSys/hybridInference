# Experiments

An **experiment** lets you try a change to the gateway on real traffic without
users seeing it: a new engine, another model or router, or an extra
instruction in the prompt. This page is for administrators who set experiments
up and read their results.

Here's how it works. For a sampled share of one model's requests, the gateway
runs the request a second time, **in shadow**, with one part of the gateway
changed (the experiment's **variant**). It throws the shadow's answer away and
records both outcomes side by side. The user's answer, bill and quota come from
their own request alone. The only latency the shadow adds for them is the work
of handling it in the same process
([what a shadow can change for users](#what-a-shadow-can-change-for-users)).

```{note}
The gateway runs shadows of requests to `/v1/chat/completions`,
`/v1/completions`, `/completion`, `/v1/responses` and `/v1/messages`, and of
chat and Responses batch items. The
{download}`design record <../agents/specs/2026-12-06-experiments-design.md>`
lays out why, and what may follow.
```

You run experiments from **Admin → Experiments**
([The Experiments tab](#the-experiments-tab)), or through the
[Admin API](#admin-api).

Outside researchers can propose experiments through the research platform,
openEval. Their ids start `oe-`, which no experiment created in Admin may use.
Each keeps a stricter policy (only consenting users' requests, no text, one
named route as the target), and only an administrator starts one. See
[Research Platform](research-platform.md).

## Variants

A variant says what the shadow changes, and its `kind` says which part of the
gateway that is. This release has two kinds:

- `engine` serves the shadow somewhere else:
  `{"kind": "engine", "target": <target>}`, with one of four kinds of target.
- `prompt` also adds text to the shadow's prompt
  ([Prompt variants](#prompt-variants)).

Pick the target by what you want to compare:

| To compare | Target |
|---|---|
| A new engine or provider for a model | `{"mode": "route", "model": <source>, "route_id": ...}` on a route given weight `0`, so users never reach it |
| A staging gateway | The same, on the model's staging route at weight `0` |
| Another model | `{"mode": "route", "model": <other>}`, with a `route_id` or without one for a weighted pick among its routes with a weight above `0` |
| Another router | `{"mode": "router", "model": <other>}`: the other model's own router picks, as for its own traffic |

A `route_id` names a route as the provider routes API lists it
(`GET /admin/routing/provider-routes`): the id the route was given there, or
otherwise its endpoint id, such as `glm-4.6:local-12003`.

A router target has extra rules, because its router learns from the shadows and
must not route anyone's requests on what it learned:

- It must be a model only administrators may use (required role `admin`), with
  its own routes and router.
- A model reserved for an application
  (`API_KEY_AUTHORIZATION_RESERVED_MODELS`) serves that application's users
  whatever role it requires, so it's never a router target.
- None of its routes may have the endpoint id of any route of a model users
  reach, whatever that route's weight. Routing keeps health, claims and circuit
  alerts by endpoint id, so the target's router would act on the users' route.
- It takes no requests to `/v1/messages`, which sends each request to one route
  of its model without a router. A save naming `messages` among its `surfaces`
  is refused, whether or not it runs.

### Prompt variants

A prompt variant adds text to the shadow's prompt, such as "Be concise." after
the user's message, and sends the shadow to a target as an engine variant
does. Only the shadow changes: the user's request runs as they sent it, and its
outcome is what the shadow is compared with.

```json
{"kind": "prompt",
 "target": {"mode": "route", "model": "glm-4.6", "route_id": "glm-4.6:candidate"},
 "system": null,
 "user": {"at": "end", "text": "Be concise."}}
```

`system` adds to the system prompt and `user` to the last user message. Set at
least one; one you don't set is `null`. Each is
`{"at": "start" | "end", "text": ...}`: 1 to 2,000 characters, not only
whitespace, added exactly as written. Each API keeps those parts in its own
place:

| API | `system` adds to | `user` adds to |
|---|---|---|
| `chat`, `/completion` | The leading `system` or `developer` messages: `start` the first, `end` the last; a new first `system` message when there is none | The last `user` message |
| `/v1/completions` | As chat, once its prompt is served as one user message | That message |
| `responses` | `instructions`, set when there are none | `input` when it is text, else its last `user` message item |
| `messages` | `system`, set when there is none | The last `user` turn not made only of `tool_result` blocks; text at its `start` goes after those blocks, which must lead the turn |

On every API, the last user message is the last one a person wrote. Answers to
tool calls are passed over: chat's `tool` messages, Responses'
`function_call_output` items, and Messages `user` turns made only of
`tool_result` blocks. So a run of tool calls leaves the change on the message
that started it, and the next message the person writes takes it over.

How the text is added:

- It's joined to what's there by a blank line.
- Content made of parts, such as text beside an image, gets the text as a part
  of its own: `text`, or `input_text` for Responses.
- A sampled request with no place for the change, such as one without a user
  message, is declined as `prompt_not_editable`. It's never run with only part
  of the change.
- The copy point sizes the shadow's prompt with the text added, so a target
  whose context window it would pass declines it as `capability`.

A `system` change gives a request without a system prompt one. A model whose
chat template takes no system role answers such a shadow with an error, which
counts against the target like any other. For such a model, change the user
message instead.

The target follows the rules of an engine target, with one difference. A route
target on the source model may leave out the `route_id`, for a weighted pick
among the source's own live routes: the prompts differ, so this is a
comparison and not an A/A test. Those routes serve users, so a running
experiment needs `allow_shared_capacity` ([Engine targets](#engine-targets)).

The comparison is the usual one ([Results](#results)). The change shows in
completion tokens, answer length, latency, cost, identical answers and finish
reasons. The shadow's `prompt_tokens` include the text it added. Only adding
text is built: a variant can't replace or remove part of a prompt, or change a
parameter such as `temperature`.

#### Prompt caching can skew the comparison

Prompt caching can move latency and cost for a reason other than the
instruction. A request reuses what earlier requests to the same servers cached
only as far as its prompt matches theirs from the start, and a change ends the
match where it adds its text:

- A `user` change moves on with the conversation, so a later turn's shadow
  matches an earlier turn's only up to where the change was in that turn:
  nearly all of it at the `end`, but only up to the changed message at the
  `start`.
- A shadow with a `system` change matches the other shadows of its
  conversation throughout, but the users' own requests only up to where the
  text is added. That counts on routes the shadows share with users.

Every sample keeps each arm's `cache_read_tokens`, where the provider reports
it. Compare them before you put a latency or cost difference down to the
instruction.

#### Kinds a release doesn't know

A row whose `kind` a process doesn't know is unreadable there and never runs,
so an older release never runs a variant it only half understands. The design
record lists the kinds that may follow, such as request parameters, an auto
mode tier or another gateway, and where each would act.

## An experiment

Each experiment is a `site_settings` row, `experiment:<experiment_id>`,
holding JSON that the gateway reads strictly (`serving/config/experiments.py`).
A row it can't read never runs, and Admin lists it so you can delete it.

| Field | Default | Meaning |
|---|---|---|
| `experiment_id` | | 1–48 lowercase letters, digits or hyphens, starting and ending with a letter or digit; not `settings` |
| `name`, `notes` | | A label, and free text |
| `source_model` | | The model whose requests are sampled, by its canonical id: an alias is refused |
| `variant` | | What the shadow changes, as above |
| `rate` | | The share of the source's requests sampled, above `0` and at most `1` |
| `sample_by`, `salt` | `conversation`, a new salt | What a sample is: a whole `conversation`, every request of a `caller`, or each `request`. Lowering the rate keeps a subset of the samples, and experiments sharing a salt sample the same requests |
| `filters` | every API its variant serves, every role, `interactive` only | `surfaces`, the APIs whose requests are sampled: `chat` (`/v1/chat/completions`), `completions` (`/v1/completions` and `/completion`), `messages` (`/v1/messages`, for a route target) and `responses` (`/v1/responses`), at least one. Then `include_roles`, `exclude_roles`, `exclude_users`, `exclude_projects`, `exclude_organizations`, `research_consent_only`, `stream` (`any`, `stream`, `non_stream`), `source` (`interactive`, `batch`, `any`) and `max_prompt_chars` |
| `caps` | 4, USD 10, none, 300 s | `max_in_flight` shadows at once per process (at most 64), `daily_budget_usd` and `daily_requests` per UTC day across processes, `timeout_s` per shadow (at most 900). `null` lifts a daily cap |
| `priority` | `lowest` | `lowest` sends shadows at the lowest upstream priority, `faithful` at the user's |
| `store_text` | `false` | Keep the prompt and both answers; see [Results](#results) |
| `state` | `stopped` | `running` or `stopped` |
| `expires_at` | 7 days after creation | A running experiment stops at this time, at most 30 days ahead |
| `allow_shared_capacity` | `false` | Accept a target that competes with users' requests; see [Engine targets](#engine-targets). Shadows are then capped at 2 at once per process |
| `version` | | Raised by every save. Each result records the version it ran under |

Three settings apply to every experiment. You change them on the Experiments
tab or with the endpoints below; they aren't on the Settings page.

| Setting | Default | Meaning |
|---|---|---|
| `experiments_enabled` | off | The kill switch. Off, nothing runs in shadow; the experiments and their results are kept |
| `experiments_max_in_flight` | `8` | Shadows one process runs at once, across every experiment (at most 256) |
| `experiments_retention_days` | `30` | Days a result is kept (at most 365) |

With several processes, keep in mind:

- In-flight caps count per process, so N processes run up to N times as many
  shadows.
- The daily caps add up every process's shadows through the results table,
  which each process reads every minute. So an experiment can run over them by
  what the other processes run in between.
- A save applies at once in the process that made it, and in the others within
  about ten seconds.
- A process that can't reload the experiments for a minute treats all of them
  as stopped.

## Engine targets

A running experiment is saved only if its target can take shadows without
competing with users. Otherwise the save answers `422`, naming the reason. That
happens when:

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

If an experiment must run on production's own capacity, set
`allow_shared_capacity`. It accepts a target that serves users or shares their
key or engine. A shadow then holds one of the key's outbound slots, or adds
load to the engine, for as long as it runs.

A stopped experiment may name any target; the list reports what's wrong with
it in `variant_problem`. A running experiment whose target stops qualifying
(say, the route is given weight) is listed as inactive, `variant_unavailable`.

A saved experiment also carries `warnings`:

| Warning | Meaning |
|---|---|
| `new_upstream` | The target reaches a host none of the source's live routes uses |
| `staging_target` | The target is a staging route: the staging gateway keeps what it receives under its own retention, beyond this gateway's account deletion |
| `text_not_stored` | `store_text` is set, but this deployment does not store full content |
| `circuit_open` | The target's circuit is open in this process |
| `unpriced_target` | A daily budget is set, but the target has no price, so its shadows count as free |

## Starting and stopping

When a save would run more than the stored experiment, or run something else,
the gateway asks you to confirm. It answers `403` with `error_code`
`ADMIN_CONFIRMATION_REQUIRED` until the body carries your `password`, or `""`
when your account confirms with an authenticator code or a fresh single
sign-on.

These ask you to confirm:

- starting an experiment, or running a stopped or expired one again;
- for a running experiment: another variant or source, another sampling unit or
  salt, a higher rate, looser filters (more surfaces among them), a higher or
  lifted cap, a later expiry, `faithful` priority, text storage or shared
  capacity;
- turning `experiments_enabled` on, and raising either limit.

These never ask: stopping, deleting, narrowing, editing a stopped experiment,
switching off and lowering a limit. So `ADMIN_TOKEN` can always stop
experiments, and can never start them. Every other check runs first, so a save
that would be refused spends no password attempt.

Saves are optimistic. A save names the `version` it edits in
`expected_version`, or `null` to create an experiment, and answers `409` if the
stored experiment changed since. Stopping retries a stop that raced another
save.

Saves, stops, deletions and setting changes are audited as
`experiments.create`, `.update`, `.stop`, `.delete` and `.settings`. Starting
or widening an experiment, turning experiments on and raising their limits are
also reported as
[dangerous administrator actions](deployment.md#administrator-activity).

The experiments and the three settings are in the configuration backup, and
restoring them is a security-relevant change. A restored experiment that would
run must end within 30 days, as a save requires.

## How a request is copied

A request is copied as it arrives, once it's authenticated and admitted (its
key, its quota and its concurrency), before any of its own handling runs. A
request refused there has no answer to compare with, so it's never copied. Each
covered route declares the copy point (`capture_for`, in
`serving/experiments/edge.py`) as its last dependency, after the ones that
admit the request.

### Which requests an experiment takes

An experiment copies the requests that name its source model, reading an alias
as the model it names. On `/v1/messages`, an Anthropic model name and a
trailing context marker such as `[1m]` are read as the Messages API reads them.
A request naming an auto model isn't copied, even when auto mode picks the
source model for it.

The first running experiment, in `experiment_id` order, whose sampling picks the
request and whose filters let it through takes it; no other experiment copies
it. A request no experiment takes leaves no row.

These are never copied:

- a synthetic probe;
- a request pinned with `X-Route-Pin`;
- a body that isn't a JSON object naming a model (the request is answered as it
  always was);
- the playground and embeddings;
- any request while the process hasn't read the route table for a minute, or
  holds 4,096 samples waiting for an arm.

### How the shadow runs

The shadow runs in a task of its own, apart from the user's request. Their
answer never waits for it. Neither a disconnect nor the gateway's timeout ends
it; only the experiment's `timeout_s` does.

It replays the request through the gateway's own handling of its API, in
process, as the batch worker runs an item: the body read again from the bytes
the client sent, in the same stream mode, through the same checks and
translation. A legacy prompt becomes a chat message as it does for the user,
and a Responses request reads its `previous_response_id` history as its owner.
Only two things differ: the variant's part, and the services the replay is
handed, which write nothing of the user's
(see [What a shadow can change for users](#what-a-shadow-can-change-for-users)).

A prompt variant's change is made to the shadow's own reading of those bytes,
after a legacy prompt becomes a chat message. The body the user's request is
served from is never changed.

The shadow runs:

- under a request id of its own, `shd_` and 24 hex digits, which the user's
  `api_logs` row records in `metadata.experiment` with the experiment's id and
  version;
- as the user, with their id, role (`free` when there is none) and access, so
  its access checks answer as the user's did; but named
  `experiment <experiment_id>`, and with the affinity key derived from their
  key moved into the experiment's own namespace, so a conversation's shadows
  keep to one key and endpoint of the target without sharing the user's;
- without a spend check, project, spend reservation or concurrency slot:
  nothing is billed or counted against the user, and its would-be cost is
  worked out from the target's price;
- at the lowest upstream priority, or with `faithful` at the user's, and
  without waiting for an upstream slot: a shadow that finds none free ends as
  `no_capacity`.

Where the shadow goes depends on the target:

- A route target runs on exactly that route, whatever its weight, outside every
  router. It records no endpoint health and changes no routing state.
- A target naming a model but no route picks among that model's weighted
  routes by weight, alike for every request of one sample unit.
- A route behind a Nimbus admission process is sent the terms the target
  model's router plans for it.
- A router target goes through that model's live router, which learns from the
  shadows as from any request of its own. That router may set the upstream
  priority itself, as a Fixed router does, so a row's
  `metadata.upstream_priority` is what the shadow asked for.

Whatever the target, the shadow's row names the target's model and endpoint and
is priced at the target's price.

A request to `/v1/messages` (or `/anthropic/v1/messages`) works without a
router: it picks one route of its model itself, and keeps that route's endpoint
health, prefill load and admission terms itself. Its shadow runs the same
handling, handed a dispatch in place of those (`MessagesServices.dispatch`,
built as a `MessagesTarget` in `serving/experiments/variants.py`):

- the target route;
- a health registry that admits every request and records nothing;
- a prefill tracker of its own;
- the target model's admission terms, under a session namespaced to the
  experiment.

The body is replayed as the user sent it, the `anthropic-beta` header included.
A Messages request that the small-call reroute could send to another model
isn't run in shadow (see `rerouted` below), since its answer may not come from
the source model at all.

A batch item is copied the same way when its experiment's `source` filter takes
batch items. That covers a chat or Responses item naming a model (a Messages
item isn't copied), around the item's execution in the batch worker. Its shadow
runs as a batch item runs, through the same checks and with no stored Responses
history, and the user's arm is read from the item's row.

### Declined samples and shadow statuses

A sample the gateway doesn't run is declined, and its row says why:

| `decline_reason` | Why |
|---|---|
| `target_unavailable` | The target no longer qualifies (see [Engine targets](#engine-targets)), or a router target's router is not running in this process |
| `rerouted` | A `/v1/messages` request the small-call reroute could send to another model: the reroute is on (`reasoning_small_call_reroute_enabled`), and the request asks a reasoning model for a small answer |
| `capability` | The target lacks what the request uses: tools, structured output, an input modality, a context window as long as the prompt (with a prompt variant's text added), or, for a route behind an admission process, which serves only streams, a request that goes upstream as a stream. A target naming no route picks among the routes that have it |
| `prompt_not_editable` | A prompt variant's request has no place for its change: no user message, or a part of the prompt of a shape no API takes |
| `backoff` | The target is backing off: a shadow to it timed out, failed to connect or lost its connection, reported an error in its stream, answered 429 or 5xx, or found no capacity. The wait is 30 seconds, doubling to 15 minutes; a shadow that succeeds ends it |
| `daily_budget`, `daily_requests` | The experiment reached a daily cap |
| `global_cap`, `experiment_cap`, `target_cap` | Enough shadows are running already: in this process, of this experiment, or to this shared-capacity target |

A shadow that ran ends with one of these statuses:

| `status` | Meaning |
|---|---|
| `ok` | It answered |
| `error` | It failed: with an HTTP status (`error_class` `http_<code>`), a broken connection, or an error in its stream |
| `timeout` | It ran past `timeout_s`, or its upstream timed out |
| `no_capacity` | Nothing reached the target: no free upstream slot or key, an engine declining it, every circuit open |
| `not_sent` | The gateway would not send it, for a reason of the request's own: its media, keys kept for roles above its caller's, or a prompt with no place for a prompt variant's change (`prompt_not_editable`). The target is not backed off |
| `cancelled` | The gateway stopped it; `error_class` says why: `experiment_stopped`, `experiment_expired`, `experiment_deleted`, `experiments_off`, `config_stale`, `draining` or `shutdown` |

Shadows stop within about a second when their experiment is stopped, expires
or is deleted, when experiments are switched off, and when the process hasn't
reloaded the experiments for a minute.

During a release, a draining process copies nothing more and cancels the
shadows still running five seconds later; a process shutting down gives them
two. The release waits until every shadow has ended and every row is written
(`experiments_unwritten`), but never for a row that was dropped.

### What a shadow can change for users

A shadow's answer, status and errors never reach the user. Theirs come from
their own request alone, and a shadow that fails becomes its row.

What a shadow can cost users is load:

- It's handled in the gateway's own process, so handling it (though not waiting
  for its target) adds about as much load as the request it copies. With every
  request of a model copied, users' requests took a millisecond or two longer
  at the median in a local test.
- A slow or hanging target holds one upstream connection per shadow until the
  experiment's timeout. Once the in-flight caps are reached, new samples are
  declined, never queued, so the load doesn't grow with the slowness.

Beyond that, a shadow reaches users only through capacity its experiment
chooses to share, described at the end of this section.

The replay is handed services built for the one shadow from the live ones
(`serving/experiments/shadow.py`). They read what the user's request reads, and
keep or drop what it writes:

| The user's request | Its shadow |
|---|---|
| Logs its `api_logs` row | Keeps the row it would have logged, as its arm of the result |
| Charges its cost to the user's spend, quota and project | Prices the request and charges no one |
| Stores its Responses turn | Reads the user's stored history and stores nothing |
| Logs a rejection row when it is refused | Logs none |
| Changes the routing state of the user's routers: endpoint health, claims, affinity, prefill load, feedback | Reaches its target through no router users' requests go through, and a route target through none at all |
| Holds a concurrency slot | Holds none |
| Raises alerts from its error logs | Raises none |

Router mode is the one exception, by design: the target model's router learns
from its shadows, and its circuit alerts fire as for any use of it. That's why
a router target must be a model only administrators use, none of whose routes
shares an endpoint id with a route users reach.

As a safety net, each store a shadow must never write checks as well. A write
made in a shadow is skipped, counted, and logged once per experiment and kind
as `experiment_isolation_breach`. That log line reaches the alert rules, as no
other log line of a shadow does. These guards catch a wiring mistake; they
aren't how a shadow is kept apart, and they should never fire. The experiments
list reports their counts in this process as `isolation_breaches`, by kind:
`api_log`, `spend`, `shared_spend`, `response_save` and `rejection`.

An experiment that sets `allow_shared_capacity` accepts two effects:

- On a shared provider key, a shadow holds one of the key's outbound slots
  while it runs. A 429 or failure it receives lowers the key's shared limit or
  mutes the key, as it would for any request.
- On a shared engine, a shadow adds load, bounded by the cap of two shadows per
  process, and by the lowest priority where the engine schedules by priority.

## Results

Each sample leaves one row in `experiment_results`, never in `api_logs`, so
nothing that bills, rolls up or alerts on requests counts a shadow. The row
holds the user's outcome (the *primary* arm) beside the shadow's: status,
endpoint, latency, time to first token, tokens, cost, finish reason and error.
A declined sample keeps a row too, with its
[`decline_reason`](#how-a-request-is-copied), so you can still see what was
dropped under load.

A row is keyed by the shadow's request id, given when the sample is taken; the
user's request id (`primary_request_id`) is filled in once it is known. The row
also records the experiment's `version` when the sample was taken and the
variant's `kind`, so results can be read for one version, for instance since
the last edit.

Both arms are read from the `api_logs` row the same code builds: the user's
from the row their request logs, the shadow's from the row its replay would
have logged. So latency, time to first token, tokens, cost, finish reason,
endpoint and error are measured alike for both, and as request logs measure
them. Each arm's latency runs from its own start; how long after the user's
request arrived the shadow started is recorded as `shadow_started_after_ms`.

Some arms end without logging a row:

- A request that ends without logging a row is recorded with the status it was
  answered with, such as a `503` when no route could take it.
- A batch item cut short, which its batch settles, is recorded with a `504` at
  the item's deadline, or a `499` otherwise.

The two answers are compared by their text, which is also what a sample's
**Details** show when the text is kept:

- For a chat reply, that's its content followed by each tool call on a line of
  its own, such as `[tool_call] get_weather({"city": "Paris"})`. A reply with
  neither is read by its reasoning.
- For a Messages answer, it's the text and `tool_use` blocks in their order, or
  the thinking if there are none. Its finish reason is the message's
  `stop_reason`, such as `end_turn`.
- Tool-call arguments are written out again as JSON, so two calls with the same
  name and arguments count as the same answer, whatever their ids and however
  an engine spaced them. Arguments that aren't JSON are kept as sent.

The shadow's arm is written as soon as the shadow ends, and the user's
completes the row when it comes. A sample waits for its user's arm until 30
seconds after their request ended. It waits at most as long as a request may
run, plus a minute: `REQUEST_TIMEOUT_SECONDS` and
`STREAM_REQUEST_TIMEOUT_SECONDS` together, or the hour a batch item may take if
that's longer, and six hours when the stream cap is removed. The sample is then
written as it stands, and an arm that comes later is lost.

Rows are written one at a time from a queue of 2,048. When the database can't
keep up, the oldest is dropped, never a request's own row.

### Text and retention

The prompt and both answers are kept only when the experiment sets
`store_text` and the deployment stores full content (`DB_STORE_FULL_CONTENT`),
bounded as request logs are. Otherwise each answer keeps its length and a keyed
hash, enough to count identical answers. For a prompt variant, the sample keeps
the user's prompt as they sent it; the shadow's was that prompt with the
version's change.

Rows are deleted after `experiments_retention_days`. Deleting an experiment
deletes its results, and an hourly job removes any left behind an hour later.
An account's permanent deletion removes the rows that name it.

### The summary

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

## The Experiments tab

**Admin → Experiments** has two sections, **Experiments** and **Results**.

**Experiments** shows the kill switch and the two limits, and warns when the
process that answered hasn't reloaded the experiments for a minute. Each
experiment shows:

- its name, id and version;
- the share of the source model's requests it samples, and the APIs it copies;
- its kind and variant, with its warnings;
- whether it runs now, or why not;
- its shadows and their cost today, against its caps;
- its expiry, with **Results**, **Edit**, **Start** or **Stop**, and
  **Delete**.

An experiment whose shadows attempted a write the isolation guards stopped is
marked **Isolation breach**, and a notice above the table names the writes.
Report each one: it's a fault. A stored experiment the gateway can't read is
listed above the experiments, so you can delete it.

### The editor

The editor groups the fields: the experiment; what is copied and what its
shadow changes (the source model, the kind, where shadows go and the target);
sampling; which requests, the APIs among them; caps; and running.

The kind is **Engine** or **Prompt**. A prompt variant adds a section for the
text to add to the system prompt and to the last user message, each at its
start or its end. The table shows that text beside the target, and starting the
experiment shows it in full, with a note when a researcher wrote it.

The route picker offers every route of the target model, weight-`0` and staging
routes included, and says which are disabled and which serve users. For a
router target, the editor:

- names a route whose endpoint id a route of a model users reach also has,
  which the gateway refuses (see [Engine targets](#engine-targets));
- leaves the Messages API unchecked, since a router target takes none of its
  requests.

A new experiment copies every API its target serves. An API the console
doesn't know, saved through a newer gateway, is kept as it is.

The editor checks what it can before saving, and shows the gateway's reason
when a save is refused. A save that runs more, or elsewhere, asks for your
password, or the code or single sign-on your account confirms with, as
described under [Starting and stopping](#starting-and-stopping).

If someone else edits at the same time:

- When another administrator saved the experiment since you opened it, your
  changes are kept. Saving again replaces their version, or
  **Load the stored experiment** starts again from it.
- An experiment deleted while you edit it is created again from your changes.

Starting an expired experiment opens the editor, so you can set a new expiry
first.

### Reading results

**Results** shows one experiment at a time. Its picker lists every stored
experiment, stopped and expired ones included: running ones first, then the
most recently saved. It compares the two arms over 1 hour, 6 hours, 24 hours,
7 days or 30 days, for every version or for one, as described under
[Results](#results), and lists the samples, newest first, by outcome.

A sample's **Details** show both arms in full, with the prompt and both answers
when the experiment kept them. A version other than the current one is marked
as such, since what the experiment runs may have changed since.

The address keeps the experiment, the window and the version
(`?experiment=<experiment_id>&window=7d&version=3`), so a link opens the same
view. Each experiment's **Results** opens its own.

## Known limits

- A request naming an auto model is not copied, so an experiment does not see
  the requests auto mode sends to its source model.
- A shadow is handled in the gateway's own process and adds about as much
  load as the request it copies, so the rate decides what an experiment costs
  users in latency.
- In-flight caps count per process, and the daily caps learn of the other
  processes' shadows up to a minute late.
- With `allow_shared_capacity`, shadows share the key's slots, shared limit
  and mutes, or the engine's load, with users' requests.
- A router target's routing state and circuit alerts change with its shadows,
  which is why it must be a model only administrators use.
- A shadow fetches again any remote media its request links to.
- Not copied: embeddings, the playground, `/v1/messages/count_tokens` and
  Messages batch items. A `/v1/messages` request the small-call reroute could
  take is declined as `rerouted`, and a router target takes no Messages
  requests.
- A staging target keeps what it is sent, under its own account.
- A prompt variant only adds text, to the system prompt or the last user
  message; nothing replaces or removes part of a prompt.

## Admin API

Every endpoint is behind admin authentication, under `/admin/experiments`:

| Endpoint | Purpose |
|---|---|
| `GET` | Every experiment, whether it runs now (`active`, `inactive_reason`), its warnings, its spend today, whether this process applied the stored version (`applied_here`), and the writes of its shadows the isolation guards stopped in this process (`isolation_breaches`); the global settings; unreadable rows |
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
