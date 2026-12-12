# Experiments: users' requests run again in shadow

Status: accepted, built in four stages (section 10), all implemented:
experiments can be saved, started, stopped and read, from Admin → Experiments
or the Admin API, and the gateway runs shadows of requests to the chat,
completions, Responses and Messages APIs and of chat and Responses batch
items. For what exists now, see
[Experiments](../../developer/experiments.md).

This record replaces the traffic-mirroring design of 2026-12-03, which copied a
request late, inside `execute_chat`, and sent the copy straight to one adapter
or router. That could compare engines only, on the chat-shaped endpoints only.
Here the copy is taken as the request arrives and replayed through the
gateway's own pipeline, so later kinds of experiment can change other parts of
the gateway.

## 1. Purpose

Try a change to the gateway on real traffic without users noticing. For a
sampled share of one model's requests, the gateway runs the request a second
time, **in shadow**, with one part of the gateway changed (the experiment's
**variant**), throws the shadow's answer away, and records both outcomes side
by side.

The alternative in use was to give a candidate route weight, as staging canary
routes do: users then get the candidate's answer, a candidate failure cuts
their stream short, and when another route fails, renormalization moves a
third, a half or all of the traffic onto the candidate. A shadow removes both
effects.

Decisions:

- **What changes**: engine variants first: another route of the same model
  (including a new engine on a weight-0 route), another model, another router,
  and a staging gateway. A variant has a `kind`, and later kinds change other
  parts of the gateway (section 8). The second kind, `prompt`, adds text to
  the shadow's prompt (section 8.1).
- **Where the copy is taken**: after authentication and admission, before any
  other part of the request path runs (section 4).
- **What the copy runs**: this gateway's own pipeline, in process, with the
  variant applied (section 5).
- **Recording**: metrics always; text only when an experiment asks for it
  **and** the deployment stores full content (`DB_STORE_FULL_CONTENT`). Each
  result records the experiment version it ran under.
- **Control**: live from Admin, no restart, in a tab of its own, Admin →
  Experiments, with the experiments and their results.
- **Scope**: the source model's requests on the chosen APIs, narrowed by
  per-experiment filters and caps.

The invariant everything below serves: **a shadow never changes the user's
answer, bill or quota, their `api_logs` row or stored state, or the routing
state of the routers that serve them, and adds to their latency only the work
of handling it in the same process.**

```text
client ─► authentication ─► admission (slot, spend) ─► capture_for(surface) ─► handler ─► user's answer
                                                          │ sampled: raw body, allowed headers, caller
                                                          └─► shadow task (fresh context)
                                                                └─► the same executor, shadow services
                                                                      engine variant: the serving plan
                                                                └─► pair registry ◄── primary's row
                                                                      └─► experiment_results ─► Admin → Experiments
```

## 2. Experiments and settings

An experiment is one `site_settings` JSON row, `experiment:<experiment_id>`,
following the queue-wait offload pattern: strict decode (unknown keys, schema
versions or variant kinds refuse the row, which then never runs), a `version`
for optimistic saves, and `ExperimentResolver` holding every experiment for
synchronous reads on the request path, fenced by a generation counter so a
slow reload cannot bring back an experiment an administrator just stopped. A
resolver that has not reloaded for 60 seconds reports no running experiment.
The fields are listed in the developer page; the code is
`serving/config/experiments.py`.

The variant is stored as `{"kind": ..., ...}`. Each kind is a class in
`VARIANT_KINDS` that decodes, encodes and checks itself; its serving plan
(section 5) lives in `serving/experiments/variants.py`, so a new kind is one
more class and one more plan. Because the decode is strict, an older process
never runs a kind it does not know.

The `surfaces` filter names the APIs whose requests an experiment takes:
`chat` (`/v1/chat/completions`), `completions` (`/v1/completions` and
`/completion`), `messages` (`/v1/messages`) and `responses` (`/v1/responses`).
By default it takes every API its variant serves: a router target serves every
API but Messages, which sends each request to one route without a router, and
a save naming `messages` for a router target is refused.

Three global runtime settings, edited only through the experiment endpoints:
`experiments_enabled` (the kill switch, off), `experiments_max_in_flight` (8
per process) and `experiments_retention_days` (30).

## 3. Engine targets and the routing boundary

An engine variant is `{"kind": "engine", "target": {"mode", "model",
"route_id"}}`.

| To compare | Configure | Runs |
|---|---|---|
| Another route of the same model | route mode, `model` = source, `route_id` required (none would be an A/A test) | Exactly that route, through `LeafBackend` |
| The staging gateway | route mode on the model's staging route, set to weight 0 | As above |
| A different model | route mode, `model` = B, a `route_id`, or none for a deterministic weighted pick among B's live routes | `LeafBackend` |
| A different router | router mode, `model` = B, an admin-only model with its own routes, router and a positive weight | B's live router: `get_cached_router(B)`, or the shared `FixedRouter` when `get_router_name(B) == "fixed"`, as `AppliedOffloadPolicies` resolves it; never `get_router`, which builds a router nobody starts |

**Route mode runs outside every router.** No router chose the endpoint, so the
shadow records no endpoint health, takes no dispatch claim or half-open probe
slot, uses no affinity or prefill lease and sends no RouteWise feedback. This
is deliberate: `apps/backend/routing/AGENTS.md` keeps that state with the
router that chose an endpoint, and a weight-0 route has none. A leaf keeps no
state of its own, so running one directly duplicates nothing. Stage 2 adds a
backoff of its own (section 6), because no circuit protects such a target.

**Router mode changes B's state on purpose**: circuits, RouteWise learning,
quota. That is why B must be a model only administrators may use, and not one
reserved for an application: an application's requests are not held to a
reserved model's role (`serving.model_access`), so such a model serves users.
For the same reason none of B's routes may have the endpoint id
(`endpoint_id_for_adapter`: the `endpoint_id`, or else the provider label) of
any route of a model that serves users, whatever that route's weight: health
records, claims and circuit pages are keyed by endpoint id
(`routing/endpoint_health.py`), so B's router would act on the users' route.

At save time a running experiment is refused (`422`) when its target cannot
take shadows: a missing or ambiguous route, a route or provider an
administrator disabled (`FixedRouter.route_admin_exclusion`), a composite
(hedged) route, a router target users may use or one sharing an endpoint id
with them, and, unless the experiment sets `allow_shared_capacity`, a target
that serves users or shares a provider key or a self-hosted engine (host and
port) with a route that does. A model serves users unless only administrators
may use it and no application reserves it. An open circuit
(`EndpointHealthRegistry.circuit_state`) and a missing price are warnings,
since the first is one process's transient state and a self-hosted engine
legitimately costs nothing.

When a copy is taken, the same checks decide it, declined as
`target_unavailable` when they fail, because routes change after a save, and
because a restored experiment is not checked against routes when it is
restored. Each copy also needs every capability the request uses: tools,
structured output, modalities, the context window, and, on a route behind an
admission process, which serves streams only, a request that goes upstream as
a stream (`capability`). A target behind a Nimbus admission process takes its
admission terms from the target model's `NimbusRouter.surface_plan`.

## 4. The copy point

The copy is taken by a dependency, `capture_for(surface)`
(`serving/experiments/edge.py`), declared **last** on each covered route, after
`enforce_user_concurrency` and `release_unstarted_chat_streams`: the chat
completions route, both routes in `compat.py` and the Responses create route.
FastAPI resolves dependencies in declaration order, so a request refused for
concurrency or spend has raised before this one runs; a request with no
primary has nothing to compare against, and copying it could multiply load. An
async dependency runs in the request's own task, so what it writes into the
request context reaches the handler, as `publish_caller_role` and the spend
admission already rely on; only `RequestIdMiddleware` resets that scope.

It returns at once, after about one dictionary lookup, when the kill switch is
off, no running experiment covers the surface and the requested model (aliases
resolved), the request is a synthetic probe or carries `X-Route-Pin`, or the
body is not a JSON object with a string `model`. It never raises: the handler
answers a bad body as before.

Filters and sampling read the body Starlette already parsed and cached,
without changing it. A sampled request keeps its **raw bytes**, which the
shadow parses itself: the handler's in-place rewrites never reach the copy,
and a request that is not sampled pays for no parse or copy. Only allowed
headers are kept (reasoning passthrough, the session headers, the user agent),
never authorization or cookies.

For a sampled request it then checks capability and the caps, dropping rather
than queueing; registers the pending pair; writes `EXPERIMENT_FORK =
(experiment_id, version, shadow_request_id)` into the request context, a new
request-scoped key; and starts the shadow task. At most one experiment takes a
request: the first running one, by id, whose sampling and filters take it.
Batch items take the same path from `serving/batch/dispatch.py::_dispatch`,
in the item's context after `reset_request_scope`, when the `source` filter
allows batch.

An experiment matches the model the client asked for, aliases resolved, and
only a routed model: the source must be one at save. A request naming an auto
model is therefore not copied, not even for an experiment on the model auto
mode picks for it, since the copy is taken before auto mode runs; and a shadow
never runs auto mode.

## 5. Shadow replay

The shadow replays this gateway's own pipeline in process, as the batch worker
already re-enters the executors (`serving/batch/dispatch.py`), with the
variant applied.

**Task.** A task of its own, created in a fresh `contextvars.Context` and held
by the runner, which cancels it when its experiment ends and drains it on a
release handoff and at shutdown. It runs outside the request's cancel scopes:
neither a client disconnect nor the gateway timeout ends it, only the
experiment's own `timeout_s`.

**Seed.** The fresh context (`shadow_context`) holds a `shd_` request id; the
primary's arrival time, pricing time and pricing snapshot, so both arms measure
from the same instant; the caller's role, as `publish_caller_role` sets it
(without it the key pool treats the caller as internal and offers reserved
keys); no waiting for an upstream slot; the experiment's priority; and
`SHADOW_RUN`, the experiment's id. Never a project id, a spend reservation, an
engine hold or the dispatch watch.

**Caller.** The same caller, with three changes: no `spend_check`, which only
feeds usage reports; the key hash replaced by `shd:<experiment>:<hash>`, which
namespaces the affinity key and the key pool's affinity for every kind of
caller, grants and anonymous callers included; and a `user_name` naming the
experiment, so alert text never names the user. The real `user_id` and
`agent_grant_id` stay, because the auto mode session key and the Responses
owner key depend on them, and so does every field the access check reads
(`serving/model_access.py`), so the shadow's access checks answer as the
primary's did.

**Execution.** An `ExecutionContext` whose origin holds the captured path,
headers and client address as values, never the `Request`; untracked
admission; the shadow's own deadline; and a new optional `shadow` field, None
for real traffic.

| Surface | Runs |
|---|---|
| chat | `execute_chat` with the shadow's chat services and online options; batch options for a copy of a batch item, as its primary had |
| completions | the same, after `legacy_prompt_to_chat`, factored out of `compat.py` |
| responses | `execute_responses` with the shadow's chat services and a `ShadowResponseStore`; no store for a copy of a batch item, as its primary had none |

A streamed shadow is read the way its HTTP renderer reads it (Responses primes
its stream first), then closed.

**Shadow services** are built for each copy from the live ones: the same
classes, reading through and writing nowhere.

| Service | In the shadow |
|---|---|
| `router` | `RouterView`: the live route table (`routes`) and batch route resolver, which the chat path reads; any other attribute raises |
| `model_router_registry` | `ShadowRegistry`: answers every model with the serving plan's dispatcher |
| `log_store` | `ShadowLogStore`: truthy, since chat builds its row only when there is a log store, and never used: any attribute raises, so a new use cannot slip past the tests |
| `completions_logger` | `CapturingLogger`, a `CompletionsLogger` whose `schedule_log` keeps the would-be `api_logs` row (the first, when a request logs two) and queues nothing |
| `cost_tracker` | `CostTracker(op_store=None)`: prices the request and attaches the cost, records no spend |
| `app_services` | `ShadowAppServices`: no auto mode, log store, runtime settings or experiments |
| `response_store` | `ShadowResponseStore`: reads pass through for `previous_response_id`, `persist_enabled` follows the live store, `save` does nothing |

**The serving plan.** For an engine variant, `plan_engine` picks the target
and `EngineDispatch` serves it:

| Target | Dispatch | Routing state written |
|---|---|---|
| route | `LeafBackend.for_binding(binding_for_adapter(...))` on that route, which may be weight 0 or staging | None: a leaf keeps no health, claims, affinity, prefill or feedback |
| model | B's live routes, picked by weight deterministically, through `LeafBackend` | None |
| router | B's own live router | B's only: B is admin-only and owns its endpoint ids, both checked at save |

A leaf adds no `_routing` block, without which the shadow's row would find no
endpoint or price. The dispatcher attaches the target's routing information
instead, as `FixedRouter` does through `merge_adapter_routing` (endpoint id,
provider, base URL, `adapter_pricing_snapshot`), to a reply and as a stream's
first frame, so the shadow is priced at the target's price and names its
endpoint. The row a replay builds names the model the request asked for, so
the shadow's outcome names the target model as the one that served it. A route
behind an admission process gets the target model's terms. Isolation from the user's routers comes from
composition: the shadow is handed their route table, never their dispatch, as
`apps/backend/routing/AGENTS.md` asks of correctness-critical lifecycle state,
so routing checks no flag. In router mode B's router sets its own priorities,
and B's circuit pages still fire, as for any use of B.

## 6. Isolation

| Effect | Stopped by | Backstop |
|---|---|---|
| An `api_logs` row | `ShadowLogStore` and `CapturingLogger` | A guard in `log_request` |
| Billing and quota | No op store in the cost tracker, no `spend_check`, spend reservation or project | Guards in the spend ledgers' `record` |
| Stored responses | `ShadowResponseStore` | A guard in `ResponseStore.save` |
| Auto mode sessions | Never reached: a request naming an auto model is not copied, and the shadow's app services have no auto mode | |
| Rejection rows | No log store in the app services view, no `Request` in the origin | A guard in `log_rejection_from` |
| Health, claims, affinity, prefill and feedback on users' routers | The serving plan and the namespaced affinity key | Tests for each surface |
| Circuit pages, which are direct webhook calls, not log lines | Written only by health records, which a shadow writes only in router mode, for B's own endpoint ids | The save-time checks |
| Concurrency slots and interactive load | Untracked admission | |
| Alerts from log lines | `AlertingLogHandler.emit` drops records emitted under `SHADOW_RUN`, except `experiment_isolation_breach` | |

A guard reads `SHADOW_RUN`, skips the write, logs `experiment_isolation_breach`
once per experiment and kind, and counts the hit in its process; the
experiments list reports the counts as `isolation_breaches`, which the
Experiments tab shows as a warning. Guards catch wiring mistakes; they are not the mechanism,
and each is one `if` in a store or ledger, never in routing.

**Drop, never queue**, when the global, per-experiment or per-target in-flight
cap is full; when the target is backing off (consecutive failures, 429s or
no capacity: 30 seconds, doubling to 15 minutes); when the daily budget is
spent (a database total refreshed every 60 seconds plus local additions
since); or when the daily request cap is reached. **Stop** when the kill
switch or the experiment's state changes or the experiment is deleted (a watch
checks every second), when the snapshot is stale, when a release handoff
drains (cancelling shadows still running after 5 seconds), and at shutdown
(after 2).

### What a failed or slow target does to users

| The target | Effect on users |
|---|---|
| Errors, refuses connections, or is down | None. Errors become a row. Route mode records no health, so users' routes keep their circuits and weights. No `api_logs` row, so dashboards and the failed-request alerter do not see it. Backoff means a dead target is barely contacted |
| Is slow or hangs | None on the request: a shadow holds neither the user's concurrency slot nor their connection. It holds one upstream connection, out of a shared pool of 256–4096, until its timeout. The in-flight caps drop new samples instead of queueing them, so load never grows with the slowness, and the drops are recorded |
| Is misconfigured, removed or disabled mid-experiment | None: copies are declined (`target_unavailable`, `capability`), and an unreadable experiment never runs |
| Belongs to a process that drains or shuts down | None: shadows are cancelled 5 seconds into the drain |
| Has its results read by an administrator | Bounded: own table, indexes, a 15-second statement timeout, a 20-second cache, one summary at a time; the results writer holds at most one database connection and drops result rows, never `api_logs` rows, when the database is slow |

Handling a shadow takes about as much work in the process as the request it
copies, though its wait for the target takes none: with every request of a
model copied, users' requests took 1–2 ms longer at the median in the stage 2
live check. Beyond that, the only way a shadow can reach users is shared
capacity, which an experiment must ask for (`allow_shared_capacity`, which counts as widening and caps the
experiment at 2 shadows in flight per process). On a shared provider key a
shadow holds one of the key's outbound slots for its whole generation and
never queues for one; a 429 it receives lowers the key's shared limit or can
mute the key, and backs the target off. On a shared GPU engine a shadow adds
load, bounded by the cap, the lowest priority where the engine schedules by
priority, and Nimbus terms.

## 7. Recording

One row per sampled request in `experiment_results`, never in `api_logs`
(about 26 modules read that table), keyed by `(experiment_id,
shadow_request_id)`: the shadow's id is given when the copy is taken, and the
primary's request id is filled in once it is known. Each row records
`experiment_version` and `variant_kind`; the `target_*` columns describe the
engine target of an engine or a prompt variant and stay empty for other kinds. Declined samples get a row with
a `decline_reason`.

- **Both arms from one row builder**: each arm is read from the would-be
  `api_logs` row the same executor code builds, so latency, time to first
  token, tokens, cost, finish reason, endpoint and error are measured alike.
  `CompletionsLogger.schedule_log` tags the primary's row with `experiment`
  from `EXPERIMENT_FORK`; the context is copied when the call is made, and
  stream readers start after the dependency, so every finalize path sees it.
  Text and the answer hash come from the shadow's stream or response.
- **Pairing**: a bounded registry keyed by the shadow id. The copy point's
  dependency resumes after the response, or with what the handler raised: a
  request that raised an HTTP error without logging a row (a `503` when no
  route could take it, among others) is recorded with that status, and
  otherwise the registry waits 30 seconds for a row a closing stream logs. The
  sweeper writes a partial row when one arm never arrives; when a request
  writes two rows, the first wins. The store merges arms with `COALESCE` upserts, so their
  order does not matter.
- **Writer**: a bounded queue of its own, never competing with the `api_logs`
  queue, writing under the erasure-fence protocol. Every write of a sample
  carries its account (`user_id`, `credential_owner_id`), the later arm's too:
  a write naming no account skips the fence, so once a hard delete purged the
  row, it would insert a new one that no longer names the account.
- **Text**: only with `store_text` and `DB_STORE_FULL_CONTENT`, bounded like
  `api_logs`; otherwise a length and a keyed hash, which still gives an
  identical-answer rate.
- **Deletion**: an account hard delete purges its rows in the tombstone
  transaction; an hourly job applies the retention and removes rows of deleted
  experiments after a one-hour grace. Until the retention setting has loaded,
  the job deletes nothing by age: the default could delete what a longer
  stored retention keeps.

Reads are bounded below by the experiment's creation time (`results_since`,
which ignores one after now), so an experiment recreated under an old id never
shows the old results; for that to hold for shadows still in flight across a
delete and re-create, stage 2 stamps a row's `created_at` with the time the
copy was taken. Reads can be narrowed to one version, and the summary always
lists the versions its window holds, so the console can offer them.

## 8. Other kinds

A kind can act at three explicit points: **before replay**, transforming the
captured body; on the **services**, replacing one as `engine` replaces the
dispatcher; and in a **pipeline stage** that reads `ctx.shadow.variant`.
`prompt` (section 8.1) is built and acts before replay; the others are not
built yet.

| Kind | Changes | Acts |
|---|---|---|
| `request` | Request parameters, such as `temperature` or `max_tokens` | Before replay |
| `auto_mode` | Another auto mode tier or policy | In the auto mode stage |
| `gateway` | Forwards the raw captured request to another deployment, such as staging | On the services: the replay itself is replaced |
| `pipeline_stage` | One stage of the request path, behind its own switch | In that stage |

Each needs its own decode, checks, widening rules and isolation review before
it ships; the strict decode keeps it from running on a release that does not
have it.

### 8.1 `prompt`: text added to the shadow's prompt

Accepted 2026-12-08 (issue #2027), so that research can change a prompt (add
"Be concise.", say) and compare the answers with the users'. A prompt variant
is an engine target plus a change:
`{"kind": "prompt", "target": <engine target>, "system": <edit> | null,
"user": <edit> | null}`, at least one edit set. An edit is
`{"at": "start" | "end", "text"}`, 1 to 2,000 characters and not only
whitespace, kept as written (`PromptVariant`, `PromptEdit` in
`serving/config/experiments.py`).

- **Only adding text.** `system` adds to the system prompt and `user` to the
  last user message. Replacing or deleting part of a prompt is not built, and
  request parameters remain `request`'s. A shadow must go somewhere and is
  never handed the user's routers, so the change does not come without a
  target.
- **Where each API keeps it** (`serving/experiments/prompts.py`): chat and
  `/completion` in the leading `system`/`developer` messages (`start` the
  first, `end` the last, else a new first `system` message) and the last
  `user` message; `/v1/completions` as chat, once its prompt is one user
  message; Responses in `instructions` and in `input` (text, or the last
  `user` message item); Messages in `system` and the last `user` turn not
  made only of `tool_result` blocks, where text at the start goes after those
  blocks, which must lead it. Text joins text by a blank line; content made of
  parts gets a part of its own (`input_text` for Responses).
- **The last message a person wrote.** "The last user message" means the
  same on every API, so one variant is one intervention whatever API a
  request came through: answers to tool calls (chat's `tool` messages,
  Responses' `function_call_output` items, Messages turns of `tool_result`
  blocks alone) are passed over. A run of tool calls keeps the change on the
  message that started it, and the person's next message takes it over. A
  request with no such message is declined like any without a place.
- **Acts before replay.** `replay` parses the captured bytes, turns a legacy
  prompt into a chat message, then applies `change_prompt`, in the shadow's
  own task and on its own parse. The copy point computes the change only to
  size the shadow's prompt for the target's context window
  (`ExperimentRunner._shadow_needs`): `change_prompt` copies the containers on
  the way to what it changes and mutates nothing, so the user's handler reads
  the body unchanged.
- **The whole change or no shadow.** A request with no place for the change
  (no user message, or a part of the prompt of a shape no API takes) is
  declined as `prompt_not_editable`. A replay that still finds none ends
  `not_sent` with that error class, which never backs the target off. Any
  other failure to make the change at the copy point is a fault, counted
  apart (`prompt_change_failed`) and logged, and takes no sample. A `system`
  change gives a request without a system prompt one; a model whose chat
  template takes no system role answers that with an error, which counts
  against the target.
- **Checks**: an engine target's, with one difference: a route target on the
  source model may name no route (a weighted pick among the source's own live
  routes). For an engine variant that is an A/A test; here the prompts differ.
  Those routes serve users, so a running experiment needs
  `allow_shared_capacity`. Any change of the variant, its text included, is a
  `variant` widening.
- **The comparison** is the existing paired one: the user's arm is the
  control, and the summary and the samples keep their shape. The change shows
  in completion tokens, answer length, latency, cost, identical answers and
  finish reasons; the shadow's prompt tokens include the added text. Prompt
  caching can bias latency and cost: a prompt reuses a cache only as far as
  it matches an earlier one, and the change ends the match where it adds its
  text. A `user` change moves on with the conversation, which costs a later
  turn's shadow the match with an earlier shadow from the changed message on
  (at the `start`) or almost nothing (at the `end`); a `system` change
  matches the conversation's other shadows but not the users' requests. Each
  arm's cache reads are kept in every sample, and the developer guide says to
  compare them first; the summary does not compare them yet. A kept prompt is
  the user's; the shadow's was that with the change, and Admin's sample view
  says so.
- **Research** keeps the research policy unchanged, for both kinds, and the
  research API carries the change both ways (the research platform contract,
  section 4). The text is the researcher's own and is read back as it was
  proposed. The administrator who starts the experiment reads it first:
  Admin's table shows it, and the start confirmation shows it in full.
- **Compatibility**: no schema change and no new setting. An older release
  reads a `prompt` row as unreadable and never runs it, so a rollback stops
  prompt experiments and Admin lists them for deletion.

## 9. Control

A save applies in the writing process at once and in every process within
about 10 seconds; a stale `version` answers `409`. Two writes in one process
can finish in another order than they committed, so the resolver never
replaces a newer version of an experiment with an older one, and drops a save
that began before a delete of the experiment. The settings `PATCH` writes each
value only over the one it read, so a lowering judged against a value someone
has since replaced is never written (`409`). A save that runs more, or
something else, asks the signed-in administrator to confirm (`widens()`):
starting, another variant or source, other sampling, a higher rate or cap,
looser filters (more surfaces among them), a later expiry, `faithful`
priority, text, shared capacity, and turning the kill switch on or raising a
global limit. Stop, delete, narrow and switch off never ask, so `ADMIN_TOKEN`
automation can always stop experiments and never start them. Audit actions are
`experiments.*`, with the target `experiment`; widening is a dangerous
administrator action. Backup restore validates each row as the gateway reads
it, refuses an experiment that would run for longer than a save allows, and
treats the rows and settings as security-relevant.

Save warnings: `new_upstream`, `staging_target` (staging keeps what it
receives under its own account, beyond production's account erasure),
`text_not_stored`, `circuit_open` and `unpriced_target`.

The research-consent filter needs `research_consent_at` in the auth context; a
request counts as consented only if consent came at or before it.

**Admin → Experiments** is a top-level tab after Routing, with two sections.
*Experiments* lists them, with the kind and variant, the surfaces, isolation
warnings and a link to their results, and edits them with the confirmation and
retry flow of the provider routes tab, keeping the draft on `409`. *Results*
picks an experiment (stopped and expired ones included: running first, then by
last update), a window and a version, kept in the URL
(`?experiment=&window=&version=`), and shows the summary, with a breakdown by
API, and the samples, noting when the chosen version is not the current one.

## 10. Delivery

1. **Storage and control plane** (implemented): migration `0039_experiments`,
   `ExperimentStore` with the version filter and the versions list, the
   hard-delete purge, the config module with the variant kinds and the
   surfaces filter, the resolver, the three runtime settings,
   `FixedRouter.route_admin_exclusion`, `EndpointHealthRegistry.circuit_state`,
   the Admin endpoints under `/admin/experiments` with the endpoint-id
   refusal, backup and audit wiring, and the refresh and retention jobs.
   Nothing runs in shadow.
2. **Copy point and shadow replay** (implemented): the package `serving/experiments/` (the
   edge, the shadow and its services, the variants' serving plans, and the
   coordinator that takes, replays and settles copies, with the sampler,
   filters, caps and backoff, pair registry and writer); `capture_for` on the
   four routes and the batch hook; the row tag in `schedule_log`; the user's
   arm of a request that raised taken at the copy point; `legacy_prompt_to_chat`;
   the guards, their counts on the experiments list and the alert filter;
   start after routing sync and stop right after the batch scheduler, before
   pricing sync stops; `set_draining` from the release handoff, with an
   `experiments_unwritten` blocker; `research_consent_at` in the auth context.
   Its tests cover the edge (never on a refused admission, a probe, a pin or a
   body that is not an object naming a model; the raw bytes untouched by the
   `/v1/completions` rewrite; a client disconnect leaving the shadow to
   finish); isolation for each surface, streamed and not, against a target
   that answers, hangs or fails at once (the user answered while the shadow
   hangs; one `api_logs` row, theirs; no response save but theirs; nothing
   recorded on users' routers; no guard hit); each guard and the alert
   filter; the target's identity and price on the shadow's row, for a model
   target and a route of another model; router mode reaching B only;
   Responses history read as the real owner and never saved; an auto model's
   requests not copied; and a registry test that exactly the covered routes
   declare `capture_for`, last, after `enforce_user_concurrency`.
3. **Console** (implemented): Admin → Experiments with its two sections
   (section 9), and the Routing tab back to Routes and Models. *Experiments*
   has the kill switch and limits, a notice naming the writes the isolation
   guards stopped (and a pill on each experiment concerned), the experiments
   table with each kind, variant and surfaces, and the editor: a *Kind* picker
   offering Engine, the surfaces as checkboxes (a surface the console does not
   know is kept on save), and a notice naming the route of a router target
   that shares an endpoint id with a model users reach, as the save would
   refuse it. *Results* offers the versions the summary's window holds, with
   the current version and the one the address names, says when a version
   other than the current one is shown, and names an experiment the address
   names that is not stored. An expiry left as loaded is saved as stored,
   since the field shows minutes only. The charts fill in the quiet buckets the
   summary leaves out, and split each bucket's samples by what became of the
   shadow, with the user's failures as a line: the bucket counts overlap, so
   they cannot be stacked as they come. English only, like the rest of Admin.
4. **`/v1/messages`** (implemented): `execute_messages` picks its own
   adapter, prefill tracker, health registry, admission plan and small-call
   reroute from live router state, so it gets one explicit, typed hook,
   `MessagesServices.dispatch`, which keeps today's behaviour when it is None.
   The shadow supplies a `MessagesTarget`: the serving plan's route (a model
   target picks one by weight, as for chat), a private prefill tracker, a
   health registry that admits every dispatch, records nothing and never
   pages, but keeps the target's failure for the shadow's outcome, and the
   target model's admission terms under a session namespaced to the
   experiment. Rejection rows are not written for a shadow, and the shadow is
   handed no `op_store`. A sample the small-call reroute could take is
   declined as `rerouted` rather than replayed: the user's answer may come
   from the reroute's model, which the shadow would not compare with.
   `capture_for("messages")` is on both Messages paths and `messages` in
   `surfaces`, with Anthropic model names resolved as Messages resolves them;
   router targets are refused on Messages at save. A Messages request answered
   with an error, not raised, logs no row, so the handler notes the answer for
   the copy point (`note_error_answer`), which pairs it at once. An Anthropic
   answer is read as a chat answer is: its text, with each `tool_use` block a
   `[tool_call] name(arguments)` line where it stands, else its thinking; its
   finish reason is its `stop_reason`.
   The console offers the surface, leaves it off a router target and names the
   `rerouted` decline. Its tests add Messages to the isolation matrix (a
   target that answers, hangs or fails, streamed and not), and cover the
   dispatch and its registry, Anthropic names, the reroute decline, a stream
   gone idle, a 429 that backs the target off, an error answer paired at once
   and a refused shadow that writes no rejection row.

Each stage verifies against a local deployment
(`make demo DISTRIBUTION=example`): fake providers for the users' route, a
weight-0 candidate with a slower first token and an admin-only router model, a
route experiment and a router experiment at rate 1.0, and checks that the
client always gets the primary's answer, `api_logs` has one tagged row per
request, results pair up on every surface with the target's endpoint and
price, spend moves by the primary's cost only, users' routes keep their
health, no auto mode session or stored response comes from a shadow, a request
refused at admission is not copied, a stop takes effect within about 10
seconds, a client disconnect still finishes the shadow, and a killed or
hanging target leaves the client's responses as with experiments off, adding
to their time only the work of handling the shadow.

## 11. Known limits

- A request naming an auto model is not copied, so an experiment does not see
  the requests auto mode sends to its source model. An `auto_mode` kind
  (section 8) would copy them.
- A shadow is handled in the gateway's own process: handling it adds about as
  much load as the request it copies, so the sampling rate decides what an
  experiment costs users in latency (1–2 ms at the median at rate 1.0 in the
  stage 2 live check).
- Caps are per process: N processes allow N times the in-flight cap, and the
  daily budget lags by up to 60 seconds.
- With shared capacity, a shadow is coupled to users through the key's slots,
  its learned limit and its mutes, or through the engine's load; the `lowest`
  priority makes the shadow's time to first token look worse there, so the
  priority used is recorded.
- Router mode changes B's circuits, learning and quota, and B's circuit pages
  fire, by design.
- The shadow fetches remote media URLs in the request again.
- Embeddings, the playground, `/v1/messages/count_tokens` and Messages batch
  items are not covered, a Messages request the small-call reroute could take
  is declined as `rerouted`, and a router target takes no Messages requests.
- A staging gateway keeps what it receives under its own account.
