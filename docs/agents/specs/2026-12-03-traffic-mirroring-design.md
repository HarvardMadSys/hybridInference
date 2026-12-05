# Traffic mirroring for A/B tests

Status: accepted, being built in four stages (section 9). Stages 1 to 3,
storage with the Admin control plane, the data plane and the console, are
implemented: running tests copy requests to `/v1/chat/completions`,
`/v1/completions`, `/completion` and `/v1/responses`, and Admin → Routing →
Mirrors runs them. `/v1/messages` is stage 4. For what exists now, see
[Traffic mirroring](../../developer/traffic-mirroring.md).

## 1. Purpose

Compare a candidate backend with production on real traffic without users
noticing. For a sampled share of one model's requests the gateway also sends a
**copy** to a second target, throws the copy's answer away, and records both
outcomes side by side.

The alternative in use was to give a candidate route weight, as staging canary
routes do: users then get the candidate's answer, a candidate failure cuts
their stream short, and when another route fails, renormalization moves a
third, a half or all of the traffic onto the candidate. Mirroring removes both
effects.

Decisions:

- **Targets**: another route of the same model (including a new engine on a
  weight-0 route), a different model, a different router, and a staging
  gateway.
- **Recording**: metrics always; text only when a test asks for it **and** the
  deployment stores full content (`DB_STORE_FULL_CONTENT`).
- **Control**: live from Admin, no restart.
- **Scope**: all traffic of the source model, narrowed by per-test filters and
  caps.

The invariant everything below serves: **a copy never changes the user's
answer, latency, bill or quota, the primary's routing state, or anything built
from `api_logs`.**

```text
client ─► execute_chat ─► primary router (unchanged) ─────────────► user's answer
              │ maybe_fork(): synchronous, never awaits or raises
              └─► detached mirror task (fresh context) ─► target
                     route mode:  LeafBackend on one route (weight 0 and staging allowed)
                     router mode: the target model's own router
                  └─► pair registry ◄── primary outcome (CompletionsLogger observer)
                        └─► traffic_mirror_results ─► Admin → Routing → Mirrors
```

## 2. Tests and settings

A test is one `site_settings` JSON row, `traffic_mirror:<test_id>`, following the
queue-wait offload pattern: strict decode (unknown keys or versions refuse the
row, which then never runs), a `version` for optimistic saves, and
`TrafficMirrorResolver` holding every test for synchronous reads on the request
path, fenced by a generation counter so a slow reload cannot bring back a test
an administrator just stopped. A resolver that has not reloaded for 60 seconds
reports no running test. The fields are listed in the developer page; the code
is `serving/config/traffic_mirrors.py`.

Three global runtime settings, edited only through the mirror endpoints:
`traffic_mirroring_enabled` (kill switch, off), `traffic_mirror_max_in_flight`
(8 per process) and `traffic_mirror_retention_days` (30).

## 3. Targets and the routing boundary

| To compare | Configure | Runs |
|---|---|---|
| Another route of the same model | route mode, `model` = source, `route_id` required (none would be an A/A test) | Exactly that route, through `LeafBackend` |
| The staging gateway | route mode on the model's staging route, set to weight 0 | As above |
| A different model | route mode, `model` = B, a `route_id`, or none for a deterministic weighted pick among B's live routes | `LeafBackend` |
| A different router | router mode, `model` = B, an admin-only model with its own routes, router and a positive weight | B's live router: `get_cached_router(B)`, or the shared `FixedRouter` when `get_router_name(B) == "fixed"`, as `AppliedOffloadPolicies` resolves it; never `get_router`, which builds a router nobody starts |

**Route mode runs outside every router.** No router chose the endpoint, so the
copy records no endpoint health, takes no dispatch claim or half-open probe
slot, uses no affinity or prefill lease and sends no RouteWise feedback. This
is deliberate: `apps/backend/routing/AGENTS.md` keeps that state with the
router that chose an endpoint, and a weight-0 route has none. A leaf keeps no
state of its own, so running one directly duplicates nothing. The data plane
adds its own backoff (section 6) because no circuit protects such a target.

**Router mode changes B's state on purpose**: circuits, RouteWise learning,
quota. That is why B must be a model only administrators may use, and not
one reserved for an application: an application's requests are not held to a
reserved model's role (`serving.model_access`), so such a model serves users.

At save time a running test is refused (`422`) when the target cannot take
copies: a missing or ambiguous route, a route or provider an administrator
disabled (`FixedRouter.route_admin_exclusion`), a composite (hedged) route, a
router target users may use, and, unless the test sets
`allow_shared_capacity`, a target that serves users or shares a provider key
or a self-hosted engine (host and port) with a route that does. A model serves
users unless only administrators may use it and no application reserves it.
An open circuit (`EndpointHealthRegistry.circuit_state`) and a missing price
are warnings, since the first is one process's transient state and a
self-hosted engine legitimately costs nothing.

At copy time the same checks decide each copy, declined as
`target_unavailable` when they fail, because routes change after a save, and
because a restored test is not checked against routes when it is restored. Both
use `serving/mirroring/targets.py`, against a route inventory: the save reads
it fresh, and each process re-reads it every 10 seconds while a test runs,
judging each test version against it once. An inventory older than 60 seconds
is not trusted, and nothing is sampled until the next read. Each copy also
needs every capability the request uses: tools, structured output, modalities
and the context window (`capability`). A target behind a Nimbus admission
process takes its admission terms from the target model's
`NimbusRouter.surface_plan`.

## 4. Fork point and what is never copied

The fork is in `execute_chat` (`serving/servers/routers/completions.py`), after
`router_params` is final and before the streaming branch. That one place covers
`/v1/chat/completions`, `/v1/completions`, `/completion` and `/v1/responses`,
after authentication, model access, auto mode, pricing and pin checks, and
after the admission-buffering decision.

`watches(model)` costs a dictionary lookup, and only when a running test copies
the model is a `ForkRequest` built for `maybe_fork`. It never copies synthetic
probes, pinned requests (`X-Route-Pin`), `/internal/` paths (the playground),
requests without a log store, batch items unless the test's `source` allows
them, or structured-output conform retries (they re-enter only `_send`). The
first running test, in `test_id` order, whose sampling and filters take the
request copies it; no other test does. A request no test takes leaves no row,
and neither does one taken while the process has no fresh inventory or holds
4,096 open samples (counted as `no_inventory` and `registry_full`). The
primary's `api_logs` metadata gets `traffic_mirror: {test_id,
mirror_request_id}`, or `{test_id, declined}` with the decline reason.

## 5. Sampling

A request is sampled when a keyed BLAKE2b of (salt, unit key), read as a
64-bit fraction, is below the rate. Lowering the rate keeps a subset of the
samples, and tests sharing a salt sample the same requests. The `conversation`
unit is (affinity key, session id), falling back to the caller, so whole
conversations reach the target and its prefix cache behaves as in production.

## 6. Isolation

The copy runs as a task of the runner's own (`serving/mirroring/runner.py`),
created in a context seeded for it alone, outside the request's cancel scopes:
neither a client disconnect nor the gateway timeout ends it, only the test's
own `timeout_s`. The runner holds its copies rather than
`detached_tasks.track`, so a release waits for them through a blocker of their
own (`traffic_mirror_unwritten`) instead of `background_writes`, and the
runner cancels them at a drain or shutdown.

It carries a seeded context (`serving/mirroring/context.py`): request id `mir_`
and 24 hex digits; the caller's role (default `free`, since a missing role
reads as unrestricted and could spend reserved keys); the affinity key and
session id in the test's namespace, `mirror:<test>:<digest>`;
`user_id="traffic_mirror:<test>"`, so circuit alerts name the test; the
primary's pricing time and snapshot; the lowest `UPSTREAM_PRIORITY` unless the
test says `faithful`; and `UPSTREAM_NO_WAIT`, so it takes an outbound slot or
engine hold only if one is free at once and otherwise ends as `no_capacity`.
That is not a queue deadline, which a Fixed router replaces with its own around
each attempt; nothing replaces this one. In router mode a Fixed router sets the upstream priority itself
(`_dispatch_priority`), replacing the seeded one, and RouteWise sets none; a
row's `metadata.upstream_priority` is what the copy asked for.

It never carries a spend reservation, a project id, an engine hold, or the
dispatch watch and record keys. It never bills, touches quota or the spend
ledger, never writes an `api_logs` row and never writes into the primary's
context. Its would-be cost is `calculate_cost` at the target's price, in the
accounting policy's currency (`observe.would_be_cost`). It uses the primary's
effective stream mode, reads and discards every chunk with a stream observer of
its own (`serving/mirroring/observe.py`; the request path's stream helpers are
not shared), calls `close_body`, and is never retried.

**Drop, never queue**, when the global, per-test or per-target in-flight cap is
full; when the target is backing off (a timeout, a failed or broken
connection, an error in the stream, a 429 or 5xx, or no capacity: 30 seconds,
doubling to 15 minutes; another 4xx, a request the gateway would not send
(`not_sent`) and a failure of the gateway's own leave it, a success ends it);
or when the daily budget or request cap is reached. The daily caps count the
table's totals, read every 60 seconds and at the first 10-second tick after a
test starts running, plus this process's copies that read did not hold: a copy
counts from its start until a read that began after its row was written, and
one whose row is never written counts all day. A stopped test keeps its last
read (`caps.DailyUsage`). **Stop**: a watch loop checks the copies every second and cancels
those whose test stopped, expired or was deleted, and every copy when mirroring
is switched off or the tests have not reloaded for 60 seconds. A draining
process forks nothing and cancels the copies still running 5 seconds into the
drain; at shutdown they get 2 seconds, and the writer 5 more to store what is
queued. A router-mode copy that was cancelled, or that its timeout cut short,
sends its router no observation, as a cancelled user request sends none.

### What a failed or slow target does to users

| The target | Effect on users |
|---|---|
| Errors, refuses connections, or is down | None. Errors become a row. Route mode records no health, so users' routes keep their circuits and weights. No `api_logs` row, so dashboards and the failed-request alerter do not see it. Backoff means a dead target is barely contacted |
| Is slow or hangs | None on the request: a copy holds neither the user's concurrency slot nor their connection. It holds one upstream connection, out of a shared pool of 256–4096, until its timeout. The in-flight caps drop new samples instead of queueing them, so load never grows with the slowness, and the drops are recorded |
| Is misconfigured, removed or disabled mid-test | None: copies are declined (`target_unavailable`, `capability`), and an unreadable test never runs |
| Belongs to a process that drains or shuts down | None: copies are cancelled 5 seconds into the drain |
| Has its results read by an administrator | Bounded: own table, indexes, a 15-second statement timeout, a 20-second cache, one summary at a time; the results writer holds at most one database connection and drops mirror rows, never `api_logs` rows, when the database is slow |

The only way a copy can reach users is shared capacity, which a test must ask
for (`allow_shared_capacity`, which counts as widening and caps the test at 2
copies in flight per process). On a shared provider key a copy holds one of the
key's outbound slots for its whole generation and never queues for one; a 429
it receives lowers the key's shared limit or can mute the key, and backs the
target off. On a shared GPU engine a copy adds load, bounded by the cap, the
lowest priority where the engine schedules by priority, and Nimbus terms.

## 7. Recording

One row per sampled, eligible request in `traffic_mirror_results`, never in
`api_logs` (about 26 modules read that table). Declined samples get a row with
a `decline_reason`.

- **Primary arm**: an observer on `CompletionsLogger.schedule_log`, which every
  primary finalize path passes through except two, which report explicitly
  (`note_primary_unlogged`): the non-streaming 503 branch, and a batch attempt
  cancelled, which its batch worker settles without a row (504 at the item's
  deadline, read through `ExecutionContext.timeout_probe`, otherwise 499). The observer runs
  before the row is queued and can never stop it being written. A user's arm
  counts latency from the start of their request, as `api_logs` does; the
  copy's from its send, with the time from fork to send kept as
  `mirror_started_after_ms`.
- **Pairing**: a registry of at most 4,096 open samples, keyed by the user's
  request id, since one test at most samples a request. The copy's arm is
  written as soon as the copy ends, and the user's completes the row. A sample
  waits for the user's arm as long as their request may run
  (`REQUEST_TIMEOUT_SECONDS` plus `STREAM_REQUEST_TIMEOUT_SECONDS`, at least the
  hour a batch attempt has, six hours with no stream cap) plus a minute, and is
  then written as it stands; at shutdown every open sample is. The store merges
  arms with `COALESCE` upserts, so their order does not matter.
- **Writer**: a queue of its own of 2,048 rows that drops the oldest when full,
  never competing with the `api_logs` queue, writing one row at a time under
  the erasure-fence protocol. Every write of a sample
  carries its account (`user_id`, `credential_owner_id`), the later arm's too:
  a write naming no account skips the fence, so once a hard delete purged the
  row, it would insert a new one that no longer names the account.
- **Text**: only with `store_text` and `DB_STORE_FULL_CONTENT`, bounded like
  `api_logs`; otherwise a length and a keyed hash, which still gives an
  identical-answer rate.
- **Deletion**: an account hard delete purges its rows in the tombstone
  transaction; an hourly job applies the retention and removes rows of deleted
  tests after a one-hour grace. Until the retention setting has loaded, the job
  deletes nothing by age: the default could delete what a longer stored
  retention keeps.

Reads are bounded below by the test's creation time (`results_since`, which
ignores one after now), so a test recreated under an old id never shows the
old results. For that to hold for copies still in flight when a test is
deleted and created again, the writer stamps a row's `created_at` with the
fork time, not the write time.

## 8. Control

A save applies in the writing process at once and in every process within
about 10 seconds; a stale `version` answers `409`. Two writes in one process
can finish in another order than they committed, so the resolver never
replaces a newer version of a test with an older one, and drops a save that
began before a delete of the test. The settings `PATCH` writes each value only
over the one it read, so a lowering judged against a value someone has since
replaced is never written (`409`). A save that widens what is
copied asks the signed-in administrator to confirm (`widens()`): starting,
another target or source, other sampling, a higher rate or cap, looser
filters, a later expiry, `faithful` priority, text, shared capacity, and
turning the kill switch on or raising a global limit. Stop, delete, narrow and
switch off never ask, so `ADMIN_TOKEN` automation can always stop mirroring
and never start it. Audit actions are `routing.traffic_mirrors.*`; widening is
a dangerous administrator action. Backup restore validates each row as the
gateway reads it, refuses a test that would run for longer than a save allows,
and treats the rows and settings as security-relevant.

Save warnings: `new_upstream`, `staging_target` (staging keeps what it
receives under its own account, beyond production's account erasure),
`text_not_stored`, `circuit_open` and `unpriced_target`.

The research-consent filter reads `research_consent_at`, which the auth
context of an API key and of a console session carries. A request made on
another account's behalf and an inference grant carry none, so they never count
as consented. A request counts as consented only if consent came at or before
it.

## 9. Delivery

1. **Storage and control plane** (implemented): migration
   `0036_traffic_mirrors`, `TrafficMirrorStore`, hard-delete purge, the config
   module and resolver, the three runtime settings,
   `FixedRouter.route_admin_exclusion`, `EndpointHealthRegistry.circuit_state`,
   the Admin endpoints, backup and audit wiring, and the refresh and retention
   jobs. Nothing forks.
2. **Data plane** (implemented): a package `serving/mirroring/` (sampler,
   filters, caps and backoff, targets, context seed, stream observation, pair
   registry, writer, runner), which now also holds the target checks the Admin
   endpoints use; the fork and tag in `execute_chat` and the notes for a 503
   and a cancelled batch attempt; a log observer on `CompletionsLogger`; start
   once routing is complete and stop right after the batch scheduler, before
   pricing sync stops; `set_draining` from the release handoff, with a
   `traffic_mirror_unwritten` blocker; `research_consent_at` in the auth
   context. The kill switch is read from the gateway's `RuntimeSettings`, which
   the runner holds, because the Responses API has none in its options. The
   runner's tests are in `tests/unit/serving/mirroring/`; the request path's,
   including a target that hangs and one that fails at once, are in
   `tests/unit/serving/servers/routers/test_completions_mirror_fork.py`: the
   user gets the primary's answer while the copy still runs, one `api_logs` row
   per request, no health recorded for the target, backoff after a failure and
   declines while it lasts.
3. **Console** (implemented): Admin → Routing → Mirrors, with the kill switch
   and limits, the tests table, the test editor (weight-0 and staging routes
   offered, disabled ones and those serving users flagged, the confirmation
   flow of the provider routes tab, drafts kept on `409` with the stored test
   one click away), the summary over five windows and the samples with their
   outcome filter and text. English only, like the rest of Admin. An expiry
   left as loaded is saved as stored, since the field shows minutes only. The
   charts fill in the quiet buckets the summary leaves out, and split each
   bucket's samples by what became of the copy, with the user's failures as a
   line: the bucket counts overlap, so they cannot be stacked as they come.
4. **`/v1/messages`**: fork in `execute_messages` after the small-reasoning
   reroute and before the primary's Nimbus planning and in-place body changes;
   never on the cloud second pass; an Anthropic event accumulator; router mode
   deferred.

Each stage verifies against a local deployment
(`make demo DISTRIBUTION=example`): a second fake provider on a weight-0 route
with a non-zero price, a test at rate 1.0, and checks that the client always
gets the primary's text, `api_logs` has one tagged row per request, results
pair up, spend moves by the primary's cost only, the weight-0 route's health is
unchanged, a stop takes effect within about 10 seconds, a client disconnect
still finishes the copy, and a killed or hanging target leaves the client's
responses and timing as with mirroring off.

## 10. Known limits

- Caps are per process: N processes allow N times the in-flight cap, and the
  daily budget lags by up to 60 seconds.
- With shared capacity, a copy still moves the shared key's AIMD limit and
  mutes, or adds engine load; the `lowest` priority makes the copy's time to
  first token look worse there, so the priority used is recorded.
- Router mode changes B's circuits, learning and quota by design.
- A staging gateway keeps copied prompts under its own account.
- Responses API requests are copied as their translated chat body;
  `/v1/messages` waits for stage 4.
- In router mode the target's router may set the upstream priority itself, so
  the copy's may differ from what the test asked for (section 6).
- With the stream cap removed, a sample waits six hours for its user's arm; a
  longer request's arm is lost, and its row keeps the copy's arm alone.
