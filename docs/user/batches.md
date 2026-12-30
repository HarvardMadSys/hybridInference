# Batch Inference

A batch is a set of inference requests you submit in one call and collect later, for work nobody is waiting on. The gateway runs them in the background, a few at a time per model, beside its interactive traffic. Operators: see [Running Batch Inference](../operator/batches.md).

All requests in a batch go to one target:

| Target | `url` / `endpoint` | Request body |
|---|---|---|
| Chat completions | `/v1/chat/completions` | A chat completion request |
| Text completions | `/v1/completions` | A text completion request, for models on self-hosted engines (see [Text completions in a batch](#text-completions-in-a-batch)) |
| Embeddings | `/v1/embeddings` | An embeddings request |
| Responses | `/v1/responses` | An independent Responses request |
| Messages | `/v1/messages` | An Anthropic Messages request; the create call also sends the `anthropic-version` header |

You submit the requests in one of two ways:

| Input method | Submit | Results |
|---|---|---|
| Direct requests | `POST /v1/batches` with the requests in a `requests` array | Paged from `/v1/batches/{id}/results`, or one JSONL export |
| JSONL file | Upload a JSONL file to `/v1/files`, then `POST /v1/batches` with its `input_file_id` | An output file and an error file, downloaded from `/v1/files` |

Both produce the same batch object. The shapes follow OpenAI's Batch API, so the OpenAI SDKs work with the file flow for the chat, text completions, embeddings and Responses targets: set the base URL to `https://your-gateway.example/v1` and pass your API key ([Calling the API](api.md)). Call the rest over HTTP. Anthropic's Message Batches API isn't served; see [Moving from Message Batches](#moving-from-message-batches).

```{note}
By default only `internal` users and administrators may create batches; your operator can change that. If batch inference is off or the gateway has no database, every batch route returns `404`.
```

## How it works

Creating a batch validates and stores its requests but runs nothing. Direct requests are validated before the create call returns, a file in the background, and one invalid request rejects the whole batch. The checks match an interactive request's, and each body or file line may nest at most 128 levels and hold no more JSON values than an interactive request body. For more, use an input file, which is read a line at a time.

The worker then starts requests as their models have room, in no particular order. Each runs like an interactive request, with the same models, fallback and price, logged under your account and counted toward your daily cost quota, except that:

- by default it runs only on routes the gateway hosts itself (see [Which routes batch work may use](../operator/batches.md#which-routes-batch-work-may-use));
- it uses batch work's own per-role limit, not your concurrent-request limit;
- a model runs fewer batch requests while it has interactive traffic.

Each request succeeds or fails on its own:

| Outcome | What happens |
|---|---|
| `408`, `425`, `429` or a `5xx` | Retried with exponential backoff and jitter, 5 seconds up to 15 minutes, while the batch's window is open. A retry that would start after the window closes fails with the last error |
| Any other `4xx` | Fails immediately |
| A timeout (`504` or the upstream call's own) | Fails immediately with `timeout`, since a long or repetitive output with a large `max_tokens` would time out again. A connection that times out while opening is retried |
| A provider's answer that the gateway can't store as JSON and UTF-8 | Fails with `upstream_error` (`502`), not retried. Any known charge stays recorded |
| `503` `model_queued` from an on-demand model waiting for a GPU | Not a failure and uses no attempt. The request waits for the deployment's `Retry-After` (two minutes if missing or invalid, at most 168 hours), the model gets no new batch requests for that long (at most 15 minutes), and this repeats until the model is up or the window ends |

If your operator turned the completion window off (`BATCH_COMPLETION_WINDOW_HOURS=0`), new batches have a `null` `expires_at` and never expire, and a request is tried at most 2,000 times (about two weeks at the backoff cap).

Before each request the gateway re-checks the API key that created the batch:

- A revoked or expired key, or a suspended or deleted account, fails the batch. Keep the key until the batch finishes.
- A spent daily or monthly quota pauses your batches until it is raised or renews (midnight UTC, or the 1st of the month UTC).
- A key that has spent its own budget pauses only the batches created with it.
- A role that no longer allows batches pauses them until it does.

Paused batches are re-checked within the hour. Running requests count against your quotas at what they may cost; if only those block the next request and actual charges leave room, it waits half a minute instead of pausing.

## Create a batch

```bash
curl -s https://your-gateway.example/v1/batches \
  -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' \
  -d '{
    "requests": [
      {
        "custom_id": "q-1",
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": {
          "model": "your-model-id",
          "messages": [{"role": "user", "content": "Summarize the plot of Hamlet."}]
        }
      },
      {
        "custom_id": "q-2",
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": {
          "model": "your-model-id",
          "messages": [{"role": "user", "content": "Translate \"good morning\" into French."}],
          "max_tokens": 50
        }
      }
    ],
    "metadata": {"project": "eval-42"}
  }'
```

| Field | Required | Meaning |
|---|---|---|
| `requests` | yes | At least one request |
| `requests[].custom_id` | yes | Your name for the request, 1–512 characters, unique in the batch |
| `requests[].method` | no | `POST`, the default |
| `requests[].url` | no | The target, the same for every request; default `/v1/chat/completions` |
| `requests[].body` | yes | The request body for that endpoint. `stream` must not be `true` |
| `metadata` | no | Up to 16 string pairs; keys up to 64 characters, values up to 512 |

A batch of direct requests may mix models, but not auto models (`auto`, `auto-<tier>`). Aliases resolve at creation, so changing an alias later doesn't move stored requests.

An invalid request rejects the whole batch with the usual error shape, naming the request. A model you may not use is reported as not found:

```json
{
  "error": {
    "message": "requests[1] (custom_id 'q-2'): Model 'no-such-model' not found",
    "code": 400
  }
}
```

Otherwise you get the new batch:

```json
{
  "id": "batch_6f1c0a7e2b8d4e55a1c3f9d2e4b6a8c0",
  "object": "batch",
  "endpoint": "/v1/chat/completions",
  "errors": null,
  "input_file_id": null,
  "completion_window": "24h",
  "status": "validating",
  "output_file_id": null,
  "error_file_id": null,
  "created_at": 1792929600,
  "in_progress_at": null,
  "expires_at": 1793016000,
  "finalizing_at": null,
  "completed_at": null,
  "failed_at": null,
  "expired_at": null,
  "cancelling_at": null,
  "cancelled_at": null,
  "request_counts": {"total": 2, "completed": 0, "failed": 0},
  "metadata": {"project": "eval-42"},
  "cost_usd": 0.0,
  "error": null
}
```

Direct-request batches have `null` file fields, and `usage` totals finished requests' tokens. The gateway adds `anthropic_version` (Messages batches), `cost_usd` (billed so far), `cost_unknown_attempts` (see [Costs](#costs)), `results_expires_at` and `error` (why the whole batch failed).

## Check on a batch

Poll `GET /v1/batches/{id}` until `status` is `completed`, `failed`, `expired` or `cancelled`:

| Status | Meaning |
|---|---|
| `validating` | Stored; nothing has started |
| `in_progress` | Running. A batch that fails or expires mid-run stays here until its running requests finish, so their results are kept |
| `finalizing` | A file batch writing its output files |
| `completed` | Every request finished, successfully or not; check each result |
| `failed` | The creating key or account is no longer valid (`error` is `owner_unauthorized`) and unstarted requests fail with `batch_failed`, or a file batch's input was invalid (listed in `errors`) and nothing ran |
| `expired` | The window (`created_at` to `expires_at`) closed first. Unstarted requests are `expired` with `batch_expired` |
| `cancelling` | Cancelled; running requests are finishing |
| `cancelled` | Cancelled. Unstarted requests never run |

`request_counts.completed` counts successes. `request_counts.failed` counts failures, including requests a failed or expired batch never ran. Cancelled requests are in neither.

## Read the results

`GET /v1/batches/{id}/results` pages through the requests in submission order:

```bash
curl -s "https://your-gateway.example/v1/batches/$BATCH_ID/results?limit=100" \
  -H "Authorization: Bearer $API_KEY"
```

```json
{
  "object": "list",
  "data": [
    {
      "id": "batch_req_1041",
      "custom_id": "q-1",
      "status": "completed",
      "response": {
        "status_code": 200,
        "request_id": "req_2c9f6a1d8e7b4c03a5f1e2d3c4b5a697",
        "body": {
          "id": "chatcmpl-9b1e",
          "object": "chat.completion",
          "model": "your-model-id",
          "choices": [
            {
              "index": 0,
              "message": {"role": "assistant", "content": "Prince Hamlet ..."},
              "finish_reason": "stop"
            }
          ],
          "usage": {"prompt_tokens": 14, "completion_tokens": 120, "total_tokens": 134}
        }
      },
      "error": null
    },
    {
      "id": "batch_req_1042",
      "custom_id": "q-2",
      "status": "failed",
      "response": null,
      "error": {"code": "invalid_request", "message": "...", "status": 400}
    }
  ],
  "has_more": false,
  "first_id": "batch_req_1041",
  "last_id": "batch_req_1042"
}
```

`limit` is 1–1000 (default 100), and a page also stops at about 8 MiB. While `has_more` is `true`, pass `last_id` as `after` for the next page. Unfinished requests are listed too: `queued` or `running`, with no `response` but possibly the last `error` of a retry.

A finished request is `completed`, with the endpoint's response in `response.body`, or `failed`, with an `error` whose `status` is the HTTP status behind it, if any. A request that never ran is `cancelled`, `expired` or `failed`. Error codes:

| `code` | Meaning |
|---|---|
| `invalid_request` | The model rejected the request (`400`, `422`) |
| `model_not_found` | The model is gone, or you may no longer use it (`404`) |
| `forbidden` | Refused (`403`) |
| `rate_limited` | Still rate-limited after every retry (`429`) |
| `timeout` | Ran out of time (`504`); not retried |
| `service_unavailable` | No endpoint could serve it after every retry (`503`) |
| `model_queued` | The model was still waiting for capacity (`503`) when the window closed |
| `upstream_error` | Another server error after every retry, such as the provider refusing this gateway's own key or account (`401`, `402`) |
| `result_too_large` | The response exceeded the per-request limit, or the batch reached its storage limit (remaining requests then fail without running) |
| `batch_route_unavailable` | Not run: batches may no longer use any endpoint of the model (`400`) |
| `batch_failed` | Not run: the batch failed |
| `batch_expired` | Not run before the window closed |

A short Python client that submits a batch, waits and collects every result:

```python
import time

import httpx

client = httpx.Client(
    base_url="https://your-gateway.example/v1",
    headers={"Authorization": "Bearer hyi-..."},
    timeout=120,
)

prompts = ["Summarize the plot of Hamlet.", "Name three prime numbers."]
batch = client.post(
    "/batches",
    json={
        "requests": [
            {
                "custom_id": f"q-{i}",
                "body": {
                    "model": "your-model-id",
                    "messages": [{"role": "user", "content": prompt}],
                },
            }
            for i, prompt in enumerate(prompts)
        ]
    },
).raise_for_status().json()

while batch["status"] not in ("completed", "failed", "expired", "cancelled"):
    time.sleep(30)
    batch = client.get(f"/batches/{batch['id']}").raise_for_status().json()

results, after = {}, None
while True:
    params = {"limit": 1000, **({"after": after} if after else {})}
    page = client.get(f"/batches/{batch['id']}/results", params=params).raise_for_status().json()
    for result in page["data"]:
        results[result["custom_id"]] = result
    if not page["has_more"]:
        break
    after = page["last_id"]
```

## Retry the failed requests

`POST /v1/batches/{id}/retry-failed` copies a finished batch's requests that failed with `timeout`, `service_unavailable`, `model_queued`, `upstream_error` or `rate_limited` into a new direct-request batch, with the same `custom_id`, body and order. Other failures are skipped, completed requests aren't rerun or billed, and the source batch doesn't change.

```json
{
  "id": "batch_0193...",
  "object": "batch.retry_failed",
  "source_batch_id": "batch_0192...",
  "retried": 12,
  "skipped": 3
}
```

The new batch keeps the source's target, adds `retried_from` to its `metadata`, returns results only through `/v1/batches/{id}/results`, and counts toward your limits like any new batch. Only the owner can retry, with the role needed to create batches. It returns `409` while the source is unfinished or has nothing to retry, and `404` for an unknown, deleted or other user's batch. You can retry a source again while its results exist.

## Cancel or delete a batch

`POST /v1/batches/{id}/cancel` cancels unstarted requests. Running ones finish and keep their results, with the batch `cancelling` until then. Cancelling a finished batch returns it unchanged.

`DELETE /v1/batches/{id}` deletes a batch, its requests and results in any status, and returns `{"id": "batch_...", "object": "batch.deleted", "deleted": true}`. It returns `409` while a request holds a live upstream lease: cancel, wait for running requests to finish or their leases to expire, then delete.

Finished batches are deleted automatically after seven days by default, so collect results before then.

## List your batches

`GET /v1/batches` lists your batches newest first. `limit` is 1–100 (default 20); pass the previous page's `last_id` as `after`. It includes batches made through the removed `/v1/messages/batches` (ids starting `msgbatch_`).

Any of your API keys can read, download, cancel, delete and list your batches, even after your role or daily quota stops you creating new ones. Another user's batch reads as not found. Administrators may read, cancel and delete any batch, and each such access through `/v1` is audited against the owner; see [Other users' batches](../operator/batches.md#other-users-batches).

## Batches from a file

For a large job, upload a JSONL file with one request per line and create a batch from it:

```bash
curl -s https://your-gateway.example/v1/files \
  -H "Authorization: Bearer $API_KEY" \
  -F purpose=batch -F file=@requests.jsonl

curl -s https://your-gateway.example/v1/batches \
  -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' \
  -d '{"input_file_id": "file-…", "endpoint": "/v1/chat/completions", "completion_window": "24h"}'
```

Each line is `{"custom_id", "method": "POST", "url", "body"}`, with `url` equal to the batch's `endpoint` and the same model on every line. If any line is invalid, the batch is `failed`, nothing runs, and `errors` lists the problems by line number. Otherwise it runs, is briefly `finalizing`, and ends with `output_file_id` (successes) and `error_file_id` (the rest), either `null` if empty.

Download with `GET /v1/files/{id}/content`. A result file is byte-identical on every download, with its size and SHA-256 (`ETag`) fixed when the batch ends. Downloads stream, so they may run as long as `STREAM_REQUEST_TIMEOUT_SECONDS` allows (an hour by default) instead of the usual 120 seconds.

`GET /v1/files` lists your files, `GET /v1/files/{id}` returns one, and `DELETE /v1/files/{id}` deletes one permanently. A deleted output file isn't regenerated, and deleting an input file doesn't affect batches made from it.

Downloads built from batch results or stored requests (result files, `GET /v1/batches/{id}/output.jsonl`, console downloads) share slots:

- At most 8 per gateway process and 2 per user; beyond that you get `429` with `Retry-After`.
- A download ends if the client reads nothing for 60 seconds, or falls a minute behind an average of 16 KiB/s. The file arrives truncated, so save a large file to disk before processing it slowly.
- Uploaded input files have slots of their own, 32 per gateway process and 8 per user, under the same rules.

With the OpenAI Python SDK:

```python
from openai import OpenAI

client = OpenAI(base_url="https://your-gateway.example/v1", api_key="hyi-...")
upload = client.files.create(file=open("requests.jsonl", "rb"), purpose="batch")
batch = client.batches.create(
    input_file_id=upload.id, endpoint="/v1/chat/completions", completion_window="24h"
)
# ... poll client.batches.retrieve(batch.id) until it has ended, then:
output = client.files.content(batch.output_file_id).text
```

A finished direct-request batch can also be exported in the same line shape with `GET /v1/batches/{id}/output.jsonl` (`409` until it has finished).

## Messages in a batch

A `/v1/messages` batch contains Anthropic Messages bodies, and its create call sets their API version in the `anthropic-version` header:

```bash
curl -s https://your-gateway.example/v1/batches \
  -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' \
  -H 'anthropic-version: 2023-06-01' \
  -d '{
    "requests": [
      {
        "custom_id": "q-1",
        "url": "/v1/messages",
        "body": {
          "model": "your-model-id",
          "max_tokens": 512,
          "messages": [{"role": "user", "content": "Summarize the plot of Hamlet."}]
        }
      }
    ]
  }'
```

From a file, every line has `"url": "/v1/messages"` and the create call sends the same header:

```python
batch = client.batches.create(
    input_file_id=upload.id,
    endpoint="/v1/messages",
    completion_window="24h",
    extra_headers={"anthropic-version": "2023-06-01"},
)
```

- The header is required on a Messages batch and rejected on any other. Known versions are `2023-06-01` and `2026-10-21`; `BATCH_ANTHROPIC_VERSIONS` sets which ones new batches may use. An `anthropic_version` field in any body is rejected.
- The batch keeps its version (`anthropic_version`) for every request. `2026-10-21` rejects `temperature`, `top_p`, `top_k`, document blocks in assistant messages and citations on user text.
- Reading, listing, cancelling, deleting and downloading need no version header.
- `anthropic-beta` and `betas` are rejected.
- Anything the gateway can't run exactly as written rejects the whole batch: server tools, Files API sources, MCP servers, containers, any `cache_control` other than `ephemeral` with the default five-minute lifetime (longer caches cost more than the route's cache-write price), a `service_tier` other than `auto` or `standard_only`, and parameters the route can't pass on, such as extended thinking, cache control or structured output on a non-Anthropic backend.

Each request is one turn. The gateway never runs your tools: your program runs them and sends the result in a new request.

## Moving from Message Batches

The gateway doesn't serve `/v1/messages/batches` or `/anthropic/v1/messages/batches`. Every operation there returns `410 Gone` with a pointer here, so the Anthropic SDKs' `messages.batches` methods fail. Online `/v1/messages` and `/anthropic/v1/messages` are unaffected. Use `/v1/batches` with the Messages target:

| Message Batches | `/v1/batches` |
|---|---|
| `POST /v1/messages/batches`, header `anthropic-version`, body `{"requests": [{"custom_id", "params"}]}` | `POST /v1/batches`, header `anthropic-version`, body `{"requests": [{"custom_id", "url": "/v1/messages", "body"}]}` |
| `GET /v1/messages/batches`, `GET …/{id}` | `GET /v1/batches`, `GET /v1/batches/{id}` |
| `POST …/{id}/cancel` | `POST /v1/batches/{id}/cancel` |
| `DELETE …/{id}`, only once ended | `DELETE /v1/batches/{id}`, refused only while a request is running |
| `GET …/{id}/results` (`{"custom_id", "result"}` lines) | `GET /v1/batches/{id}/results` (pages) or `/output.jsonl` |
| `processing_status` `in_progress` / `canceling` / `ended` | `status` (`completed`, `cancelled`, `expired`, …) |
| `request_counts` `processing` / `succeeded` / `errored` / `canceled` / `expired` | `request_counts` `total` / `completed` / `failed` |
| An invalid request became one `errored` result | An invalid request rejects the whole batch |
| `custom_id` up to 64 letters, digits, `_`, `-` | `custom_id` of 1–512 characters |
| Webhook event `message_batch.ended` | `batch.completed`, `batch.failed`, `batch.expired` or `batch.cancelled` |

Old `msgbatch_` batches still run and are managed through `/v1/batches` and the console with the common result lines. Their webhook event stays `message_batch.ended`, and an `Idempotency-Key` used on the old routes doesn't replay through `/v1/batches`. A program that mixed good and bad requests must now drop the one the error names and resubmit.

## Embeddings and Responses in a batch

Both batch like chat, inline or from a file. A Responses request must stand alone: `store` absent or `false`, and no `previous_response_id`, `conversation`, `background` or `stream`. Hosted tools, file inputs and any field the gateway would drop are rejected. `metadata` follows `/v1/responses`: at most 16 string pairs, keys up to 64 characters, values up to 512.

## Text completions in a batch

A `/v1/completions` batch holds the same requests as [Complete raw text](api.md#complete-raw-text), inline or from a file:

- Only models with a self-hosted engine (vLLM or SGLang) that batch work may use accept them. A request for any other model rejects the whole batch, like any invalid request; send it in a chat completions batch instead.
- A model with `completions` in `supported_features` takes only these requests. A chat completions, Messages or Responses batch that names it is refused when it's created. A direct-request batch gets `400`. A file batch ends `failed`, with the line in `errors`, and runs nothing.
- Each request holds one prompt, a string or one list of token ids, and returns one completion: `n` and `best_of` must be 1, and `stream` must not be `true`.
- `max_tokens` defaults to 16, as on OpenAI, so set it for longer answers.

Each result's `response.body` is a `text_completion` object: the answer is in `choices[0].text`, with `logprobs` in the completions shape if you asked for them.

## Submitting safely twice

A create call can time out after the batch was stored. Send an `Idempotency-Key` header (the SDKs don't) so you can retry it:

- The same key and request (and `anthropic-version`, for Messages) returns the original batch, even if your quota or role has since changed. A different request returns `409`.
- A key maps to one batch across both input methods, even when calls race.
- Keys last until a day after the batch ends. After the batch is deleted, the key returns `410` for at least a day.
- Keys belong to your account, so any of your API keys can replay one, without changing the key the batch runs under.

## Costs

Each attempt is billed like an interactive request, with no batch charge. `cost_usd` sums attempts with a known cost. If an attempt's result was lost after sending (a gateway timeout, a worker stopping), the provider may still have charged it; it counts in `cost_unknown_attempts`, and a retried request may have run more than once.

## Webhooks

To be notified instead of polling, register one HTTPS endpoint with `PUT /v1/batch_webhook` (`{"url": "https://…"}`) or on the console's **Batches** page. The response shows the signing secret, `whsec_…`, once; `"rotate_secret": true` issues a new one. `GET /v1/batch_webhook` shows it, `DELETE` removes it, and `GET /v1/batch_webhook/events` lists recent deliveries.

`PUT` needs the batch-creation role (`BATCH_MIN_ROLE`) and returns `403` without it. If your role is lowered, you can still read, inspect and delete the webhook, and it keeps delivering events for existing batches.

When a batch ends, the gateway POSTs `batch.completed`, `batch.failed`, `batch.expired` or `batch.cancelled` (`message_batch.ended` for old Message Batches batches). The body is `{"id", "object": "event", "type", "created_at", "data": {"id"}}`; fetch results with your API key.

- Deliveries use Standard Webhooks signing. Verify `webhook-signature`: `v1,` plus a base64 HMAC-SHA256 of `"{webhook-id}.{webhook-timestamp}.{body}"`, keyed with the secret's base64 part.
- A non-`2xx` answer is retried with backoff, up to eight attempts, so deduplicate on `webhook-id`.
- Events go out one at a time. Three timeouts in a row pause deliveries for ten minutes, doubling each time up to an hour.
- The URL must be HTTPS to a public address. Private, loopback, link-local and cloud-metadata addresses are refused on save, on every redirect and on every connection.

## Batches in the console

The console's **Batches** page lists your batches with name, target, model, input method, status, outcomes, tokens and known cost. You can search, filter, cancel, delete, download results and set up your webhook. Statuses are grouped:

| Shown as | Statuses |
|---|---|
| **Processing** | `validating`, `in_progress`, `finalizing` or `cancelling`, and paused batches |
| **Completed** | `completed` with every request succeeded |
| **With issues** | `failed`, `expired`, or `completed` with any unsuccessful request |
| **Cancelled** | `cancelled` |

Results download only after a batch finishes. The page appears when batch inference is on (`BATCH_ENABLED`) and your role meets `BATCH_MIN_ROLE`, or when you already have batches or a webhook. Below that role you can manage existing batches but not create new ones. `GET /user/batch-capabilities` returns all of this.

### Creating a batch in the console

**Create batch** turns a JSONL file into a Chat Completions or Embeddings batch. Nothing runs until you confirm.

1. **Upload data.** Lines as in [Batches from a file](#batches-from-a-file); `url` and `method` are optional. The type comes from `url`, or from the body (`messages` or `input`), and the page asks only if no line says. Mixed types, a contradictory `url` or another endpoint are errors.
2. **Configure.** Name the batch and pick one model for every request if the file names several or one you can't use. For Chat you can also set `temperature` and `max_tokens`; your `max_tokens` also replaces a request's `max_completion_tokens`.
3. **Check and confirm.** Every line is checked without running or billing anything. Problems list line, `custom_id` and field, and download as CSV or JSONL.

The console is stricter than `/v1/batches`: a field the gateway wouldn't forward, such as `max_output_tokens` on a Chat request or `user`, is an error instead of being dropped. So are a byte-order mark and repeated keys, which `/v1/batches` accepts. Neither accepts `NaN` or `Infinity`. Stored requests name the canonical model and must fit the upload size limit.

A console batch runs under your active API key. Revoking or regenerating that key fails its unfinished requests; signing out doesn't. If the key or resolved model changes between check and submit, check again. Uploading and checking are free; submitting needs quota. The browser keeps each submission's `Idempotency-Key` until the outcome is known, so a reload or second tab finds the batch instead of creating another. If no response arrived and over a day has passed, the page asks before resubmitting, since that can create and bill a second batch.

The page can also copy a console batch, or an API file batch of the Chat or Embeddings target whose input file is still stored, as a new batch; list and delete uploaded files (kept for `BATCH_FILE_RETENTION_DAYS`; if your settings changed the requests, the batch stores its own copy, which counts toward your storage); and export a finished batch's failed, expired and cancelled requests as a new input file.

## Limits

Defaults; your operator can change each with the setting shown (see [Running Batch Inference](../operator/batches.md)). Split a job that's too large.

| Limit | Default | Operator's setting |
|---|---|---|
| Create request body or uploaded input file | 32 MiB (`413` above) | `BATCH_MAX_BODY_MB` |
| Requests per batch | 50,000 | `BATCH_MAX_REQUESTS` |
| JSON values in a create request body or input file line | 1.5 million, counted as below (`413` above, for a body) | Not configurable |
| Unfinished batches per user (`validating`, `in_progress`, `finalizing`, `cancelling`) | 10 (`429` above) | `BATCH_MAX_ACTIVE_PER_USER` |
| Unfinished requests per user, across batches | 100,000 (`429` above) | `BATCH_MAX_QUEUED_REQUESTS_PER_USER` |
| Create requests per user in progress, from the first byte until the batch is stored (per gateway process) | 4 (`429` above) | Not configurable |
| Batches created per user per hour, including finished and cancelled | 60 (`429` above) | `BATCH_MAX_CREATES_PER_HOUR` |
| One line of an input file | 4 MiB | `BATCH_MAX_LINE_KB` |
| Input files a user may keep | 512 MiB | `BATCH_FILES_MAX_TOTAL_MB_PER_USER` |
| Uploads per user per hour, including failed ones (per gateway process) | 60 | `BATCH_FILE_UPLOADS_PER_HOUR` |
| Days an uploaded input file is kept | 30 | `BATCH_FILE_RETENTION_DAYS` |
| Time to start a batch's requests (`completion_window`) | 24 hours, 1–168; file batches always 24; `0` means no limit for any batch | `BATCH_COMPLETION_WINDOW_HOURS` |
| Days a finished batch and its results are kept | 7 | `BATCH_RETENTION_DAYS` |
| Response one request may store | 4 MiB | `BATCH_MAX_RESULT_KB` |
| Responses one batch may store (per gateway process; `0` means no limit) | 8 GiB | `BATCH_MAX_RESULTS_MB_PER_BATCH` |

A batch keeps the window and retention it was created with.

JSON values are counted on a body's bytes before it is decoded, as for any request: each string counts 2, whatever its text, and outside strings each comma counts 2 and each colon, `[` or `{` 4. A chat request with one message counts about 100, so a direct batch reaches the limit at about 15,000 such requests, and the `413` gives the body's count. Send a larger batch as a file, which is counted a line at a time. The JSON text in a request's tool calls, such as `function.arguments`, is counted apart, by the same rule: all the calls of one request may hold 1.5 million together.

## Errors from the create call

| Status | When |
|---|---|
| `400` | Invalid JSON or batch; an invalid request, unknown or auto model, chat request to a model that answers only `/v1/completions`, or repeated `custom_id`; too many requests; a missing, unknown or disallowed `anthropic-version` on a Messages batch, or one on another batch; an `anthropic_version` field; an `anthropic-beta` header; or an `X-On-Behalf-Of` header |
| `401` | The API key is invalid or expired, or the account became unavailable before the batch was stored |
| `403` | Your role may not create batches, or the credential is an inference grant (`insufficient_scope`) |
| `404` | Batch inference isn't available |
| `409` | The `Idempotency-Key` was used with a different request |
| `410` | The `Idempotency-Key`'s batch was deleted |
| `413` | The body exceeds the size or JSON-value limit: split it, or use an input file |
| `429` | Too many unfinished batches or requests, too many batches created this hour (`Retry-After` says when you can create another), a spent daily or monthly quota, or a key that has spent its budget |

A file batch counts against the unfinished-request limit while its file is read. If it goes over, it's `failed` with `queued_request_limit` in `errors`.

## Compared with OpenAI's batch API

- No batch discount: the gateway runs each request itself, at the interactive price.
- Limits are your gateway's (see [Limits](#limits)) and lower than providers'.
- A file batch's 24-hour window is when the gateway stops starting requests, so a batch can end after `expires_at`. With the window turned off, a file batch still reports `completion_window` `24h`, with a `null` `expires_at`.
- Direct requests, `GET /v1/batches/{id}/results`, the JSONL export, `POST /v1/batches/{id}/retry-failed`, `DELETE /v1/batches/{id}`, `Idempotency-Key`, the Messages target and the cost fields are this gateway's additions.
- Files exist only with `purpose=batch`, for batches.
- Messages batches belong to your account; there are no workspaces.
