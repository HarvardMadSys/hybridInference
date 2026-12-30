# Running Batch Inference

Batch inference lets users submit many requests and collect the results later. This page is the operator's side; [Batch Inference](../user/batches.md) covers the user's.

## Settings

These settings, and the [limits](../user/batches.md#limits) on the user page, are under **Settings → Batches** in the admin console. None needs a restart.

| Setting | Default | Meaning |
|---|---|---|
| `BATCH_ENABLED` | on | Serve batch inference. Off, every batch, file and webhook route returns `404`, the console hides Batches and no queued request starts; stored batches and admin controls remain |
| `BATCH_MIN_ROLE` | `internal` | Lowest role (`free`, `pro`, `internal`, `admin`) that may create batches, upload files and set a batch webhook. Queued requests of lower-role owners wait |
| `BATCH_MODEL_CONCURRENCY` | 64 | Deployment-wide batch requests at once per model without its own cap. `0` pauses those models |
| `BATCH_YIELD_TO_INTERACTIVE` | on | Interactive requests in flight on a model take slots from its batch cap. Off, the next two settings have no effect |
| `BATCH_SHARED_INTERACTIVE_LOAD` | on | Count every process's interactive requests, not only the worker's own. While the shared counts can't be read, no batch request starts |
| `BATCH_INTERACTIVE_RESERVE` | 0 | Slots of every model's batch cap kept free for interactive requests |
| `BATCH_ROLE_CONCURRENCY_FREE` / `_PRO` / `_INTERNAL` / `_ADMIN` | 8 / 16 / 64 / 64 | Batch requests one user of that role may run at once, counted per gateway process. Interactive limits (`user_concurrency_<role>`, per-user overrides) don't apply to batches; `0` removes the cap |
| `BATCH_QUEUED_ALERT_HOURS` | 6 | Hours a model may wait for capacity before the "Batch model waiting for capacity" alert; it resolves when the model next serves a batch request. `0` never alerts |
| `BATCH_ANTHROPIC_VERSIONS` | `2023-06-01,2026-10-21` | `anthropic-version` values a new Messages batch may use; stored batches keep theirs |
| `BATCH_WEBHOOK_ALLOW_PRIVATE_TARGETS` | off | Let webhooks reach private, loopback and link-local addresses (never cloud metadata). For isolated test deployments only |

**Batch Concurrency** on the same tab sets a per-model cap (empty uses `BATCH_MODEL_CONCURRENCY`, `0` pauses the model) and shows running and queued batch requests. The cap counts all processes together and reaches them within about ten seconds. The API is `GET /admin/batch/models` and `PATCH /admin/batch/models/{model_id}` with `{"max_concurrency": <n or null>}`.

Every gateway process runs a worker. A crashed process's requests are taken over when their lease expires, a few minutes later.

Batches live in the operational database: `batch_jobs`, `batch_items`, `batch_attempts` (one row per attempt, with its charge), `batch_idempotency`, `batch_files`, `batch_file_chunks`, `batch_webhooks`, `batch_webhook_events`, `batch_model_limits`, `batch_user_state`, `batch_interactive_load` and `batch_read_leases`. Each request a batch runs is an `api_logs` row with `batch_job_id`. That row stores the answer without its per-token logprobs, which the batch's results keep in full. In the row, each choice's `logprobs` reads `{"omitted": "logprobs", "tokens": n}`, where `n` is the number of tokens they covered. Permanently deleting a user deletes their batches, files, idempotency records and webhook.

## Watching batch work

The admin console's **Batches** tab has four pages: **Batches**, **Models**, **Lab machines** and **Request log**. Above them, a banner shows faults that affect the whole deployment, each with what to do: batch processing is off, the batch worker isn't running, the worker can't read interactive load from the database, or a gateway process stopped while its requests ran. Those requests restart by themselves once their lease expires, but the cost of any already sent is unknown. A gray note marks a release handoff. Another, shown when several gateway processes run batch work, says that the GPU waits, error pauses and owners held at their limit or budget on the pages are those of the process that answered, since each worker keeps its own. The banner, **Batches** and **Models** share one read of `GET /admin/batch/health`, repeated every 15 seconds while the page is visible and the previous read has answered. When a read fails, the banner says so and the pages keep showing the last one.

### Batches

**Batches** lists every user's open batches at once, running first, then waiting, then paused, under a count such as "12 open batches: 5 running, 6 waiting, 1 paused", and reads them again every 15 seconds, waiting for a slow read to finish rather than starting another. Past 500 open batches it shows the newest 500 and says so. Finished batches follow, newest first, and can be narrowed to **Completed**, **With failures** or **Cancelled**. When an open batch finishes, the finished list is read again. Once **Show more** has added pages to it, a line counts the batches finished since instead, and **Show them** reads the list again from the top.

Each open batch's state says whether its requests really run, and if not, why:

| State | Meaning |
|---|---|
| **Running** | Some of its requests run now. The line below says how many run and how many wait |
| A state of its model that blocks it: **Stopped**, **Waiting for lab machines**, **Paused after errors** or **Waiting for a GPU** | None of its requests can start until its model can run. The line names the model and says why, as on [Models](#models). For a batch with several models, only the models it still has requests waiting on count, and the line says how many others are blocked. For **Waiting for a GPU**, the line says where the model's GPU job stands when an on-demand GPU host is configured. The page reads the host's jobs only while a model of the open batches waits for a GPU, at most once a minute. For **Paused after errors**, **See the errors** lists the model's failed attempts from every batch in **Request log**, because the errors in a row that pause a model may come from any of its batches |
| **Retrying** | Every waiting request waits out a delay before its next try, after an error or a short wait for its owner's limit |
| **Waiting for its owner's limit** | The worker holds its owner: as many of their requests run in this gateway process as their plan's quota (`BATCH_ROLE_CONCURRENCY_<ROLE>`) or their project's concurrency cap allows, or their project had no slot free at their last try, since all the project's requests share its slots, interactive ones and other members' included. The line gives the worker's numbers (`this_worker.owner_holds` in the health read). It starts as those end |
| **Waiting for its owner's budget** | What its owner's running requests may still cost fills their quota or budget, so the worker holds their other requests until those end |
| **Waiting for a free slot** | Every batch slot of its model is taken, by other batches or by interactive traffic, which batch work yields to |
| **Waiting to start** | Its model has a free batch slot and the worker doesn't hold its owner, so its requests start at the next claim |
| **Paused** | It waits for its owner: a quota or budget is spent, or the owner's plan or organization no longer allows batches. The line gives the reason and when it is checked again |
| **Restarting** | A gateway process stopped while its requests ran. They restart once their lease expires |
| **Checking its file** | Its input file is being validated, and no request has started |
| **Finishing**, **Writing results** | Every request has ended, and its results are being written |
| **Cancelling** | It was cancelled. Its running requests finish, as the line counts, and the others never start |

**Progress** shows a bar of the batch's requests by outcome, with how many are done and how many failed. While requests run, it adds a rough estimate of the time left at the pace so far, with the exact estimate on hover, or warns in amber that the batch won't finish before its window closes.

**Usage by owner**, below the lists, gives for each owner their batches, with the open ones counted, their requests, with how many failed or expired, their known cost and when they last created a batch (`GET /admin/batch/summary`). Known cost excludes, and counts, attempts with unknown cost. Selecting an owner there or in a batch's row lists only their batches, and the **Owner** chip above both lists clears the choice. Administrators can cancel any batch.

**Details** under a batch gives its endpoint, its input, when its window closes or when it ended, its tokens and any failure reason, then a link to its attempts in **Request log** and two views:

- **Requests** (`GET /admin/batch/jobs/{batch_id}/items`, optionally with `status`) lists requests without content: attempts, last error, where each stands (its next try and why it waits, running, or ended), tokens and cost, with counts by status and error code and the attempts sent upstream by outcome. It needs no stored prompts and isn't audited. Start here when a batch looks stuck. The view is read when it opens and on **Reload**, not on a timer, since its counts read every request and attempt of the batch. **As of** says how old the read is.
- **Show prompts and answers** (`GET /admin/batch/jobs/{batch_id}/requests`) shows stored requests and answers, only where the request log keeps prompts (`db_store_full_content`); elsewhere it returns `403`. Each page is audited as `batch.requests.read` against the owner, and isn't returned if the audit fails. Pages hold up to `limit` items (1–100, default 25) and about 8 MiB; when `has_more` is `true`, pass `last_id` as `after`.

The lists come from `GET /admin/batch/jobs`, which takes `category` (`processing`, `completed`, `issues` or `cancelled`, or `finished` for every batch outside `processing`) and a `limit` of up to 500. Each open batch carries `activity`, the counts of its open requests: `running` (under a live lease), `stalled` (left running with an expired lease, not counted in `running`), `queued` (waiting, deferred ones included) and `deferred` (the part of `queued` waiting out a delay), with `next_attempt_at`, the earliest next try in epoch seconds, and `models`, the `queued` and `deferred` counts of each model it has open requests of. A finished batch has `activity: null`. `/dashboard/admin/batches?batch=<id>` opens a batch's details.

### Models

**Models** lists each model with batch requests running or waiting: its state, its batch slots in use ("8 of 64 slots", the limit underlined when the model has a limit of its own) and its waiting requests, with the age of the oldest. A model whose requests have failed in a row, but not yet often enough to pause it, says how close it is, as in "2 errors in a row; pauses at 5". The state is the first of these that applies:

| State | Meaning |
|---|---|
| **Stopped** | Its batch limit is `0`, or `BATCH_INTERACTIVE_RESERVE` is at least its batch limit while `BATCH_YIELD_TO_INTERACTIVE` is on, so no batch slot is ever free. Raise the limit under **Settings → Batch concurrency**, or lower the reserve |
| **Waiting for lab machines** | Its only batch routes are lab routes whose machines are switched off for batch work (`lab_paused` in the health read). See [Lab machines](#lab-machines) |
| **Paused after errors** | Five requests in a row failed with a retryable error, so the worker starts none for three minutes. **See the errors** opens **Request log** on the model's failed attempts. If the model had been waiting for a GPU, the line says for how long |
| **Waiting for a GPU** | Its upstream answered `503` `model_queued`: an on-demand GPU host hasn't started the model's job, or a lab machine's batch engine isn't running. Requests wait without failing or being charged. The worker starts none for the upstream's `Retry-After` (two minutes without one), at most 15 minutes, then sends one at a time until one succeeds (`this_worker.probing` in the health read). The line says where the model's GPU job stands, how long the model has waited and when it is checked again. A model whose batch work can run on a lab machine (`lab_routes` in the health read) may also wait for that machine's batch engine, so its line says so and links to [Lab machines](#lab-machines). A lab route counts here only if the fixed router serves the model and the route's batch choice allows it, whether or not its machine is switched on. Once that hold is over, more than one running request means the model serves, and it shows **Running** |
| **Running** | Requests run. The **Running** column says how many of its slots are in use |
| **Waiting for a free slot** | None of its requests runs, because interactive traffic takes every batch slot: the interactive requests in flight and the slots `BATCH_INTERACTIVE_RESERVE` keeps free for them. The line gives the numbers |
| **Retrying after errors**, **Waiting to try again** | Its waiting requests wait out a delay before their next try, after an error or a short wait for an owner's limit. The first label appears when some have failed an attempt |
| **Paused for its owners** | Its only waiting requests are in batches paused for their owners: a spent quota or budget, their plan or a suspended organization. When every paused batch has the same reason, the line names it |
| **Starting** | Requests start at the next claim, except those of owners the worker holds at their plan's or project's limit, or their budget |
| **Restarting** | A gateway process stopped while its requests ran. They restart once their lease expires |
| **Not runnable** | Its requests are in batches being prepared, cancelled or past their window |

When `MODEL_QUEUE_STATUS_URL` points at an on-demand GPU host, as [Showing the queue in the admin console](add-local-model.md#showing-the-queue-in-the-admin-console) describes, **Models** also lists the host's GPU jobs, read again every minute, and **Waiting for a GPU** says where the model's job stands. A line at the bottom says whether the batch worker runs, and lists the workers when more than one is seen.

### Request log

**Request log** lists every attempt the batch worker sent upstream, newest first, with its batch, model and route, status, latency, tokens and cost. An attempt shows once it ends, so requests still waiting or running aren't listed. Selecting a row's batch lists only that batch's attempts, and an expanded row links back to the batch on **Batches**. The outcome filter can list only **Errors**, or only **Waiting for a GPU**, the tries that found no GPU serving the model yet because an on-demand GPU job hadn't started or a lab machine's batch engine wasn't running. Those ran nothing, cost nothing and spent no attempt. The page's address can set these filters: `?batch=<id>` lists one batch, `?model=<id>` the model with exactly that id, and `?outcome=errors` or `?outcome=model_queued` one outcome, which is how the **See the errors** links open it. A model typed into the filter matches every model id that contains the text. **Recent Requests** leaves batch attempts out. The request-log endpoints take `source=batch` or `source=interactive`, and `batch_id`. `/admin/recent-requests` and the export also take `model_exact=true`, which matches `model_id` exactly instead of as a substring. Rows logged while a model was queued for capacity (`error` starting `UpstreamModelQueued:`) count in no request total.

## Other users' batches

Through `/v1`, an administrator's key can read, cancel and delete any user's batch, but not retry it. Each such action on another user's batch or file is audited against that user first:

| Action | Audit entries |
|---|---|
| Reading, cancelling or deleting the batch | `batch.jobs.read`, `batch.jobs.cancel`, `batch.jobs.delete` |
| Reading its results | `batch.results.read` for each page of results that returns any, `batch.results.download` for `output.jsonl` |
| Reading, downloading or deleting a file | `batch.files.read`, `batch.files.download`, `batch.files.delete` |

If the audit row can't be written, nothing is returned or changed. Cancel and delete rows record the batch's status at the time, and one refused after its row was written (`409` while a request runs, `404` when the batch or file just went) adds a second row with `success` false.

Another user's input file contains their prompts, so it downloads only where the request log keeps prompts (`db_store_full_content`), else `403`. Results and output files always download.

## Which routes batch work may use

By default batch work runs only on servers the gateway runs itself, never spending a cloud provider's quota or money. A route is local when its `deployment_type` is `self_hosted`; if the catalog omits it, boot assumes `self_hosted` only for `localhost`, `127.0.0.1`, `0.0.0.0` or `host.docker.internal`. Two cases to check:

- A self-hosted engine on a LAN or cluster address counts as cloud unless its route says `deployment_type: self_hosted`.
- A proxy on the gateway host that forwards to a cloud API counts as local unless its route says `deployment_type: provider_api`, or batch work is forbidden on it.

`PATCH /admin/routing/provider-route-batch/{model_id}/{route_id}` with `{"batch_allowed": true}`, `false` or `null` (follow locality) overrides this per route. Choices are stored in `provider_route_batch_policies`; `GET /admin/routing/provider-routes` reports `batch_allowed`, `batch_allowed_default` and `batch_allowed_choice`.

Batch requests stay on batch-allowed routes through selection, retries, fallback, offload and hedging, and don't touch the owner's routing affinity. So:

- Items wait while a batch-allowed route is disabled, has an open circuit or has weight 0.
- Embedding backends follow their locality, with no per-route choice.
- A batch for a model with no batch-allowed route is refused (`batch_route_unavailable`, `400`), and queued items fail the same way. After an upgrade this can hit cloud-only models: allow one route if their queued batches should finish. The exception is a model whose only batch routes are switched-off lab routes (below).
- A text-completions batch needs a batch-allowed route of its model with `kind` `vllm` or `sglang` and no `admission` (a Nimbus admission process admits chat streams only): without one it's refused, and its queued items fail, the same way.
- A `model_type: completion` model takes text-completions batches only. A chat completions, Messages or Responses batch that names it is refused when it's created.

## Lab machines

A lab machine is a GPU host lent to batch work, whose owners take its GPUs back whenever they need them. Its routes serve batch work only. A catalog route becomes a lab route when its `route_metadata` names the machine:

```json
{"kind": "sglang", "base_url": "${LAB_A_URL}", "weight": 1.0,
 "api_key": "${LOCAL_API_KEY}", "route_metadata": {"lab_machine": "lab-a"}}
```

Machine ids are 1 to 32 lowercase letters, digits and dashes, starting with a letter or digit. The catalog check refuses other values, `lab_machine` on an embedding model, and `lab_machine` outside `route_metadata` (where it would be ignored and the route would serve interactive traffic). Only catalog routes can be lab routes, and retargeting keeps `lab_machine`.

Each lab route needs an endpoint id unique within its model, or a switched-off lab route would still get batch work; registration refuses such a catalog. Ids come from host and port, and different addresses can collide: `sglang` routes at `192.0.2.7` and `192.0.2.9` both get `m:192-api`, and `localhost:19301` and `host.docker.internal:19301` both get `m:local-19301`. Use another host name or port.

A lab route never serves interactive requests: the fixed router gives it weight 0 except for batch items, and `/health/deep` lists it as excluded with reason `batch_only`. It doesn't count for the console's last-route guard, the media check or `/v1/models`, and a weight override through `/admin/routing/weights` must leave the model's interactive routes a total weight above 0. Under RouteWise, the hybrid composition or the nimbus router, a lab route serves nothing at all.

Two switches, both off by default, decide whether lab routes take batch work: one for all machines and one per machine. With both on, the route's per-route batch choice applies (allowed when none is stored), regardless of locality. The switches live in the `site_settings` row `batch_lab_machines`, reread every ten seconds; a missing or unreadable row, an invalid entry, or a machine the row lacks counts as off. Set them under **Batches → Lab machines**:

| Endpoint | Does |
|---|---|
| `GET /admin/batch/lab-machines` | Lists every machine that a route uses or the switches contain, with its switch, label, lab routes, the queued and running batch requests of their models, and the live status its proxy reports at `status_url` |
| `PATCH /admin/batch/lab-machines` | Sets the switch for every machine, `{"enabled": true}` or `false` |
| `PUT /admin/batch/lab-machines/{machine_id}` | Configures one machine, `{"enabled": true, "label": "...", "status_url": "http://.../admin/status"}` |
| `DELETE /admin/batch/lab-machines/{machine_id}` | Removes a machine's entry, which switches it off |

The page has the switch for all machines at the top. While that switch is off, each machine's own switch is marked as overridden. Each machine's headline says what it does now: running batch requests, starting its engine, having given its GPUs back, idle, or running nothing while requests wait, with a link to **Models**, which says why. Other headlines say that the machine is off, isn't configured, has no route that takes batch work, has no readable status, or has a proxy that refuses batch engines. A line under the headline counts the batch requests waiting for the models the machine serves, as in "4,603 batch requests wait for qwen4-35b-a3b (on all its routes)". Since the count covers every route of those models, the same number shows on each machine that serves one. Where the headline already explains the wait, as **Off** does, the count stands beside it instead. Below come the machine's engines, what holds each GPU, and its routes with whether each may take batch work. **Forget settings** removes the machine's entry, and the machine stays listed, as not configured, while a route names it.

Writes are audited and reach other processes within ten seconds. Restoring a configuration that changes `batch_lab_machines` requires the administrator's password.

When a write switches a machine, the gateway posts `{"enabled": ...}` to `/admin/preemptible` at the origin of its `status_url`, signed with `LOCAL_API_KEY`, so the proxy starts or stops its batch engines; `proxy_sync` reports each answer. An unreachable proxy doesn't undo the switch: routing has already stopped, and the proxy's idle timeout frees the GPUs.

Any administrator credential can set a `status_url` without confirmation, so the gateway sends `LOCAL_API_KEY` there only if the origin matches the scheme, host and port of one of the machine's lab routes in the catalog, or of one that sends `LOCAL_API_KEY` itself. A lab route that **Routing** retargets to another provider loses the proxy calls. Other `status_url` values aren't called, and `status_error` or `proxy_sync` says why. Calls follow no redirects and time out after ten seconds.

A model whose batch routes are all switched-off lab routes is paused, not unavailable: new batches are accepted and queued requests wait unclaimed. A request claimed just before the switch went off returns to the queue for five minutes with its attempt refunded, and the model isn't counted as failing. It's unavailable (`batch_route_unavailable`) only when no switch could give it a batch route.

The proxy reclaims a GPU by stopping its engine, answering that engine's requests, and new ones until it may restart, with `503`, error code `model_queued` and `Retry-After`. Batch work requeues those without spending an attempt. A dropped connection is an ordinary upstream failure and spends an attempt.

## Upgrading a deployment

From #1660 on, workers filter claims, expiry, finalizing, validation, sealing and cleanup by a batch's surface, target and schema version, so from any release with #1660 a rolling restart is safe. While both versions run:

- an old process refuses a Messages-target create with `400`; retry it, or wait until every process runs the new version;
- an old process never runs a text-completions batch, and refuses to create one with `400`; retry the create, or wait until every process runs the new version;
- an old process ignores an `anthropic-version` header or `anthropic_version` field on a non-Messages batch, which the new version refuses;
- an old process still serves `/v1/messages/batches`, where the new version returns `410`; the new version drains the batches created there.

A release with a batch worker but without #1660 runs every batch it finds, Messages batches included, as chat completions, undetectably. Upgrade from such a release, or one you can't identify, with every old process stopped:

1. On the old version, turn `BATCH_ENABLED` off (Settings tab, or `python -m serving.config.manage set BATCH_ENABLED false`). Within about ten seconds old workers stop claiming; running requests finish or are handed back.
2. Stop every old gateway process, replica and worker, and whatever would restart one (restart policies, autoscaling, health-check replacement, deploy jobs).
3. Confirm none is left, by your orchestrator's image, revision, release or deployment id. Neither database client addresses nor the health endpoint show the version.
4. Wait until no session of the gateway's database user is left (the query in step 5 of [Rolling back](#rolling-back)).
5. Start the new version. It keeps `BATCH_ENABLED` off.
6. Once only the new version runs, confirmed as in step 3, turn `BATCH_ENABLED` on.

Coming from a version without `BATCH_ROLE_CONCURRENCY_<ROLE>`:

- `BATCH_MODEL_CONCURRENCY` now defaults to 64, but a stored value still applies: a deployment that saved the old default of 4 keeps 4.
- `BATCH_USER_MAX_CONCURRENCY` is ignored; `BATCH_ROLE_CONCURRENCY_<ROLE>` replaces it.
- `user_concurrency_<role>` and per-user concurrency overrides no longer limit batch requests.

`BATCH_EXPANSION_ENABLED` controls nothing. A leftover value is hidden in Settings and warned about at startup, and kept for rollbacks to releases from #1660 up to, but not including, #1673. Once none will run, delete it (`DELETE /admin/config/BATCH_EXPANSION_ENABLED`, or `python -m serving.config.manage reset BATCH_EXPANSION_ENABLED`) and unset the variable.

## Rolling back

An older version can't run every batch this one stores, so drain those first and start the older version only once no process of this one is left. The drain query depends on the target:

- To #1660 or later: Messages batches created through `/v1/batches`. That version neither runs nor expires them, though it can cancel and delete them.

  ```sql
  SELECT id, phase, status FROM batch_jobs
  WHERE target = 'messages' AND api_surface <> 'anthropic' AND phase <> 'sealed';
  ```

- To a version from before text-completions batches: those batches. That version neither runs nor expires them, though it can cancel and delete them.

  ```sql
  SELECT id, phase, status FROM batch_jobs
  WHERE target = 'completions' AND phase <> 'sealed';
  ```

- To a version before #1660: every batch that isn't an inline chat batch, which it would run as chat completions.

  ```sql
  SELECT api_surface, target, phase, status, count(*)
  FROM batch_jobs
  WHERE (api_surface, target) <> ('openai_inline', 'chat') AND phase <> 'sealed'
  GROUP BY 1, 2, 3, 4;
  ```

While this version runs, an empty result isn't enough: a create admitted a moment earlier can still store a batch. Follow every step:

1. Set `BATCH_MIN_ROLE` to `admin` and create no batches yourself. Other users' queued requests stop too, so cancel their batches rather than wait, or skip this step to let them finish; step 6 still catches late creates.
2. Cancel or let finish every batch the drain query lists (the **Batches** tab can cancel anyone's) until it returns no rows; cancelled file batches take a moment to seal.
3. Turn `BATCH_ENABLED` off. New batch requests get `404`, but one already past its checks may still reach the database.
4. Stop every process of this version, every replica and worker, and keep them stopped (restart policies, autoscaling, health-check replacement, deploy jobs). Don't start the older version yet.
5. Confirm no session of the gateway's database user is left. Run this as another user, or in your own session, which it excludes; it must return no rows:

   ```sql
   SELECT pid, client_addr, state, xact_start
   FROM pg_stat_activity
   WHERE datname = current_database()
     AND usename = '<the gateway database user>'
     AND pid <> pg_backend_pid();
   ```

   A session can outlive its process while finishing a query or commit. Wait for it; if one stays and its host certainly runs no gateway, `pg_terminate_backend(pid)` ends it and rolls back its transaction.
6. Run the drain query again. Only if it returns no rows, start the older version. It keeps `BATCH_ENABLED` off; turn it on and restore `BATCH_MIN_ROLE` once only the older version runs.

Each create is one transaction and only gateway processes write batches, so once no gateway session is left, every create has settled. If step 6 returns rows, don't start the older version: start this one alone, turn `BATCH_ENABLED` on so it can run or seal those batches, cancel them or let them finish, and repeat steps 3 to 6.

After the rollback:

- A release from #1660 up to, but not including, #1673 reads `BATCH_EXPANSION_ENABLED` again (off by default) and refuses its newer batch kinds until it's on; accepted batches keep running.
- Releases from #1660 serve `/v1/messages/batches` again, showing only batches stored through it.
- No rows are rewritten. A version before #1660 lists and purges newer batch kinds as if they were inline chat batches, and leaves uploaded files and webhooks unread until the next upgrade.
