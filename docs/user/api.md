# Calling the API

You have an account on a HybridInference gateway and you want to send it
requests from your own code. This page gets you from an API key to a working
call, shows the endpoints you're most likely to use, and explains the errors
you may run into.

The gateway speaks the OpenAI API, and Anthropic's Messages API as well, so
most SDKs and tools built for either work once you point them at your gateway.

## Before you start

You need two things:

- **The gateway's address.** Whoever runs your gateway gives it to you. The
  console and the API usually share one address, so if you sign in to the
  console at `https://gateway.example.com`, the OpenAI-compatible API is at
  `https://gateway.example.com/v1`. The examples on this page use that
  placeholder; replace it with your own.
- **An API key.** Sign in to the console and open **API Keys**. Create a key
  and copy it; **Show key** shows a saved key again later. Keys start with
  `hyi-`.

Treat the key like a password: every request made with it is billed to your
account. The examples read it from an environment variable:

```bash
export API_KEY='hyi-...'
```

## Authenticate

Send your key as a bearer token on every request:

```bash
curl -s https://gateway.example.com/v1/key \
  -H "Authorization: Bearer $API_KEY"
```

An `X-API-Key: <your key>` header works too, which is what Anthropic's SDKs
send.

`GET /v1/key` is a good first call. It describes the key you sent: its
project, the models it's limited to (`null` when it isn't), its budgets and
what it has spent, and `concurrency.max_in_flight`, how many requests it may
have running at once (`null` when unlimited). It keeps answering when your
quota is spent.

## List the models

`GET /v1/models` lists the models you can call:

```bash
curl -s https://gateway.example.com/v1/models \
  -H "Authorization: Bearer $API_KEY" | jq -r '.data[].id'
```

Use one of those ids as `model` in your requests. Each entry also gives the
model's `context_length`, `max_output_length`, `pricing` and input and output
modalities. A few things worth knowing:

- Send your key. Without one you see only what the gateway lists for anyone;
  a key only widens the list.
- An embedding model lists `embeddings` in its `supported_features`. Call it
  through `/v1/embeddings`, not chat.
- A model with `on_demand` set to `true` starts on shared GPUs when it's first
  asked for, so its first answer can take a while, and it may answer `503`
  while it waits for a GPU.
- If the gateway offers `auto` or `auto-<name>` models, each of those picks a
  suitable model for every request you send it.
- Anthropic's SDKs get the list in Anthropic's shape: `/v1/models` answers in
  that shape when the request carries an `anthropic-version` header, and
  `/anthropic/v1/models` always does.

The console's **Models** page shows the same catalog.

## Send a chat completion

`POST /v1/chat/completions` takes an OpenAI chat completion request:

```bash
curl -s https://gateway.example.com/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' \
  -d '{
    "model": "<model-id>",
    "messages": [{"role": "user", "content": "Say hello."}]
  }'
```

With the OpenAI Python SDK, set the base URL to your gateway's `/v1` and pass
your key:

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

Other OpenAI SDKs and tools work the same way: give them the base URL and
your key. The older `POST /v1/completions` endpoint is served too.

## Stream the answer

Set `stream` to `true` to get the answer as server-sent events while it's
generated:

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

Stream anything that may take a while. By default the gateway answers `504`
to a request that isn't streamed and hasn't finished within 120 seconds,
while a stream may run much longer. A stream also sends a keepalive every 15
seconds, which SDKs ignore.

## Embeddings

`POST /v1/embeddings` turns text into vectors with an embedding model.
`input` is one string or a list of strings:

```python
result = client.embeddings.create(
    model="<embedding-model-id>",
    input=["The quick brown fox", "jumps over the lazy dog"],
)
vectors = [item.embedding for item in result.data]
```

## The Responses API

`POST /v1/responses` takes OpenAI's Responses requests and works with the
gateway's chat models:

```python
response = client.responses.create(model="<model-id>", input="Say hello.")
print(response.output_text)
```

Unless you send `"store": false`, the gateway keeps the response, so you can
continue the conversation by passing its `id` as `previous_response_id`, read
it again with `GET /v1/responses/{id}` and delete it with
`DELETE /v1/responses/{id}`. Streaming works as it does in chat.

## Anthropic's Messages API

The gateway also serves Anthropic's Messages API, with the same keys and the
same models:

| Endpoint | Does |
|---|---|
| `POST /anthropic/v1/messages`, or `POST /v1/messages` | Sends a message, streamed or not |
| `POST /anthropic/v1/messages/count_tokens`, or `POST /v1/messages/count_tokens` | Counts a request's input tokens |

With Anthropic's Python SDK, use the `/anthropic` base URL; the SDK adds
`/v1/messages` itself:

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

Ask for the gateway's model ids, as `/v1/models` lists them. Errors on these
endpoints come in Anthropic's shape. To use the gateway from Claude Code, see
[Claude Code Setup](claude-code-setup.md).

## What the gateway adds to a response

A response from `/v1/chat/completions`, `/v1/responses` or `/v1/embeddings`
tells you in its `usage` what the request cost and how much you may still
spend, so you don't need to poll a balance endpoint after each call:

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

- `cost_usd` is what this request was charged. A free model's is `0`, and it's
  missing when the model has no known price.
- `quota` is your tightest limit after this charge: whichever of your key's,
  your project's and your account's daily and monthly limits has the least
  left. `scope` says whose limit it is (`key`, `project` or `account`) and
  `window` whether it's daily or monthly. An organization's limit is never
  shown here.
- A chat stream carries both in its usage chunk, and a Responses stream in its
  `response.completed` event. Anthropic `/v1/messages` responses don't carry
  them.
- When the gateway keeps its accounts in a currency other than US dollars,
  `usage` also has `cost` and `currency`, and `quota` has `quota`, `spent`,
  `remaining` and `currency`, in that currency.

Every response also carries an `X-Request-ID` header. When you report a
problem to whoever runs your gateway, include it: it's how they find your
request in their logs.

## Errors

On the OpenAI-compatible endpoints, an error is usually a JSON object whose
`error` holds a `message` saying what went wrong and a `code` repeating the
HTTP status. A `429` for a spent quota or budget is the exception: there
`error` is a short string, and `code`, `message` and the fields described
below sit at the top level of the body. An error that came from the model's
provider ends its message with `(request_id: …)`. The ones you're most likely
to see:

| Status | What it means | What to do |
|---|---|---|
| `400` | The request is malformed, or asks for something the model can't do, such as a prompt longer than its context window. The message says what | Fix the request |
| `401` | The key is missing, mistyped, expired or revoked | Check the key you send, or create a new one on **API Keys** |
| `403` | Your account can't make requests right now, for example because your email isn't verified yet or your organization is suspended | Follow the message, or ask your gateway's operator |
| `404` | No model has that id, or you may not use it: the gateway answers both the same way | Pick an id from `GET /v1/models` |
| `413` | The request body is too large, or holds too many JSON values | Send less in one request |
| `429` | A spending limit is used up, you have too many requests running at once, or too many failed sign-ins came from your address | See below |
| `503` | No route can serve the model right now, or an on-demand model is still waiting for a GPU | Retry later, or choose another model |
| `504` | A request that isn't streamed ran past the gateway's time limit | Stream it, or ask for less output |

A `429` has a `Retry-After` header saying how many seconds to wait:

- **A spent quota or budget** has `code` `budget_exceeded`, with `scope`,
  `window`, `reset_at` and a `message` that says which limit it was and how to
  get more. Your account's daily quota renews at 00:00 UTC and its monthly
  quota on the 1st of the month. A key's or a project's budget is raised in
  the console.
- **Too many requests at once** has `error.code`
  `concurrency_limit_exceeded`. Wait for one of your requests to finish. A
  project's limit is shared by all its keys, so a key can get this below its
  own limit.

## Where to go next

| If you want to | Read |
|---|---|
| Send many requests at once and collect the results later | [Batch Inference](batches.md) |
| Use the gateway from Claude Code | [Claude Code Setup](claude-code-setup.md) |
| Let your application create an API key on a user's account | [Getting API Keys for Your Application's Users](api-key-authorization.md) |
| See and manage the members of your organization | [Managing Your Organization](organizations.md) |

The console's **Requests** page shows the requests you've sent, and the
[Glossary](../glossary.md) explains the gateway's terms.
