# Adding a New Local Model

The gateway can route to any OpenAI-compatible server you run: vLLM, SGLang,
Ollama or your own. It sends chat to `/v1/chat/completions`, and embeddings
(`model_type: embedding`) to `/v1/embeddings`. A base model, which has no chat
template, takes `model_type: completion` and is served on `/v1/completions`
only, through a `vllm` or `sglang` route. Hosted providers are in
[Adding a New Model](adding-models.md).

## Step 1: Start the local model server

The catalog example below uses `kind: sglang`, so start SGLang:

```bash
python -m sglang.launch_server \
  --model-path <hf-org>/<hf-model> \
  --host 0.0.0.0 \
  --port 8007 \
  --served-model-name my-local-model
```

On vLLM:
`vllm serve <hf-org>/<hf-model> --port 8007 --served-model-name my-local-model`.

For real traffic, add the full context window (if the KV cache holds it) and
the model card's reasoning and tool-call parsers; see the
[Checklist for a new model](adding-models.md#checklist-for-a-new-model). Check
the server directly (local servers usually need no key):

```bash
curl http://localhost:8007/v1/models | jq
curl -s -X POST http://localhost:8007/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "my-local-model",
    "messages": [{"role": "user", "content": "Hello"}],
    "max_tokens": 32
  }' | jq
```

The gateway reaches it at `http://host.docker.internal:<port>` from Docker, or
`http://localhost:<port>` when running on the host. For a server elsewhere, see
[A server on another machine](#a-server-on-another-machine).

## Step 2: Register the model

**Connect GPU server** adds the server and the models you pick in one step;
**Create model** adds one model with a route. Both apply at once.

### Connect a GPU server

1. In **Admin → Routing → Providers**, choose **Connect GPU server**. Enter a
   **Server name**, the **Base URL** (the OpenAI-compatible API ending in
   `/v1`, starting with `http://` or `https://`) and the engine's **API key**,
   if any. The **Slug** (made from the name) is the custom provider's name.
   **Find models** lists the server's models without saving anything.
2. Choose models. Each gets a **Gateway model ID**, the `model` clients send,
   by default the last part of the served name in lower case: `Qwen/Qwen3-8B`
   becomes `qwen3-8b`, `llama3.1:8b` becomes `llama3.1-8b`. Set
   **Context length** (vLLM, SGLang and llama-server report it) and
   **Max output**, tick **Tool calls** and **Image input** if supported, and
   set **Prompt** and **Completion** prices per million tokens (default 0).
3. Choose **Connect**. A down server or rejected key fails a first check
   before anything is saved. Then confirm adding the provider with a code, your
   password or a fresh single sign-on, and each model is saved after one short
   check.

Routes are `deployment_type: self_hosted`, weight 1, no concurrency limit,
editable in **Routing → Routes**. New models are admin-only until you open
them in **Routing → Models**.

Watch for:

- **An existing gateway model ID** adds a route to that model, serving its
  users from this server too, so such models are never pre-selected.
- **A slug or Base URL already in use** is refused; add more of a connected
  server's models in **Routing → Routes**.
- **Base URL checks.** No `?` or `#`, even with nothing after it, and no cloud
  metadata address. With `ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0`, no private
  or loopback address either, `host.docker.internal` included.
- **Your confirmation covers only the provider** (a single sign-on confirms
  one change within five minutes, and **Connect** waits for it). A model whose
  ID is reserved for an application, or whose route would send the provider's
  keys to a new address, isn't saved; add it in **Routing → Routes**.
- **Failures are per model** and listed with reasons. **Try again** helps while
  the server is still loading a model; it isn't offered if an alias or a new
  model took the ID, or the save needs its own confirmation.
- **Back** then **Find models** keeps your choices while the Base URL points to
  the same server.

**Use an API key** unless only the gateway can reach the server; without one,
anyone who reaches it can use it. Start the engine with `--api-key` (vLLM,
SGLang, llama-server, TGI; vLLM also reads `VLLM_API_KEY`) or an LM Studio API
token. Ollama takes no key, so put a key-checking proxy in front of it.

A provider added without a key serves keyless (**No key** in
**Routing → Routes** and the provider list) until it gets one, under **Keys**
or on a catalog route under its name. From then on, deleting or disabling the
key stops its routes, at once and after a restart; removing that catalog route
can make it keyless again.

Engine quirks:

- SGLang and Ollama listen only on `127.0.0.1` unless started with
  `--host 0.0.0.0` or `OLLAMA_HOST=0.0.0.0`, so a gateway in a container or on
  another machine can't reach them.
- Ollama reports no context length. Enter the CONTEXT value from `ollama ps`,
  not the model's maximum; past it, Ollama silently drops older messages.
- Ollama and LM Studio load a model on its first request, so a large one can
  fail its check. Send one request first, or use **Try again**.
- Ollama also lists embedding models, which fail the check: **Connect GPU
  server** serves chat models.
- TGI lists models without its key, so **Find models** works but **Connect**
  fails if you left the key out.

### Create a model

In **Admin → Routing → Create model**, route the model to a custom provider
for the server, from **Add provider** in **Routing → Providers** (key
optional) or **Connect GPU server**. It applies at once.

For aliases or other metadata, add a catalog entry
([Where your model registry lives](adding-models.md#where-your-model-registry-lives))
and run `make restart s=backend` when Admin shows **Restart required**:

```json
[
  {
    "id": "my-local-model",
    "name": "My Local Model",
    "provider": "sglang",
    "quantization": "unknown",
    "input_modalities": [
      "text"
    ],
    "output_modalities": [
      "text"
    ],
    "context_length": 65536,
    "max_output_length": 8192,
    "supports_tools": true,
    "supports_structured_output": true,
    "supported_params": [
      "temperature",
      "top_p",
      "max_tokens",
      "stop",
      "stream"
    ],
    "aliases": [
      "My-Local-Model"
    ],
    "pricing": {
      "prompt": "0",
      "completion": "0",
      "image": "0",
      "request": "0",
      "input_cache_reads": "0",
      "input_cache_writes": "0"
    },
    "route": [
      {
        "kind": "sglang",
        "weight": 1.0,
        "base_url": "http://host.docker.internal:8007",
        "provider_model_id": "my-local-model",
        "pricing": {
          "prompt": "0",
          "completion": "0"
        }
      }
    ]
  }
]
```

- `id`: what clients send as `model`. Keep it short and stable.
- `route[].kind`: the runtime you started (`vllm`, `sglang`, `ollama`, else
  `openai_compat`). All use `OpenAICompatAdapter`; the kind sets the dashboard
  label and provider profile.
- `base_url`: the server root, with or without `/v1`; the adapter appends
  `/chat/completions`.
- `provider_model_id`: the served name (`--served-model-name`, or the Ollama
  tag).
- `supported_params`, `supports_tools`, `supports_structured_output`: only what
  the runtime supports.
- `aliases`: no collision with another model's `id` or aliases.
- `required_role`: `admin` while you test. The example has none, so with no
  price and a local engine it's open to `free` accounts at once.

Every field is in the
[Configuration Reference](adding-models.md#configuration-reference).

### Naming a route in the dashboard

A route's dashboard label defaults to its `kind`. `api_logs.provider` records
it, and every provider view groups by it: Token Usage, Provider Performance,
Provider Observability, the provider disable switch and the provider registry.
Two `kind: vllm` boxes share a row unless you label them:

```json
{
  "route": [
    {
      "kind": "vllm",
      "weight": 1.0,
      "provider": "local-a",
      "provider_display_name": "Local box A",
      "base_url": "${LOCAL_A_URL}",
      "api_key": "${LOCAL_API_KEY}"
    },
    {
      "kind": "vllm",
      "weight": 1.0,
      "provider": "local-b",
      "provider_display_name": "Local box B",
      "base_url": "${LOCAL_B_URL}",
      "api_key": "${LOCAL_API_KEY}"
    }
  ]
}
```

They then show as `Local box A · local-a` and `Local box B · local-b`, with
separate metrics and enable switches. The
[`endpoint_id`](../glossary.md#routes-and-providers) (circuit breaker, latency
history, weight overrides), adapter and server don't change, and keys stay
pooled by kind, so one `LOCAL_API_KEY` serves both.

- A label is lowercase letters, digits, `-` or `_`, up to 64 characters, and
  not a built-in provider's name (`vllm`, `zai`, `openrouter`, …), which would
  merge its traffic into that provider's reporting and disable switch. Admin
  refuses such a catalog; if one is already stored, the model is skipped and
  logged as `Skipping invalid model entry in Admin model catalog: …`, and the
  others keep serving.
- `provider_display_name` alone renames a provider without splitting it.
- If a custom provider from Routing → Providers already uses the label, it
  keeps its keys and target and the gateway logs an error at startup; rename
  the label.
- Old rows keep the old label until they age out of `provider_hourly_stats`
  (30 days).

## Step 3: Add a remote fallback (optional)

Add a low-weight second route to answer what the local server fails. At
`0.01` it also takes about one request in a hundred first. Don't use `0`: such
a route is never used, not even as a fallback.

```json
{
  "route": [
    {
      "kind": "sglang",
      "weight": 1.0,
      "base_url": "http://host.docker.internal:8007",
      "provider_model_id": "my-local-model",
      "pricing": {
        "prompt": "0",
        "completion": "0"
      }
    },
    {
      "kind": "openrouter",
      "weight": 0.01,
      "base_url": "https://openrouter.ai/api/v1",
      "api_key": "${OPENROUTER_API_KEY}",
      "provider_model_id": "<upstream-model-slug>",
      "pricing": {
        "prompt": "0",
        "completion": "0"
      }
    }
  ]
}
```

`config/examples/models.openrouter.json` has a working local-first entry.

## Step 4: Verify through the gateway

This shows only that the route answers; correctness is the
[Checklist for a new model](adding-models.md#checklist-for-a-new-model)'s job.
While the model is admin-only, send every request, `/v1/models` included,
with an administrator's gateway key: other callers get `404` and don't see it.

`GET /v1/models` works without a key:

```bash
curl -s http://localhost:8080/v1/models | jq
```

`POST /v1/chat/completions` needs your gateway key, not the server's, unless
the backend runs with `USER_AUTH_ENABLED=false` (otherwise `401`):

```bash
export GATEWAY_API_KEY=<your gateway API key>

curl -s -X POST http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "my-local-model",
    "messages": [{"role": "user", "content": "Hello from the gateway"}],
    "max_tokens": 32
  }' | jq
```

Streaming:

```bash
curl -N -s -X POST http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "my-local-model",
    "messages": [{"role": "user", "content": "Stream one sentence"}],
    "stream": true,
    "max_tokens": 64
  }'
```

## A server on another machine

Keep it off the public internet and route to its private address. Inside a
gateway container, `localhost` is the container, not the model server.

```json
{
  "route": [
    {
      "kind": "openai_compat",
      "weight": 1.0,
      "base_url": "http://10.0.12.34:8000/v1",
      "deployment_type": "self_hosted",
      "provider_model_id": "your-served-model-name"
    }
  ]
}
```

`deployment_type: self_hosted` treats the remote address as your engine: no
provider-key concurrency limit, and a configured
[engine queue limit](routing.md#engine-queue-limit) applies to its streaming
requests. It doesn't turn on queue offload by itself. In **Admin → Routing**
you can set it when you create or repoint a route, or later:

- **Self-hosted engine** doesn't skip the base URL checks.
- Changing the base URL or provider resets it to **Auto** unless you choose
  again.
- A saved override that can't apply at process start leaves the route on its
  catalog target, marked **Override not applied**. It applies once an
  unresolved host resolves; otherwise (say, it fails the base URL checks) edit
  the route or reset its config.

Or tunnel the port to the gateway host, from the model host:

```bash
# Run this on the INTERNAL model host
ssh -N -R 8001:127.0.0.1:8000 <user>@<gateway-host>
```

Check it from the gateway host, then route to `http://127.0.0.1:8001/v1`:

```bash
curl http://127.0.0.1:8001/v1/models | jq
```

## Serving from an HPC cluster

Batch-scheduler nodes (Slurm, PBS, LSF) change with every allocation of a few
hours, usually can't be reached from the gateway, often can't reach a
registry, and cost money or queue priority while held. So the server binds the
node's loopback, an SSH reverse tunnel brings it to a fixed loopback port on
the gateway host, and the route points there: a new allocation needs only a
new tunnel.

```text
compute node (new hostname each allocation)        gateway host
┌──────────────────────────────┐                   ┌──────────────────────────┐
│ vLLM in a container          │  ssh -R           │ 127.0.0.1:8001           │
│ published on 127.0.0.1:8000  │ ────────────────► │   ▲                      │
└──────────────────────────────┘                   │   │ base_url             │
                                                   │ gateway                  │
                                                   └──────────────────────────┘
```

Flags, paths and ports below are placeholders; adapt them to your site.

### 1. Allocate a node

With Slurm:

```bash
salloc \
  --partition=<gpu-partition> \
  --gres=gpu:<count> \
  --cpus-per-task=<cpus> \
  --mem=<memory> \
  --time=<hh:mm:ss>
```

Note the job ID (to release it) and the node name (to log in, never for the
catalog: it changes every allocation).

```bash
squeue --me
ssh <allocated-node>
```

### 2. Make the container image available offline

Compute nodes often have no network. Pull a pinned image (an exact tag or
digest, not `:latest`) where there is network, save it to shared storage and
load it on the node. `docker save` and `docker load` take the same arguments.

```bash
# On a host with registry access
podman pull docker.io/vllm/vllm-openai:<version>
podman save --output /path/to/shared/vllm-openai-<version>.tar \
  docker.io/vllm/vllm-openai:<version>

# On the compute node
podman load --input /path/to/shared/vllm-openai-<version>.tar
podman images
```

### 3. Start the model server

```bash
podman run --rm \
  --name model-server \
  --device nvidia.com/gpu=all \
  --ipc=host \
  --publish 127.0.0.1:8000:8000 \
  --volume /path/to/model-weights:/models:Z \
  docker.io/vllm/vllm-openai:<version> \
  --model /models/<model-directory> \
  --served-model-name <served-model-name> \
  --host 0.0.0.0 \
  --port 8000 \
  --tensor-parallel-size <gpu-count> \
  --gpu-memory-utilization 0.95
```

- Keep `--publish 127.0.0.1:8000:8000`. A bare `-p 8000:8000` exposes the
  server, unauthenticated, to every machine on the cluster fabric.
- Keep `--host 0.0.0.0` inside the container, or the published port answers
  nothing.
- `--tensor-parallel-size` must equal the allocation's GPU count.
- `--ipc=host` gives vLLM's workers enough shared memory; where your site
  forbids it, set a large `--shm-size`.
- `--device nvidia.com/gpu=all` is Podman's CDI syntax; Docker uses
  `--gpus all`. `:Z` relabels the volume for SELinux; drop it where SELinux
  isn't enforced.
- `--served-model-name` becomes your `provider_model_id` (default: the
  `--model` path).

Check it on the node:

```bash
curl -s http://127.0.0.1:8000/v1/models
```

### 4. Tunnel it to the gateway host

From the compute node:

```bash
ssh -N \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  -o ServerAliveCountMax=3 \
  -R 127.0.0.1:8001:127.0.0.1:8000 \
  <user>@<gateway-host> &
echo $! > ~/model-tunnel.pid

# Confirm it is actually up: with ExitOnForwardFailure the ssh may already be
# gone, and the line above would have recorded a dead PID.
sleep 1 && kill -0 "$(cat ~/model-tunnel.pid)" && echo tunnel up
```

- Bind the remote end to `127.0.0.1`. `-R 0.0.0.0:8001:...` would publish an
  unauthenticated model server on every network of the gateway host, and needs
  `GatewayPorts yes` in its `sshd`, which is safer left off.
- A previous allocation's tunnel still on port 8001 makes this fail; clear it
  on the gateway host:

  ```bash
  # on the gateway host
  ss -lntp 'sport = :8001'      # or: lsof -nP -iTCP:8001 -sTCP:LISTEN
  kill <the sshd/ssh pid it names>
  ```
- `autossh`, a systemd user unit or a retry loop rides out network blips, but
  the tunnel always ends with the allocation.

Check from the gateway host, where the gateway resolves the address:

```bash
curl -s http://127.0.0.1:8001/v1/models
```

### 5. Register the route

Register the model as in [Step 2](#step-2-register-the-model), with Base URL
`http://127.0.0.1:8001/v1` and your `--served-model-name` as the model
(`provider_model_id` in the catalog).

### 6. Release everything when you are done

Otherwise the job burns walltime, the route hits a closed port, and a stale
listener breaks the next tunnel.

1. Disable the route in **Admin → Routing**, so traffic stops before the port
   closes.
2. On the compute node, close the tunnel and stop the server:

   ```bash
   kill "$(cat ~/model-tunnel.pid)" && rm ~/model-tunnel.pid
   podman stop model-server
   ```

3. Release the allocation: exit the `salloc` shell, or run
   `scancel <job-id>` on the login node.
4. On the gateway host, confirm the port is free; this should fail to connect:

   ```bash
   curl -s --max-time 5 http://127.0.0.1:8001/v1/models
   ```

### Showing the queue in the admin console

A host that starts jobs on demand returns `503` `model_queued` while a job
waits (batch requests wait instead), and `504` `upstream_timeout` when a
request outlasts the proxy's wait. Neither counts against the endpoint's
circuit, so one caller's long generations can't shut the model off for
everyone.

To show the queue, set the proxy's status address in
**Admin → Settings → Providers → Advanced settings**:

| Setting | Meaning |
|---|---|
| `MODEL_QUEUE_STATUS_URL` | The status address as the backend reaches it, for example `http://host.docker.internal:8010/status` |
| `MODEL_QUEUE_STATUS_API_KEY` | Bearer key for that address; empty sends `LOCAL_API_KEY` |

**Admin → Batches → Models** then lists the host's GPU jobs. For each proxy
model with a job or with batch requests waiting, it says whether the job waits
for a node and why, is starting or serves, since when, and when the scheduler
expects a waiting job to start; it also lists the nodes the host avoids after a
failed job. A gateway model whose batch requests wait for such a job shows
**Waiting for a GPU**, with where the job stands; see
[Models](batches.md#models). Routes whose `base_url` shares the
status address's scheme, host and port belong to the proxy. The gateway
follows no redirect, and an unreadable status shows as a failure on the page,
not in requests.

The status is JSON with times in epoch seconds. Each model needs only `model`
(the name the proxy serves) and `state` (`serving`, `loading`, `queued` or
`idle`); other fields are optional and unknown ones ignored:

```json
{
  "cluster": "Cluster A",
  "scheduler": "slurm",
  "refreshed_at": 1800000050,
  "models": [
    {
      "model": "meta-llama/Llama-3.1-8B-Instruct",
      "state": "queued",
      "last_request_at": 1800000000,
      "walltime_seconds": 3600,
      "avoided_nodes": ["node-7"],
      "jobs": [
        {
          "job_id": "1001",
          "state": "PENDING",
          "reason": "Priority",
          "partition": "gpu_requeue",
          "submitted_at": 1799993000,
          "expected_start_at": 1800002000
        }
      ]
    }
  ],
  "failed_nodes": [
    {"node": "node-7", "jobs": ["od-llama31-8b"], "avoided_until": 1800020600}
  ]
}
```

`refreshed_at` is when the proxy last read the scheduler's queue. A running
job has `nodes`, `started_at` and `ends_at`; `expected_start_at` is the
scheduler's estimate for a pending one.

## Server-specific settings

### Prioritizing decode on an sglang route

For an sglang server started with `--enable-priority-scheduling`, set
`priority_scheduling: true` on its route. The gateway then sends a `priority`
so huge prefills queue behind interactive traffic:

```json
{
  "route": [
    {
      "kind": "sglang",
      "weight": 1.0,
      "base_url": "${LOCAL_DEPLOYMENT_URL}",
      "api_keys": [
        "${LOCAL_API_KEY}"
      ],
      "priority_scheduling": true
    },
    {
      "kind": "openrouter",
      "weight": 0.01,
      "base_url": "https://openrouter.ai/api/v1",
      "api_key": "${OPENROUTER_API_KEY}"
    }
  ]
}
```

Tiers follow the estimated *uncached* prefill: interactive 20, large 15,
elephant 0. A client's own `priority` is dropped. `/v1/chat/completions` and
`/v1/messages` set it; models on `router: routewise` don't. Set it only for
servers started with the flag: strict remote providers may reject the field.

### Recording a prefix-cache miss on an sglang route

sglang with `--enable-cache-report` reports a cache miss as
`"prompt_tokens_details": null`, not `{"cached_tokens": 0}`. The gateway stores
that as `NULL` in `api_logs.cache_read_tokens`, like a provider that can't
report, so measured misses drop out of hit rates. To store `0` instead:

```json
{
  "route": [
    {
      "kind": "sglang",
      "weight": 1.0,
      "base_url": "${LOCAL_DEPLOYMENT_URL}",
      "api_keys": [
        "${LOCAL_API_KEY}"
      ],
      "null_cache_details_means_miss": true
    }
  ]
}
```

**Verify before setting it.** sglang without `--enable-cache-report`, and vLLM
without `--enable-prompt-tokens-details`, send that null on every request, hit
or miss ([vllm-project/vllm#44377](https://github.com/vllm-project/vllm/issues/44377)),
so the flag would record every request as a miss. Send the same fresh, long
prompt twice:

```bash
curl -s "$BASE_URL/chat/completions" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{"model":"'"$MODEL"'","messages":[{"role":"user","content":"<a long, freshly generated prompt>"}],"max_tokens":1}' | jq .usage
```

The route qualifies only if the first call returns `null` and the second
`{"cached_tokens": N}` with `N > 0`. The flag is route-only and must be a real
boolean; a quoted `"false"` is a configuration error.

### Media URLs on a self-hosted route

vLLM and SGLang fetch image, video and audio URLs from their own machine,
which would let callers make your server read addresses on its network. So on
a self-hosted route the gateway fetches them and sends the engine a `data:`
URL. On `/v1/messages`, an Anthropic image with a URL source is sent as
base64, and a document with a URL source gets `400`.

A route counts as self-hosted with `deployment_type: self_hosted`, or, with
`deployment_type` omitted in the catalog, if its host is loopback or the Docker
host, its provider is `vllm` or `sglang`, or its host isn't public (a LAN or
cluster address, or a name that resolves to one or not at all). Declare
`self_hosted` for an engine on a public address under another label;
`provider_api` turns it off for a proxy to a provider.

The gateway fetches only `http` and `https` URLs on public addresses, up to
20 MiB per file and 32 MiB per request, within 30 seconds, from servers that
accept within 10 seconds and send something at least every 10 seconds. A file
counts toward the 32 MiB each time the request names it.
Anything else, or a fetch that would push in-flight media past 320 MiB in
total, 32 MiB for one caller or 160 MiB across requests without a caller
identity, gets a `400` identifying the message and part; the client can send
`data:` URLs or retry. Fetching needs outbound internet and uses no HTTP
proxy. `data:` URLs pass through, and provider routes forward URLs unchanged.

## Troubleshooting

**Model missing from `/v1/models`.** See
[Troubleshooting](adding-models.md#troubleshooting) for the startup log lines.

**Gateway can't reach the server.** Use `host.docker.internal` from Docker,
make the server listen on `0.0.0.0`, and test with `curl <base_url>/v1/models`
from the backend's environment.

**Requests fail after registration.** `provider_model_id` doesn't match the
served name, or `supported_params`, `supports_tools` or
`supports_structured_output` claim something the runtime doesn't support.
