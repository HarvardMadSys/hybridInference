# Adding a New Local Model

Follow this guide when you run your own model server and want the gateway to
route to it. Any OpenAI-compatible server works: vLLM, SGLang, Ollama or your
own `/v1/chat/completions` service. You'll start the server, register it,
optionally add a remote fallback, and check it through the gateway. Later
sections cover a server on another machine or on an HPC cluster.

The gateway sends chat requests to `/v1/chat/completions`. For a model with
`model_type: embedding`, it sends embedding requests to `/v1/embeddings`. For
hosted providers, see [Adding a New Model](adding-models.md).

## Step 1: Start the local model server

Start your model server. The catalog example later in this guide registers it
as `kind: sglang`, so here is SGLang:

```bash
python -m sglang.launch_server \
  --model-path <hf-org>/<hf-model> \
  --host 0.0.0.0 \
  --port 8007 \
  --served-model-name my-local-model
```

For vLLM, run
`vllm serve <hf-org>/<hf-model> --port 8007 --served-model-name my-local-model`.
All local kinds use `OpenAICompatAdapter`. The `kind` sets the dashboard label
and the provider profile, so pick the one that matches the runtime you
started. If you register through **Connect GPU server** instead, the server
becomes a custom provider under the slug you give it.

These commands start the server with its defaults. Before you serve users,
start it with:

- the model's full context window, if the KV cache can hold it;
- the reasoning parser and the tool-call parser the model card names.

Then test its output, as the
[Checklist for a new model](adding-models.md#checklist-for-a-new-model)
describes.

Check the server before you register it. Local servers usually need no API
key:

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

Which address the gateway uses depends on where the gateway runs:

- A gateway in Docker reaches the host at `http://host.docker.internal:<port>`.
- A gateway running directly on the host uses `http://localhost:<port>`.
- For a server on another machine, see
  [A server on another machine](#a-server-on-another-machine).

## Step 2: Register the model

You have two ways to register, and both apply at once, with no restart:

- **Connect GPU server** adds the server and the models you choose from it in
  one step.
- **Create model** adds one model with a route to the server. The model catalog
  holds whatever the dashboard doesn't set.

### Connect a GPU server

In **Admin → Routing → Providers**, choose **Connect GPU server**:

1. Enter a **Server name**, the server's **Base URL**, and the **API key** it
   was started with, if any. The **Slug** is the server's provider name in
   every provider view; it's made from the name unless you edit it.
   **Find models** asks the server for its model list without saving anything.
2. Choose the models to serve. Each one gets a **Gateway model ID**, the name
   clients send as `model`. Unless you change it, that's the last part of the
   name the server serves it under, in lower case: `Qwen/Qwen3-8B` becomes
   `qwen3-8b`, and `llama3.1:8b` becomes `llama3.1-8b`. Set its
   **Context length** (vLLM, SGLang and llama-server report it) and
   **Max output**, and tick **Tool calls** and **Image input** if it supports
   them. Every new model gets the **Prompt** and **Completion** prices you set,
   per million tokens (0 unless you change them).
3. Choose **Connect**. The gateway first checks the first chosen model with the
   server, saving nothing and asking for no confirmation, so a server that's
   down or refuses the key fails before anything is saved. Then it adds the
   server as a custom provider, which you confirm with a code, your password or
   a new single sign-on, and saves each model after one short check.

The Base URL is the server's OpenAI-compatible API, ending in `/v1`. It starts
with `http://` or `https://` (a plain-HTTP engine needs `http://`). You
connect each server once: a slug or Base URL that a provider already uses is
refused. To add more of its models later, use **Routing → Routes**.

The Base URL also has to pass the same checks as any route's:

- It can't contain a `?` or `#`, even with nothing after it.
- A cloud metadata address is refused, and so is a private or loopback one
  (`host.docker.internal` too) when the deployment sets
  `ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0`.

The gateway must be able to reach the server; for one on another network, see
[A server on another machine](#a-server-on-another-machine).

Watch the gateway model ID. If it already exists, you add a route to that
model instead of a new model, and that model's users are then served by this
server alongside its other routes. That's why a model whose suggested ID
already exists is never chosen for you. If you go **Back** and choose
**Find models** again, your choices are kept as long as the Base URL still
names the same server; another server's models start afresh.

The last step lists each model saved, and each one not saved with the reason.
A model that fails doesn't undo the rest: the server and the other models
stay. **Try again** repeats a model's save, which helps when the server is
still loading that model. It isn't offered for a model whose ID was taken by an
alias or by a model created meanwhile, or for one whose save asks for its own
confirmation.

Your confirmation covers one change, adding the provider:

- If you confirm with single sign-on, the dialog first asks you to sign in, and
  **Connect** stays unavailable until that sign-in is confirmed. One sign-in
  confirms one change within five minutes.
- A code or your password also confirms only that change; the dialog doesn't
  reuse it for a model.

So however you confirm, a model whose save asks for its own confirmation is
listed as not saved, with the gateway's reason. That's the case for a model
whose ID is reserved for an application, or whose route would send the
provider's keys to a new address. Add such a model in **Routing → Routes**,
which asks for that confirmation.

Each route is a self-hosted engine (`deployment_type: self_hosted`) with weight
1 and no concurrency limit; you can edit it in **Routing → Routes** like any
other. A new model is open to administrators only: try it, then open it to
users in **Routing → Models**.

Without an API key, the gateway sends the server no `Authorization` header, and
anyone who can reach the server can use it. Unless only the gateway can reach
it, start the engine with a key: `--api-key` for vLLM, SGLang, llama-server and
TGI (vLLM also reads `VLLM_API_KEY`), or an API token made in LM Studio. Ollama
takes no key, so put a proxy that checks one in front of it.

A provider added without a key serves without one only until it gets a key; the
gateway records that choice when it adds the provider. After that:

- A key added later under **Keys** is sent from then on, and the provider then
  needs a key like any other. Deleting or disabling its keys stops its routes,
  at once and after a restart.
- A key from a catalog route under the provider's name also counts as the
  provider's key, but only while that route is in the catalog. Disabling that
  key stops the provider's routes, and removing the route can let a provider
  added without a key serve without one again.

While it serves without a key, **Routing → Routes** shows **No key** for its
routes, and the provider list shows **No key** for the provider.

A few engines need more care:

- SGLang and Ollama listen only on `127.0.0.1` unless started with
  `--host 0.0.0.0` or `OLLAMA_HOST=0.0.0.0`. Until then, a gateway in a
  container or on another machine can't reach them.
- Ollama reports no context length. Enter the one it runs the model with, from
  the CONTEXT column of `ollama ps`, not the model's maximum: past it, Ollama
  silently drops older messages.
- Ollama and LM Studio load a model on its first request, so a large one can
  fail its check. Send it one request first, or use **Try again**.
- Ollama lists every model it has pulled, embedding models included. An
  embedding model fails its check, because **Connect GPU server** serves chat
  models.
- TGI lists its models without a key even when started with one, so
  **Find models** works without the key, but the check at **Connect** then
  fails.

### Create a model

Create the model in **Admin → Routing → Create model** with a route to the
server; it applies at once. Route it to a custom provider for the server. You
can add one in **Routing → Providers** with **Add provider** (its API key is
optional), or use the one **Connect GPU server** added.

For aliases or other metadata, add an entry to the `models` list of the model
catalog (see
[Where your model registry lives](adding-models.md#where-your-model-registry-lives)).
Run `make restart s=backend` when Admin marks it **Restart required**:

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

For a local server, check these fields:

- `id`: the name clients send as `model`. Keep it short and stable.
- `route[].kind`: `vllm`, `sglang`, `ollama` or `openai_compat`.
- `base_url`: the server root, with or without `/v1`; the adapter appends
  `/chat/completions`.
- `provider_model_id`: the name the runtime serves (`--served-model-name`, the
  Ollama tag).
- `supported_params`, `supports_tools`, `supports_structured_output`: only what
  the runtime supports.
- `aliases`: must not collide with another model's `id` or aliases.
- `required_role`: `admin` while you test. The entry above has none, so with
  no price and a local engine it's open to `free` accounts at once.

The [Configuration Reference](adding-models.md#configuration-reference) lists
every field.

### Naming a route in the dashboard

A route's dashboard label defaults to its `kind`, and `api_logs.provider`
records that label. Every provider-scoped admin view groups on it: Token Usage,
Provider Performance, Provider Observability, the provider disable switch and
the provider registry. So two boxes both served as `kind: vllm` share one row.
To tell them apart, give each route its own label, and optionally a display
name:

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

The dashboard then shows `Local box A · local-a` and `Local box B · local-b`
as separate providers, each with its own metrics and enable switch. Only the
label changes. The adapter, the server and the
[`endpoint_id`](../glossary.md#routes-and-providers) (with its circuit breaker,
latency history and weight overrides) stay the same. API keys stay pooled under
the kind, so one `LOCAL_API_KEY` serves both boxes.

- A label is lowercase letters, digits, `-` or `_`, at most 64 characters. It
  can't reuse a built-in provider's name (`vllm`, `zai`, `openrouter`, …),
  because that would merge its traffic into that provider's reporting and
  disable switch. Admin refuses such a catalog. A stored one registers no
  catalog model, and the backend logs
  `The model catalog (MODEL_CATALOG in Admin > Routing > Models) was not registered: …`.
- `provider_display_name` alone renames a provider without splitting it.
- If a custom provider created in Routing → Providers already uses the label,
  it keeps its keys and target, and the backend logs the clash as an error at
  startup. Rename the label.
- Rows already written keep their old label until they age out of
  `provider_hourly_stats` after 30 days, so charts show both labels for a while.

## Step 3: Add a remote fallback (optional)

So that requests the local server fails still get an answer, add a second
route with a small weight. With `0.01`, the fallback takes about one request in
a hundred first, plus every request that fails on the local server. Don't use
weight `0`: a route with weight `0` is never used, not even as a fallback.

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

`config/examples/models.openrouter.json` has a working local-first entry
built this way.

## Step 4: Verify through the gateway

These requests show that the route answers. Whether its answers are right, and
whether the declared limits and capabilities hold, is what the
[Checklist for a new model](adding-models.md#checklist-for-a-new-model)
covers.

While the model is admin-only, send every request below with an
administrator's gateway API key, the `/v1/models` request included. Other
callers get `404` for the model, and their `/v1/models` leaves it out.

`GET /v1/models` answers without a key:

```bash
curl -s http://localhost:8080/v1/models | jq
```

`POST /v1/chat/completions` returns `401` without a gateway API key, unless the
backend runs with `USER_AUTH_ENABLED=false`. Use the key your gateway issued,
not the local server's:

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

Test streaming:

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

If your model server runs on another machine, keep it off the public internet
and point the route at its private address:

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

`deployment_type: self_hosted` marks the route as an engine you operate, even
though its address is remote. It skips the provider-key concurrency limit and
lets a configured [engine queue limit](routing.md#engine-queue-limit) apply to
its streaming requests. It doesn't turn on queue offload by itself.

Remember that inside a gateway container, `localhost` is the container, not the
model server.

In **Admin → Routing** you can set the deployment type when you create or
repoint a route, or change it later. Keep in mind:

- **Self-hosted engine** doesn't skip the base URL checks.
- Changing the base URL or provider resets it to **Auto** unless you choose
  again.
- If a saved override can't be applied when a process starts, the route serves
  its catalog target and shows **Override not applied**, and the override
  stays saved. If its host just doesn't resolve yet, the override is applied
  once it does. For any other cause, such as a target that no longer passes the
  base URL checks, edit the route or reset its config.

You can also forward the port to the gateway host with an SSH reverse tunnel,
run on the model host:

```bash
# Run this on the INTERNAL model host
ssh -N -R 8001:127.0.0.1:8000 <user>@<gateway-host>
```

The route then targets `http://127.0.0.1:8001/v1`. Check it from the gateway
host first:

```bash
curl http://127.0.0.1:8001/v1/models | jq
```

## Serving from an HPC cluster

On a cluster behind a batch scheduler (Slurm, PBS, LSF), each allocation gives
you a different compute node for a few hours. Three things shape the setup:

- The node is usually unreachable from the gateway.
- The node often can't reach a container registry.
- The allocation costs money or queue priority while you hold it.

So the server binds the node's loopback, an SSH reverse tunnel carries it to a
fixed loopback port on the gateway host, and the route names that port. A new
allocation needs only a new tunnel, never a catalog change.

```text
compute node (new hostname each allocation)        gateway host
┌──────────────────────────────┐                   ┌──────────────────────────┐
│ vLLM in a container          │  ssh -R           │ 127.0.0.1:8001           │
│ published on 127.0.0.1:8000  │ ────────────────► │   ▲                      │
└──────────────────────────────┘                   │   │ base_url             │
                                                   │ gateway                  │
                                                   └──────────────────────────┘
```

Every scheduler flag, path and port below is a placeholder, because
partitions, GPU resource names, walltime limits and the container runtime
differ per site.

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

Note the job ID (you'll need it to release the allocation) and the node name
(to log in). The node name changes with every allocation, so never put it in
the catalog.

```bash
squeue --me
ssh <allocated-node>
```

### 2. Make the container image available offline

Compute nodes often have no outbound network. Pull the image where there is
network, save it to shared storage, and load it on the node. Pin an exact tag
or digest, not `:latest`, so every load gets the same image:

```bash
# On a host with registry access
podman pull docker.io/vllm/vllm-openai:<version>
podman save --output /path/to/shared/vllm-openai-<version>.tar \
  docker.io/vllm/vllm-openai:<version>

# On the compute node
podman load --input /path/to/shared/vllm-openai-<version>.tar
podman images
```

`docker save` and `docker load` take the same arguments.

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

- `--publish 127.0.0.1:8000:8000` keeps the server off the cluster network. A
  bare `-p 8000:8000` exposes it, unauthenticated, to every machine on the
  fabric.
- `--host 0.0.0.0` is the container's interface. If you bound `127.0.0.1`
  inside the container, the published port would answer nothing.
- `--tensor-parallel-size` must equal the number of GPUs in the allocation.
- `--ipc=host` gives vLLM's workers enough shared memory. Where your site
  forbids it, set a large `--shm-size` instead.
- `--device nvidia.com/gpu=all` is Podman's CDI syntax; Docker uses
  `--gpus all`. `:Z` relabels the volume for SELinux; drop it where SELinux is
  not enforced.
- `--served-model-name` becomes your `provider_model_id`. Without it, the model
  is named after its `--model` path.

Check it on the node:

```bash
curl -s http://127.0.0.1:8000/v1/models
```

### 4. Tunnel it to the gateway host

From the compute node, open the tunnel and record its PID:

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
  unauthenticated model server on every network of the gateway host. It would
  also need `GatewayPorts yes` in that host's `sshd`, which is safer left off.
- With `ExitOnForwardFailure=yes`, the tunnel fails if a previous allocation's
  tunnel still holds port 8001. That process runs on the gateway host, so
  clear it there:

  ```bash
  # on the gateway host
  ss -lntp 'sport = :8001'      # or: lsof -nP -iTCP:8001 -sTCP:LISTEN
  kill <the sshd/ssh pid it names>
  ```
- The tunnel ends with the allocation. `autossh`, a systemd user unit or a
  retry loop rides out network blips, but nothing survives the job ending.

Then check from the gateway host, because that's where the gateway resolves
the address:

```bash
curl -s http://127.0.0.1:8001/v1/models
```

### 5. Register the route

Register the model as in [Step 2](#step-2-register-the-model), with
`http://127.0.0.1:8001/v1` as the Base URL and your `--served-model-name` as
the model to serve (`provider_model_id` in the catalog).

### 6. Release everything when you are done

If you don't, the job keeps burning walltime, the route points at a closed
port, and a stale listener on the gateway host breaks the next tunnel.

1. Disable the route in **Admin → Routing**, so traffic stops before the port
   closes.
2. On the compute node, close the tunnel and stop the server:

   ```bash
   kill "$(cat ~/model-tunnel.pid)" && rm ~/model-tunnel.pid
   podman stop model-server
   ```

3. Release the allocation: exit the `salloc` shell, or from the login node run
   `scancel <job-id>`.
4. From the gateway host, confirm the port is free. This should now fail to
   connect:

   ```bash
   curl -s --max-time 5 http://127.0.0.1:8001/v1/models
   ```

### Showing the queue in the admin console

Some hosts start a model's job only when the model is requested. While the job
waits, such a host answers `503` with error code `model_queued`. Interactive
callers get that answer, and batch requests wait; neither counts against the
endpoint's circuit.

A request that runs longer than the proxy waits for one answer gets `504` with
`upstream_timeout`. The caller sees it, but it doesn't count against the
circuit either, so one caller's long generations can't shut the model off for
everyone.

To see the queue, have the proxy publish its status, and give the gateway the
address in **Admin → Settings → Providers → Advanced settings**:

| Setting | Meaning |
|---|---|
| `MODEL_QUEUE_STATUS_URL` | The status address as the backend reaches it, for example `http://host.docker.internal:8010/status` |
| `MODEL_QUEUE_STATUS_API_KEY` | Bearer key for that address; empty sends `LOCAL_API_KEY` |

**Admin → Batches → Model queue** then lists each model the proxy serves, with
its state and jobs, the gateway models routed to it and the batch requests
waiting for them. A route belongs to the proxy when its `base_url` has the
same scheme, host and port as the status address. The gateway follows no
redirect from the address. If it can't read the status, it reports the failure
on the page instead of failing requests.

The status is a JSON object with times in epoch seconds. Each model needs only
`model` (the name the proxy serves it under) and `state` (`serving`, `loading`,
`queued` or `idle`). Other fields are optional, and unknown ones are ignored:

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
job's `nodes`, `started_at` and `ends_at` describe it, and `expected_start_at`
is the scheduler's estimate for a pending job.

## Server-specific settings

### Prioritizing decode on an sglang route

If an sglang server was started with `--enable-priority-scheduling`, set
`priority_scheduling: true` on its route. The gateway then gives each request a
`priority`, so a huge prefill is scheduled behind interactive traffic:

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

The priority comes from the estimated *uncached* prefill: the prompt size minus
the prefix this endpoint probably has cached. The tiers are interactive 20,
large 15 and elephant 0, and a client's own `priority` field is dropped. Both
`/v1/chat/completions` and `/v1/messages` set it.

The flag does nothing for models on `router: routewise`, which keep the
upstream default. Set it only for servers started with the flag: a remote
provider that validates its request body strictly may reject the field.

### Recording a prefix-cache miss on an sglang route

sglang with `--enable-cache-report` answers a prefix-cache miss with
`"prompt_tokens_details": null` instead of `{"cached_tokens": 0}`. The gateway
stores that null as `NULL` in `api_logs.cache_read_tokens`, as it does for a
provider that can't report, so measured misses drop out of hit-rate
calculations. To fix that, declare on the route that the server reports, and
the null is stored as `0`:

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
without `--enable-prompt-tokens-details`, send the same null on every request,
hit or miss ([vllm-project/vllm#44377](https://github.com/vllm-project/vllm/issues/44377)).
On those servers the flag would record every request as a miss. To check, send
the same fresh, long prompt twice:

```bash
curl -s "$BASE_URL/chat/completions" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{"model":"'"$MODEL"'","messages":[{"role":"user","content":"<a long, freshly generated prompt>"}],"max_tokens":1}' | jq .usage
```

The route qualifies only if the first call returns `null` and the second
`{"cached_tokens": N}` with `N > 0`. The flag is allowed only on a route, and
only as a real boolean: a quoted `"false"` is a configuration error.

### Media URLs on a self-hosted route

vLLM and SGLang download any image, video or audio URL in a request from the
machine they run on. Left alone, that would let a caller make your server read
addresses on its own network. So on a self-hosted route, the gateway fetches
those URLs itself and sends the engine a `data:` URL. This covers
`/v1/messages` too: on such a route an Anthropic image with a URL source is
sent as base64, and a document with a URL source gets a `400`.

A route counts as self-hosted here when it says `deployment_type: self_hosted`.
When `deployment_type` is omitted in the model catalog, it also counts as
self-hosted when:

- its host is a loopback or Docker-host address;
- its provider is `vllm` or `sglang`; or
- its host isn't a public address: a LAN or cluster address, or a name that
  resolves to one or doesn't resolve.

Declare `self_hosted` for an engine on a public address under any other
provider label. `provider_api` turns this off for a proxy that forwards to a
provider.

The gateway fetches only `http` and `https` URLs on public addresses, within
these limits:

- up to 20 MiB per file and 32 MiB per request, within 30 seconds;
- from a server that accepts the connection within 10 seconds and sends
  something at least every 10 seconds.

Anything else gets a `400` that names the message and part. The fetch needs
outbound internet access and doesn't use an HTTP proxy. `data:` URLs pass
through, and provider routes forward URLs unchanged.

A fetch also gets a `400` when it would take the media that fetches hold past
320 MiB for all requests together, or past 32 MiB for one caller's (160 MiB for
all requests that carry no caller identity together). The client can then send
`data:` URLs or try again.

## Troubleshooting

**Model missing from `/v1/models`.** See
[Troubleshooting](adding-models.md#troubleshooting) for the startup log lines
to check.

**Gateway cannot reach the server.**

- From Docker, use `host.docker.internal`, not `localhost`.
- A server reached from a container must listen on `0.0.0.0`, not only
  `127.0.0.1`.
- Run `curl <base_url>/v1/models` from the same environment as the backend.

**Requests fail after registration.**

- `provider_model_id` must match the name the runtime serves.
- Drop parameters the runtime rejects from `supported_params`.
- Set `supports_tools` and `supports_structured_output` only if the runtime
  supports them.
