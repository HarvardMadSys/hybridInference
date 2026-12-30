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

With `router: nimbus`, the gateway asks an admission process beside your SGLang
engine for a lease on each request. If Nimbus grants it, the gateway streams
directly from SGLang; if it declines, the request goes to the model's cloud
routes. [Nimbus](https://github.com/HarvardMadSys/Nimbus) decides from a timing
profile of your engine: see the
[calibration guide](https://harvardmadsys.github.io/Nimbus/guide/sglang/) to
build one and the [paper](https://arxiv.org/abs/2612.26123) for the algorithm.

There are two ways to run it:

- **From the console, without a restart:** follow
  [Managing Nimbus in Admin](docs/operator/routing.md#managing-nimbus-in-admin).
- **Your own process:** install the MIT-licensed
  [`llm-nimbus[server]>=0.4.0,<0.5`](https://pypi.org/project/llm-nimbus/) on the
  gateway host, and start it with your engine's profile and a socket directory
  the gateway can access:

  ```sh
  python -m llm_nimbus.server --engine sglang \
    --engine-url http://127.0.0.1:30000 --profile /path/to/profile.json \
    --lease-socket /run/nimbus/lease.sock
  ```

  Then add the model's routes as
  [Nimbus admission](docs/operator/routing.md#nimbus-admission) shows, and
  restart the backend.

That page also covers the route requirements, the choice of a Fixed or
RouteWise cloud pool, requests that skip the engine, and upgrading from the
HTTP proxy.
