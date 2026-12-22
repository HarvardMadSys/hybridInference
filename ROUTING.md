# Hybrid Routing: RouteWise and Nimbus

The [Quickstart](README.md#quickstart) uses the default `fixed` router to
split traffic by weight. You can use RouteWise and Nimbus independently
or let RouteWise select a cloud provider when Nimbus declines a request.

- [Start RouteWise](#start-routewise): pick a provider for each request by
  price and measured latency. The demo runs on your machine in a minute, with
  no account, database or key.
- [Enable Nimbus](#enable-nimbus): let an admission process for your engine
  decide which requests it serves, and send the rest to the cloud.

The [routing guide](docs/operator/routing.md) is the full reference for both.

## Start RouteWise

`router: routewise` solves a small cost-budgeted linear program for each
request, over every provider that can serve the model, using their prices and
the time-to-first-token it has measured from each. It samples that solution to
pick a provider, and can send a hedged backup when the primary looks unlikely
to meet the latency target. One knob, `budget_alpha`, ranges from "never spend
more than the cheapest provider" to "spend up to the most expensive one if it
buys latency".

The algorithm is the MIT-licensed
[`llm-routewise`](https://github.com/HarvardMadSys/RouteWise) library
([documentation](https://harvardmadsys.github.io/RouteWise/)), from our
[EuroSys '27 paper](README.md#citation). It does no network I/O and reads no
credentials, so any application can use it. This repository adds adapters,
credentials, dispatch, health tracking, hedged execution and accounting.

### Try it

Two copies of the example's fake provider play two providers of one model.
Premium answers at once and costs more; budget is cheap and starts 400 ms
later. You need [Python and uv](docs/operator/installation.md#development-checkout-no-docker),
but no account or database. From the repository root:

```bash
uv sync

F=distributions/example/fixtures/fake-openai-provider/server.py
uv run python $F --port 18351 --response-text ROUTED_TO_PREMIUM &
uv run python $F --port 18352 --response-text ROUTED_TO_BUDGET --ttft-delay-ms 400 &

PYTHONPATH=apps/backend \
  MODEL_CATALOG="$(cat config/examples/models.routewise.json)" \
  ROUTING_POLICY="$(cat config/examples/routing.minimal.json)" \
  DB_ENABLED=false USER_AUTH_ENABLED=false \
  uv run uvicorn serving.servers.app:app --no-proxy-headers --port 8080
```

After about ten seconds, once both endpoints are measured, ask from another
terminal. The reply names the provider RouteWise picked:

```bash
curl localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "routewise-demo", "messages": [{"role": "user", "content": "hi"}]}'
```

The example sets `budget_alpha: 0.0`, so every reply is `ROUTED_TO_BUDGET`.
Set it to `1.0` in `config/examples/models.routewise.json`, restart, and wait
another ten seconds, because the restart discards the measurements. Every reply
then becomes `ROUTED_TO_PREMIUM`: the wider budget buys the 400 ms. Stop the
fake providers when you're done (they hold ports 18351 and 18352):

```bash
pkill -f fake-openai-provider/server.py
```

### Use it for a real model

Set `"router": "routewise"` on a model in **Admin → Routing → Models** and
restart the backend. Give each route its `pricing:`, and its `provider_type`
when it is a `quota` or `concurrency` resource rather than `on_demand`. Keep in
mind:

- Until it has measurements, RouteWise sends everything to the cheapest route.
  Turn on its latency prober (`routewise_probe_enabled: true`, off by default)
  for a new deployment, as the example does.
- Weights don't split traffic: every route with a weight above `0` is a full
  candidate, so a 1% canary becomes a peer. Set a weight to `0` to leave a
  route out; the console won't switch a model with such a canary to
  `routewise`.
- `/admin/routewise/model-settings` changes a running model's settings, such
  as `budget_alpha`, without a restart.

Every option is listed in
[`config/examples/routewise-options.md`](config/examples/routewise-options.md),
and the [routing guide](docs/operator/routing.md#routewise) explains them.

## Enable Nimbus

With `router: nimbus`, the gateway requests a lease over a Unix socket.
If Nimbus admits the request, the gateway streams directly from SGLang.
A decline sends the request to the model's cloud routes.

For live changes, open **Admin → Routing → Routes**, select a model with a
working cloud route and choose **Nimbus** under **Routing policy**. Add a
local engine, enter the cloud timing estimates and save the policy. See
[Managing Nimbus in Admin](docs/operator/routing.md#managing-nimbus-in-admin)
for managed processes and external sockets. The steps below cover a static
catalog configuration.

### 1. Start Nimbus on the gateway host

The example below uses an **external socket**. To run Nimbus yourself,
install `llm-nimbus[server]==0.3.0` in the server environment. Use the
profile for your SGLang engine and a socket directory the gateway can access.

```sh
python -m llm_nimbus.server --engine sglang \
  --engine-url http://127.0.0.1:30000 --profile /path/to/profile.json \
  --lease-socket /run/nimbus/lease.sock
```

All workers serving the same engine must share one Nimbus process, including
during rolling updates. SGLang can run remotely. The
[routing guide](docs/operator/routing.md#nimbus-admission) covers cache
events, the Nimbus management endpoint and changes to `--policy` in 0.3.0.

### 2. Give the model `router: nimbus`

In **Admin → Routing → Models**, configure the SGLang route and a cloud
route for the same model. Store the cloud key as a
[secret setting](docs/operator/configuration.md).

**Upgrading from the HTTP proxy?** The gateway now requires leases. In one
catalog edit, replace the proxy `base_url` with SGLang's `/v1` URL and set
`admission_lease_socket` to the matching Nimbus socket path. There is no
automatic migration.

```json
{
  "models": [
    {
      "id": "<model-id>",
      "provider": "sglang",
      "router": "nimbus",
      "router_params": {
        "cloud_ttft": {"fixed_ms": 800, "per_input_token_ms": 0.04}
      },
      "route": [
        {
          "kind": "sglang",
          "base_url": "http://127.0.0.1:30000/v1",
          "deployment_type": "self_hosted",
          "admission": "nimbus",
          "admission_lease_socket": "/run/nimbus/lease.sock"
        },
        {
          "kind": "openai_compat",
          "base_url": "https://api.your-provider.example/v1",
          "api_key": "${YOUR_PROVIDER_API_KEY}",
          "deployment_type": "provider_api"
        }
      ]
    }
  ]
}
```

[Nimbus](https://github.com/HarvardMadSys/Nimbus) estimates local latency
from a timing profile of your engine. The MIT-licensed
[`llm-nimbus` package](https://pypi.org/project/llm-nimbus/) includes a
Python library and a standalone server. See the
[calibration guide](https://harvardmadsys.github.io/Nimbus/guide/sglang/)
to build a profile for SGLang and the [paper](https://arxiv.org/abs/2612.26123)
for the scheduling algorithm.

The process derives each request's cutoff from `cloud_ttft` (required).
For an uncached prompt, the estimated cloud first-token time is `fixed_ms`
plus `per_input_token_ms` for each prompt token. The optional
`cloud_max_input_tokens` keeps longer prompts off the cloud routes. If the
process declines one anyway, the request gets a 503.

The model editor's **Remote router** setting controls `router_params.routewise`.

- **Fixed** is the default. Omit the key as above or set it to `null`.
  `FixedCloudBackend` uses the shared `FixedRouter` to split traffic by
  weight among `on_demand` cloud routes. It creates no RouteWise instance.
- To enable **RouteWise**, set the key to `{}` for defaults or supply settings
  such as `{"budget_alpha": 0.4}`. `RouteWiseCloudBackend` also supports `quota`
  and `concurrency` cloud routes, hedging, probes and RouteWise settings in Admin.

### 3. Restart the backend

Catalog changes apply after a backend restart. Check the model before restarting.

- Configure at least one route with `admission: "nimbus"` and one cloud route.
- Each admission route must serve text-only chat with `provider_type: on_demand`,
  `deployment_type: self_hosted`, `kind: sglang` or `kind: openai_compat`,
  and an absolute path in `admission_lease_socket`.
- All other routes must be cloud routes with addresses distinct from the
  admission routes.

Some requests skip the engine and go straight to the cloud routes: a
`tool_choice` that forces a call, `parallel_tool_calls: false`, the legacy
`functions` and `function_call` fields, and a `response_format` other than text
that the route doesn't take. JSON formats, structured output and
`/v1/messages` are covered in the
[routing guide](docs/operator/routing.md#nimbus-admission), and the design is
in the
[Nimbus admission design record](docs/agents/specs/2026-11-26-nimbus-admission-design.zh.md).
