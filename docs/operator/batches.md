# Running Batch Inference

Batch inference lets your users submit many requests at once and collect the results later. [Batch Inference](../user/batches.md) covers their side: the API, the console page and the limits they see. This page covers yours: the settings that control batch work, how to watch it, which routes it may use, how to lend lab machines to it, and how to upgrade or roll back a deployment that runs it.

## Settings

These settings, and the limits listed under [Limits](../user/batches.md#limits) on the user page, are on the admin console's **Settings** tab, under **Batch**. None needs a restart: a change applies to the next request and to the worker's next round.

| Setting | Default | Meaning |
|---|---|---|
| `BATCH_ENABLED` | on | Serve batch inference. Off, every batch, file and webhook route answers `404`, the console hides the Batches entry and no queued request starts; stored batches are kept, and the console's capability check and the admin controls keep working |
| `BATCH_MIN_ROLE` | `internal` | Lowest role that may create batches, upload files and set up a batch webhook (`free`, `pro`, `internal`, `admin`). A queued request also waits while its owner's role is below it |
| `BATCH_MODEL_CONCURRENCY` | 64 | Batch requests a model without its own cap runs at once, across the deployment. `0` pauses batch work on those models |
| `BATCH_YIELD_TO_INTERACTIVE` | on | Interactive requests in flight on a model take slots from its batch cap. Off, batch work fills the cap whatever the interactive load, and the next two settings have no effect |
| `BATCH_SHARED_INTERACTIVE_LOAD` | on | Count every gateway process's interactive requests, not only the worker's own. While the shared counts cannot be read, no new batch request starts |
| `BATCH_INTERACTIVE_RESERVE` | 0 | Slots of every model's batch cap kept free for interactive requests, on top of those in flight |
| `BATCH_ROLE_CONCURRENCY_FREE` / `_PRO` / `_INTERNAL` / `_ADMIN` | 8 / 16 / 64 / 64 | Batch requests one user of that role may run at once, across models, counted in each gateway process. Separate from interactive limits (`user_concurrency_<role>` and per-user overrides don't apply to batches); `0` removes the cap |
| `BATCH_QUEUED_ALERT_HOURS` | 6 | Hours a model may wait for capacity before one alert, "Batch model waiting for capacity", says so; it resolves when the model next serves a batch request. `0` never alerts |
| `BATCH_ANTHROPIC_VERSIONS` | `2023-06-01,2026-10-21` | `anthropic-version` values a new Messages batch may name. Stored batches keep running under their own |
| `BATCH_WEBHOOK_ALLOW_PRIVATE_TARGETS` | off | Let webhooks reach private, loopback and link-local addresses (never cloud metadata). For isolated test deployments only |

To give one model its own cap, use **Batch Concurrency** on the same tab: leave it empty to take `BATCH_MODEL_CONCURRENCY`, or set `0` to pause that model's batch work. The section shows each model's running and queued batch requests, and a change reaches every process within about ten seconds. The cap counts every process's requests against one limit. Behind it are `GET /admin/batch/models` and `PATCH /admin/batch/models/{model_id}` with `{"max_concurrency": <n or null>}`.

Every gateway process runs a worker, and one batch's requests may run in several of them. A process that stops hands its unfinished requests back; a crashed one's are taken over when their lease runs out, a few minutes later.

Batches live in the operational database: `batch_jobs`, `batch_items`, `batch_attempts` (one row per attempt, with its charge), `batch_idempotency`, `batch_files`, `batch_file_chunks`, `batch_webhooks`, `batch_webhook_events`, `batch_model_limits`, `batch_user_state`, `batch_interactive_load` and `batch_read_leases`. Each request a batch runs is an `api_logs` row with `batch_job_id` set. Permanently deleting a user deletes their batches, files, idempotency records and webhook.

## Watching batch work

The admin console's **Batches** tab shows every user's batches.

At the top, **Batch processing now** (`GET /admin/batch/health`) shows what batch work is doing across every gateway process, refreshed every 15 seconds:

- for each model with open requests: those running against its cap, those whose lease ran out (their worker stopped without handing them back; the next claim takes them back), those ready and waiting only for capacity, those backing off before a retry, those in paused batches, and the interactive requests in flight that batch work yields to;
- each batch worker, with what it holds and when it was last seen;
- the paused batches, by reason;
- how the last hour's attempts of unfinished batches ended, by error code.

It warns when batch processing is off, when no worker runs, when a lease has run out, when a model's cap is `0`, and when the worker of the process that answered holds a model back after failures in a row or while its upstream queues requests for capacity.

Below it, the tab lists every user's batches with per-user totals (`GET /admin/batch/summary`), and an administrator can cancel any of them. Known cost leaves out attempts with unknown cost, and shows how many there are. Each batch's row offers two views:

- **Diagnose** lists the batch's requests without their content (`GET /admin/batch/jobs/{batch_id}/items`, optionally with `status`): each one's attempts, last error, next try or lease, tokens and cost. Above them is a count of the requests by status and error code, and of every attempt by outcome, retries of requests that succeeded in the end included. It needs no stored prompts and records no audit entry. Start here when a batch looks stuck.
- **Prompts** opens the batch's stored requests and answers (`GET /admin/batch/jobs/{batch_id}/requests`), only where the request log keeps prompts (`db_store_full_content`); elsewhere it answers `403`. Each page read is audited as `batch.requests.read` against the owner, and a page whose read can't be audited isn't returned. A page holds up to `limit` items (1–100, default 25) and also stops at about 8 MiB, so large requests and answers come a few to a page; when `has_more` is `true`, pass the page's `last_id` as `after`.

The tab's **Requests** page lists the attempts the worker ran. **Recent Requests** leaves batch requests out, so a large batch doesn't bury direct traffic; the request-log endpoints take `source=batch` or `source=interactive`, and `batch_id` for one batch. Rows logged while a model was queued for capacity (`error` starting `UpstreamModelQueued:`) are left out of every request count.

## Other users' batches

Through `/v1`, an administrator's key can read, cancel and delete any user's batch, though it can't retry one. Each time it reads, cancels or deletes another user's batch or file, the audit log records it against that user, before anything is returned or changed:

| Action | Audit entries |
|---|---|
| Reading, cancelling or deleting the batch | `batch.jobs.read`, `batch.jobs.cancel`, `batch.jobs.delete` |
| Reading its results | `batch.results.read` for each page of results that returns any, `batch.results.download` for `output.jsonl` |
| Reading, downloading or deleting a file | `batch.files.read`, `batch.files.download`, `batch.files.delete` |

- A read whose audit row can't be written isn't answered, and a cancel or delete isn't made.
- A batch's cancel and delete rows name the status it was in, so a cancel of a batch that had already finished shows as such.
- A cancel or delete refused after its row was written (`409` while a request is still running, `404` when the batch or file has just gone) adds a second row with `success` false.

Another user's uploaded input file holds their prompts, so its content downloads only where the request log keeps prompts (`db_store_full_content`) and answers `403` elsewhere, as **Prompts** on the admin console does. Their results and output files download either way.

## Which routes batch work may use

A batch is work nobody waits on, so by default it runs only on servers the gateway runs itself and never spends a cloud provider's quota or money. A route is local when its `deployment_type` is `self_hosted`. When `deployment_type` is omitted in the model catalog, boot infers `self_hosted` only when the route's host is `localhost`, `127.0.0.1`, `0.0.0.0` or `host.docker.internal`.

You can allow or forbid batch work on any route with `PATCH /admin/routing/provider-route-batch/{model_id}/{route_id}` and `{"batch_allowed": true}` or `false`, or `null` to follow locality again. The choice is kept in `provider_route_batch_policies` by canonical model id and route id; `GET /admin/routing/provider-routes` reports each route's `batch_allowed`, `batch_allowed_default` and `batch_allowed_choice`.

Batch requests stay on their model's batch-allowed routes through selection, retries, fallback, offload and hedging, and neither follow nor move the owner's routing affinity. Some consequences:

- A batch-allowed route that is disabled, has an open circuit or has weight 0 makes items wait.
- Embedding backends follow their locality, with no per-route choice.
- A batch for a model with no batch-allowed route is refused (`batch_route_unavailable`, `400`), and a queued item fails the same way when its turn comes. That can happen after an upgrade, for a model with only cloud routes: allow one of its routes if its queued batches should finish.

Two cases to check, because locality is guessed from the address:

- A self-hosted engine on a LAN or cluster address counts as cloud unless its route says `deployment_type: self_hosted`.
- A proxy on the gateway host that forwards to a cloud API counts as local unless its route says `deployment_type: provider_api`, or batch work is forbidden on it.

A model whose only batch routes are lab routes that are switched off is the one exception to the refusal above, as the next section explains.

## Lab machines

A lab machine is a GPU host whose owners lend it to batch work and take its GPUs back whenever they need them. Its routes serve batch work only. A catalog route becomes a lab route when its `route_metadata` names the machine:

```json
{"kind": "sglang", "base_url": "${LAB_A_URL}", "weight": 1.0,
 "api_key": "${LOCAL_API_KEY}", "route_metadata": {"lab_machine": "lab-a"}}
```

A machine id is 1 to 32 lowercase letters, digits and dashes, starting with a letter or digit. The catalog check refuses:

- any other value;
- `lab_machine` on an embedding model, whose routes serve `/v1/embeddings` without going through the router;
- `lab_machine` written on the model or the route instead of inside `route_metadata`, because registration ignores it there and the route would serve interactive traffic.

Routing still treats any value that isn't empty or false as a lab route, so a typo that gets past the check makes the route serve nothing rather than interactive traffic. Only catalog routes can be lab routes, because a route added under **Routing** can't carry `lab_machine`. A catalog route that an administrator retargets keeps its `lab_machine`.

A lab route needs an endpoint id that no other route of its model has. Batch work is narrowed to a model's batch-allowed routes by endpoint id, so a switched-off lab route that shared an id with an allowed route would still take batch work; registration refuses such a catalog. The id comes from the route's host and port, and two addresses can give the same one: `sglang` routes at `192.0.2.7` and `192.0.2.9` both get `m:192-api`, and `localhost:19301` and `host.docker.internal:19301` both get `m:local-19301`. Reach the lab route at another host name or port. The **Routing** tab already refuses a shared id for the routes it adds or retargets.

A lab route never serves an interactive request, whatever its weight and whatever its machine's state:

- The fixed router weighs it 0 for every dispatch except a batch item's, so interactive selection and fallback never reach it.
- `/health/deep` lists it among the route exclusions with the reason `batch_only`.
- The console's guard against disabling a model's last route doesn't count it.
- A weight override that `/admin/routing/weights` sets or clears on an interactive route must leave the model's interactive routes a total weight above 0, whatever weight its lab routes have.
- For an interactive chat request, the check that refuses media no route accepts ignores lab routes, and `/v1/models` describes a model by its first route that isn't a lab route.

Only models routed by the fixed strategy run batch work on lab routes. Under RouteWise, the hybrid composition or the nimbus router, a lab route serves nothing at all.

Two switches decide whether lab routes take batch work: one for every lab machine and one per machine. Both are off by default. A lab route is batch-allowed only while both are on, and then by its per-route batch choice, which allows it when none is stored; its locality isn't asked. The switches are kept in one `site_settings` row, `batch_lab_machines`, which the gateway rereads every ten seconds. A missing or unreadable row, an invalid entry and a machine that routes name but the row lacks all count as off.

The console sets them under **Batches → Lab machines**, through these endpoints:

| Endpoint | Does |
|---|---|
| `GET /admin/batch/lab-machines` | Lists every machine that a route names or the switches hold, with its switch, label, lab routes, the queued and running batch requests of their models, and the live status its proxy reports at `status_url` |
| `PATCH /admin/batch/lab-machines` | Sets the switch for every machine, `{"enabled": true}` or `false` |
| `PUT /admin/batch/lab-machines/{machine_id}` | Configures one machine, `{"enabled": true, "label": "...", "status_url": "http://.../admin/status"}` |
| `DELETE /admin/batch/lab-machines/{machine_id}` | Removes a machine's entry, which switches it off |

Each write is audited and takes effect at once in the process that served it, and in the others within ten seconds. A configuration restore that changes `batch_lab_machines` asks the administrator to confirm with the account's password, as it does for every setting that decides where the gateway sends requests or credentials.

When a write turns a machine's batch work on or off, the gateway posts `{"enabled": ...}` to `/admin/preemptible` at the origin of the machine's `status_url`, signed with `LOCAL_API_KEY`, so its proxy starts or stops its batch engines right away. The response's `proxy_sync` says how each proxy answered. A proxy that can't be reached doesn't undo the switch: routing has already stopped sending it batch work, and its idle timeout frees the GPUs later.

Both proxy calls carry `LOCAL_API_KEY`, so the gateway makes them only where it already sends that key: to the scheme, host and port that the catalog gives one of the machine's lab routes, or that one of its lab routes points at while it sends `LOCAL_API_KEY` itself. That matters because the two paths are guarded differently:

- Any administrator credential, the admin token included, can store a `status_url` without a confirmation.
- A change to the catalog needs one, and so does a **Routing** edit that sends a route's keys to a new address.
- A lab route that **Routing** retargets onto another provider keeps its machine but not the proxy calls: it sends that provider's keys, and the edit needs no confirmation where those keys already go, such as a custom provider's base URL.

A `status_url` elsewhere isn't called at all, and `status_error` or `proxy_sync` says why. The calls follow no redirect and time out after ten seconds, and a failure appears as `status_error` or in `proxy_sync` rather than as an error response.

A model whose batch routes are all lab routes that are switched off is paused, not unavailable. A new batch for it is accepted, and its queued requests wait without being claimed until a machine is switched on. A request claimed just before the switch went off goes back to the queue for five minutes, with its attempt given back, and the model is neither held nor counted as failing. A model is unavailable, with `batch_route_unavailable` as before, only when no switch could give it a batch route, for example when its lab routes' batch choice forbids them.

The lab machine's proxy takes a GPU back by stopping the engine on it. It answers the requests that engine was serving, and new ones until it may start the engine again, with `503` and the error code `model_queued` plus a `Retry-After`. Batch work already treats that as a wait, so the request goes back to the queue without spending an attempt. A connection the proxy drops without that answer is retried like any other upstream failure and spends an attempt. The gateway doesn't read a dropped connection as a preemption, because an engine that crashes on one bad request would then retry that request forever.

## Upgrading a deployment

A worker runs only the batch kinds it knows: claims, expiry, finalizing, validation, sealing and cleanup filter on a batch's surface, target and schema version in the database query. That filter exists from #1660 on, so you can upgrade with a rolling restart from any release that includes #1660. While both versions run:

- an old process refuses a Messages-target create with `400`; retry it, or wait until every process runs the new version;
- an old process ignores an `anthropic-version` header or `anthropic_version` field on a non-Messages batch, which the new version refuses;
- an old process still serves `/v1/messages/batches`, where the new version answers `410`; the new version drains the batches created there.

A release with a batch worker but without #1660 would run any batch it finds, Messages batches included, as chat completions, and nothing the new version does can stop or detect it. Upgrade from such a release, or from one you can't identify, with every old process stopped:

1. On the old version, turn `BATCH_ENABLED` off (Settings tab, or `python -m serving.config.manage set BATCH_ENABLED false`). Within about ten seconds every old worker stops claiming and logs that its batch worker is disabled; running requests finish or are handed back.
2. Stop every old gateway process, replica and worker, and turn off whatever would restart one (restart policies, autoscaling, health-check replacement, deploy jobs).
3. Confirm none is left using your orchestrator's identity of each process (image, revision, release or deployment id). Neither a database client address nor the health endpoint shows the version.
4. Wait until no session of the gateway's database user is left (the query in step 5 of [Rolling back](#rolling-back)).
5. Start the new version. It keeps `BATCH_ENABLED` off.
6. Once only the new version runs, confirmed as in step 3, turn `BATCH_ENABLED` on.

Coming from a version without `BATCH_ROLE_CONCURRENCY_<ROLE>`:

- `BATCH_MODEL_CONCURRENCY` now defaults to 64, but a stored value still applies: a deployment that saved the old default of 4 keeps 4.
- `BATCH_USER_MAX_CONCURRENCY` is gone and ignored; `BATCH_ROLE_CONCURRENCY_<ROLE>` is the per-user batch limit.
- `user_concurrency_<role>` and per-user concurrency overrides no longer limit batch requests.

`BATCH_EXPANSION_ENABLED` controls nothing. A leftover value is not shown on the Settings tab, cannot be set there and is warned about once at startup; the gateway keeps it so that a rollback to a release that still uses it (#1660 up to, but not including, #1673) reads it again. Once no such release will run, delete it (`DELETE /admin/config/BATCH_EXPANSION_ENABLED`, or `python -m serving.config.manage reset BATCH_EXPANSION_ENABLED`) and unset the variable.

## Rolling back

An older version can't run every batch this one stores. Before you start it, let this version drain those batches, and start the older one only once no process of this version is left. Which batches need draining, and the query that lists them (the drain query), depends on the version you go back to:

- To #1660 or later: Messages batches created through `/v1/batches`. That version neither runs nor expires them, though it can cancel and delete them.

  ```sql
  SELECT id, phase, status FROM batch_jobs
  WHERE target = 'messages' AND api_surface <> 'anthropic' AND phase <> 'sealed';
  ```

- To a version before #1660: every batch that is not an inline chat batch, which it would run as chat completions.

  ```sql
  SELECT api_surface, target, phase, status, count(*)
  FROM batch_jobs
  WHERE (api_surface, target) <> ('openai_inline', 'chat') AND phase <> 'sealed'
  GROUP BY 1, 2, 3, 4;
  ```

An empty result isn't enough while this version still runs, because a create admitted a moment earlier can still store a batch. Follow every step:

1. Set `BATCH_MIN_ROLE` to `admin` so no one else can create batches, and create none yourself. Other users' queued requests stop starting too, so cancel their batches rather than wait. To let them finish instead, skip this step; step 6 still catches a batch created meanwhile.
2. Cancel or let finish every batch the drain query lists (the admin **Batches** tab can cancel anyone's), and wait until it returns no rows; a cancelled file batch needs a moment to seal.
3. Turn `BATCH_ENABLED` off. New batch requests now get `404`, but one already past its checks may still be reaching the database.
4. Stop every process of this version, every replica and worker, and keep them stopped (restart policies, autoscaling, health-check replacement, deploy jobs) until the final check. Don't start the older version yet.
5. Confirm that no session of the gateway's database user is left, so every transaction has committed or rolled back. Run this as another user, or in your own session, which it leaves out; it must return no rows:

   ```sql
   SELECT pid, client_addr, state, xact_start
   FROM pg_stat_activity
   WHERE datname = current_database()
     AND usename = '<the gateway database user>'
     AND pid <> pg_backend_pid();
   ```

   A session can outlive its process while the server finishes a query or commit, or before it notices the connection is gone. Wait for it to end. If one stays and its host certainly runs no gateway, `pg_terminate_backend(pid)` ends it and rolls back its transaction.
6. Run the drain query again. Only if it returns no rows, start the older version. It keeps `BATCH_ENABLED` off; turn it on and restore `BATCH_MIN_ROLE` once only the older version runs.

The last check waits for a quiet database because each create is one transaction and only gateway processes write batches: once no gateway session is left and none can start, every create has committed or rolled back. If step 6 returns rows, do not start the older version (one before #1660 would run them as chat completions; a later one would leave them unrun). Start this version again, alone, turn `BATCH_ENABLED` on so its worker can run or seal those batches, cancel them or let them finish, and repeat steps 3 to 6.

Once the older version runs:

- A release from #1660 up to, but not including, #1673 reads `BATCH_EXPANSION_ENABLED` again, off by default, so it refuses its newer batch kinds until the setting is on; accepted batches keep running.
- Any release from #1660 serves `/v1/messages/batches` again, showing only the batches stored through it.
- A rollback rewrites no rows. A version before #1660 lists and purges batches of the newer kinds as if they were inline chat batches, and leaves uploaded files and webhooks unread until the next upgrade.
