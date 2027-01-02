# Calling the API

A HybridInference gateway speaks the OpenAI API and Anthropic's Messages API,
so most SDKs and tools built for either work once you point them at it.

## Before you start

You need the gateway's address, from your operator, and an API key. The API
usually lives under the console's address: if you sign in at
`https://gateway.example.com`, the OpenAI-compatible API is at
`https://gateway.example.com/v1`, the placeholder used below.

To get a key, sign in to the console, open **API Keys** and create one.
**Show key** shows a saved key again. Keys start with `hyi-` and work like a
password: everything sent with yours is billed to your account.

```bash
export API_KEY='hyi-...'
```

## Authenticate

Send the key as a bearer token, or in an `X-API-Key` header as Anthropic's
SDKs do:

```bash
curl -s https://gateway.example.com/v1/key \
  -H "Authorization: Bearer $API_KEY"
```

`GET /v1/key` describes the key: its project, the models it's limited to
(`null` if none), its budgets and spend, and `concurrency.max_in_flight`, how
many requests it may run at once (`null` if unlimited). It works even after
your quota is spent.

## List the models

```bash
curl -s https://gateway.example.com/v1/models \
  -H "Authorization: Bearer $API_KEY" | jq -r '.data[].id'
```

Use one of these ids as `model`. Each entry also gives `context_length`,
`max_output_length`, `pricing` and input and output modalities. The console's
**Models** page shows the same list.

- Without a key you see only the public list.
- Models with `embeddings` in `supported_features` work only through
  `/v1/embeddings`.
- Models with `completions` in `supported_features` work only through
  `/v1/completions` ([Complete raw text](#complete-raw-text)).
- A model with `on_demand: true` starts on shared GPUs at its first request.
  Expect a slow first answer, or `503` while it waits for a GPU.
- `auto` and `auto-<name>` models pick a suitable model for each request.
- `/anthropic/v1/models` returns Anthropic's shape, as does `/v1/models` with
  an `anthropic-version` header. That list leaves out the models that work only
  through `/v1/embeddings` or `/v1/completions`.

## Send a chat completion

```bash
curl -s https://gateway.example.com/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' \
  -d '{
    "model": "<model-id>",
    "messages": [{"role": "user", "content": "Say hello."}]
  }'
```

With the OpenAI Python SDK, or any OpenAI client, set the base URL to your
gateway's `/v1`:

```python
import os

from openai import OpenAI

client = OpenAI(base_url="https://gateway.example.com/v1", api_key=os.environ["API_KEY"])

response = client.chat.completions.create(
    model="<model-id>",
    messages=[{"role": "user", "content": "Say hello."}],
)
print(response.choices[0].message.content)
```

`tools` takes `function` and `custom` tools, which your client runs. A tool of
any other type, such as a provider's own web search, gets a `400`.

A content part that names a file by `file_id` gets a `400`: files uploaded to
`/v1/files` are for [batches](batches.md) only. Send the content inline, to a
model that accepts it.

A prompt-cache marker (`cache_control`) can leave out `ttl` or set it to `5m`.
The gateway prices cache writes for five minutes only, so a marker with any
other `ttl` gets a `400` if it would reach the provider.

For models that list `reasoning_effort` values in `/v1/models`, pass
`reasoning_effort` in Chat Completions or `reasoning.effort` in Responses (use
`"none"` to turn reasoning off). In Anthropic's Messages API, pass
`output_config.effort` for a level or `thinking: {"type": "disabled"}` to turn
reasoning off. On models with strict reasoning enabled, an unsupported level
returns `400` and a supported level with no online route returns `503`.

## Complete raw text

`POST /v1/completions` is OpenAI's text-completions endpoint. The model continues
the `prompt` exactly as you send it, with no chat template, which is what a base
model needs and what scoring text needs:

```python
response = client.completions.create(
    model="<model-id>",
    prompt="The capital of France is",
    max_tokens=8,
    logprobs=2,
)
print(response.choices[0].text)
```

- Only models served on self-hosted engines (vLLM and SGLang) answer it. Any
  other model answers 400 and is used through `/v1/chat/completions` instead.
- A model with `completions` in `supported_features`, such as a base model, has
  no chat template and answers only here. A chat request to it, through
  `/v1/chat/completions`, `/v1/responses` or `/v1/messages`, gets 400 with
  OpenAI's message, which names the endpoint you called:
  `This is not a chat model and thus not supported in the v1/chat/completions endpoint. Did you mean to use v1/completions?`
  OpenAI answers 404 here, but on the gateway a 404 means an unknown model.
- The answer has OpenAI's completions shape: `choices[0].text`, and with
  `logprobs` (0 to 20) the `tokens`, `token_logprobs`, `top_logprobs` and
  `text_offset` of each generated token.
- `max_tokens` defaults to 16, as on OpenAI.
- `echo: true` returns the prompt before the answer, and with `logprobs` the
  prompt's own token logprobs. On vLLM, `max_tokens: 0` with `echo` scores a
  prompt without generating anything.
- `prompt` is a string or one list of token ids. Each request returns one
  completion, so `n` and `best_of` must be 1; send one request per prompt.
- `top_k`, `min_p` and `logprob_token_ids` work where the model's listing
  includes them, as on chat.
- Batches accept `/v1/completions` too, with the same body; see
  [Text completions in a batch](batches.md#text-completions-in-a-batch).

## Stream the answer

Set `stream` to `true` to receive server-sent events:

```python
stream = client.chat.completions.create(
    model="<model-id>",
    messages=[{"role": "user", "content": "Write a haiku about routers."}],
    stream=True,
)
for chunk in stream:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
```

Stream anything slow. By default a non-streamed request that runs past 120
seconds gets `504`, while a stream can run much longer, with a keepalive every
15 seconds.

## Embeddings

`POST /v1/embeddings` takes one string or a list as `input`:

```python
result = client.embeddings.create(
    model="<embedding-model-id>",
    input=["The quick brown fox", "jumps over the lazy dog"],
)
vectors = [item.embedding for item in result.data]
```

## The Responses API

`POST /v1/responses` accepts OpenAI Responses requests for chat models:

```python
response = client.responses.create(model="<model-id>", input="Say hello.")
print(response.output_text)
```

An `input_file` or `input_image` part that references a `file_id` returns
`400` (`unsupported_file_reference`), including in a tool result. Any other
`input_file` or `file` part, such as one with `file_data` or `file_url`, returns
`400` (`unsupported_file_input`). Send the document's text or use `image_url`
for an image.

On a gateway that keeps request content (off by default), the response is
stored unless you send `"store": false`: pass its `id` as
`previous_response_id` to continue, `GET /v1/responses/{id}` to fetch it, or
`DELETE /v1/responses/{id}` to delete it. The response's `store` field says
whether it was stored; if it's `false`, those requests get a `404`, so send the
whole conversation in `input` instead. Streaming works as for chat.

## Anthropic's Messages API

| Endpoint | Does |
|---|---|
| `POST /anthropic/v1/messages`, or `POST /v1/messages` | Sends a message, streamed or not |
| `POST /anthropic/v1/messages/count_tokens`, or `POST /v1/messages/count_tokens` | Counts a request's input tokens |

With Anthropic's Python SDK, use the `/anthropic` base URL:

```python
import os

import anthropic

client = anthropic.Anthropic(
    base_url="https://gateway.example.com/anthropic", api_key=os.environ["API_KEY"]
)

message = client.messages.create(
    model="<model-id>",
    max_tokens=512,
    messages=[{"role": "user", "content": "Say hello."}],
)
print(message.content[0].text)
```

Use the gateway's model ids from `/v1/models`. Errors here come in Anthropic's
shape. For Claude Code, see [Claude Code Setup](claude-code-setup.md).

### JSON output in Messages

Pass a JSON Schema in `output_config.format`. For example, add this field to
a Messages request to ask for an integer answer in an object.

```json
{
  "output_config": {
    "format": {
      "type": "json_schema",
      "schema": {
        "type": "object",
        "properties": {"answer": {"type": "integer"}},
        "required": ["answer"]
      }
    }
  }
}
```

Native Anthropic routes receive `output_config` unchanged. On OpenAI-compatible
routes the gateway sends the schema as `response_format` or describes it in
the prompt when the endpoint cannot accept it. An invalid format or a schema
outside the gateway's validation limits returns HTTP 400 before generation.

For non-streaming replies the gateway unwraps fenced JSON and checks the
answer within the same limits as Chat Completions. It may ask again up to
twice. Each generation counts toward your bill, while response `usage` covers
only the returned reply. Validate the result in your application. The last
available answer can still miss the schema, and streams pass through without
checking or retrying the output.

## What the gateway adds to a response

Responses from `/v1/chat/completions`, `/v1/responses` and `/v1/embeddings`
report cost and remaining allowance in `usage`:

```json
"usage": {
  "prompt_tokens": 1000,
  "completion_tokens": 500,
  "total_tokens": 1500,
  "cost_usd": 0.002,
  "quota": {
    "scope": "account",
    "window": "day",
    "quota_usd": 10.0,
    "spent_usd": 2.502,
    "remaining_usd": 7.498,
    "reset_at": "2026-12-01T00:00:00+00:00"
  }
}
```

- `cost_usd` is this request's charge: `0` for a free model, absent if the
  price is unknown.
- `quota` is the daily or monthly limit of your key, project or account
  (`scope`, `window`) with the least left after this charge. Organization
  limits never appear.
- Streams report both in the chat usage chunk or the Responses
  `response.completed` event. Anthropic `/v1/messages` responses don't.
- On a gateway that bills in another currency, `usage` adds `cost` and
  `currency`, and `quota` adds `quota`, `spent`, `remaining` and `currency`.

Include a response's `X-Request-ID` header when you report a problem.

## Errors

OpenAI-compatible endpoints usually return `{"error": {"message", "code"}}`,
with `code` repeating the HTTP status. A `429` for a spent quota or budget
puts a short string in `error` and `code`, `message` and the fields below at
the top level. Errors from the model's provider end with `(request_id: …)`.

| Status | What it means | What to do |
|---|---|---|
| `400` | The request is malformed, or asks for something the model can't do, such as a prompt longer than its context window or a chat request to a model that answers only `/v1/completions`. The message says what | Fix the request |
| `401` | The key is missing, mistyped, expired or revoked | Check the key you send, or create a new one on **API Keys** |
| `403` | Your account can't make requests right now, for example because your email isn't verified yet or your organization is suspended | Follow the message, or ask your gateway's operator |
| `404` | No model has that id, or you may not use it. The gateway doesn't distinguish the two | Pick an id from `GET /v1/models` |
| `413` | The request body is too large, or has too many JSON values | Send less in one request |
| `429` | A spending limit is used up, you have too many requests running at once, or too many failed sign-ins came from your address | See below |
| `503` | No route can serve the model right now, or an on-demand model is still waiting for a GPU | Retry later, or choose another model |
| `504` | A non-streamed request ran past the gateway's time limit | Stream it, or ask for less output |

A `429` has a `Retry-After` header in seconds.

- **A spent quota or budget** has `code` `budget_exceeded`, with `scope`,
  `window`, `reset_at` and a `message` naming the limit. Account quotas renew
  at 00:00 UTC (daily) and on the 1st (monthly); raise key and project budgets
  in the console.
- **Too many requests at once** has `error.code`
  `concurrency_limit_exceeded`. Wait for one to finish. A project's keys share
  its limit, so a key can hit this below its own.

The console's **Requests** page shows what you've sent, and the
[Glossary](../glossary.md) explains the gateway's terms.
