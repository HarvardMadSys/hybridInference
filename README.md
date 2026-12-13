<p align="center">
  <a href="https://seas.harvard.edu/"><img src=".github/images/harvard-seas.svg" width="343" height="114" alt="Harvard John A. Paulson School of Engineering and Applied Sciences" /></a>
</p>

<h1 align="center">HybridInference</h1>

<p align="center">
  <b>One gateway for your own GPUs and every model API, routed for cost and latency.</b>
</p>

<p align="center">
<a href="https://demo.hybridinference.org/"><b>Live Demo</b></a> |
<a href="https://doc.hybridinference.org/"><b>Documentation</b></a> |
<a href="#citation"><b>Paper (EuroSys '27)</b></a> |
<a href="https://join.slack.com/t/hybridinference/shared_invite/zt-4a6csrbu8-JgrTHo_CgcK6G0FnejGwfw"><b>Join Slack</b></a>
</p>

HybridInference is an open-source, self-hosted LLM gateway for labs, companies
and universities. It serves models on your own GPUs (vLLM, SGLang, Ollama)
and from remote providers (DeepSeek, Zhipu, OpenRouter, Anthropic, Gemini and
others) to your members behind one API, with accounts, quotas and an admin
console. It is developed by the
[Harvard MadSys Lab](https://juncheng.seas.harvard.edu/) at Harvard SEAS and
runs [FreeInference](https://freeinference.org/), Harvard SEAS's free
inference service.

## What Makes It Different

- **Routing that weighs cost against latency.** [RouteWise](#routewise), from
  our EuroSys '27 paper, picks a provider for each request by price and
  measured time-to-first-token, within a budget you set with one knob. It can
  also send a hedged backup when the first choice looks slow.
- **Your GPUs first, the cloud when they're busy.** Several routes per model,
  local and remote, with weighted splits, health-aware fallback and
  [session affinity](docs/operator/routing.md#session-affinity) that keeps a
  conversation on its warm cache.
  [Queue-wait offload](docs/operator/routing.md#queue-wait-offload) sends a
  request to the cloud only when your own servers can't start it in time.
  [Nimbus admission](docs/operator/routing.md#nimbus-admission) lets a process
  beside the engine decide which requests it takes.
- **One endpoint, both major APIs.** The gateway speaks OpenAI's Chat
  Completions, Completions, [Responses](docs/user/api.md#the-responses-api) and
  Embeddings APIs and
  [Anthropic's Messages API](docs/user/api.md#anthropics-messages-api), so
  most SDKs and tools work unchanged, including
  [Claude Code](docs/user/claude-code-setup.md).
- **Every answer says what it cost.** Each OpenAI-compatible response reports
  the request's cost and the
  [quota left](docs/user/api.md#what-the-gateway-adds-to-a-response) on the
  caller's key, project or account.
- **Batch inference that yields to people.**
  [Batches](docs/user/batches.md) follow OpenAI's Batch API. By default they
  run only on servers you host, and they give way to interactive traffic. They
  can also borrow [lab GPUs](docs/operator/batches.md#lab-machines) that their
  owners take back at will, and
  [wait for cluster jobs](docs/operator/add-local-model.md#showing-the-queue-in-the-admin-console)
  that start models on demand.
- **Try changes on real traffic, invisibly.**
  [Experiments](docs/operator/experiments.md) replay a sample of requests
  in shadow against a new engine, model, router or prompt, and compare
  latency, success and cost side by side. Users get only their own answers and
  bills. Outside researchers can propose experiments through the
  [research platform](docs/operator/research-platform.md), and only an
  administrator starts one.
- **Built to serve a whole university.** Accounts, approvals, daily quotas,
  [organizations](docs/operator/organizations.md) with
  [single sign-on](docs/operator/sso.md) and their own spend limits, and
  [OpenInfra](docs/operator/openinfra.md), a public page with live metrics
  from your GPU fleet.

## See It Running

The [live demo](https://demo.hybridinference.org/) runs both consoles, as
FreeInference deploys them, with invented data and no model behind them. No
sign-up is needed:
[open the admin console](https://demo.hybridinference.org/auth/demo/admin)
(read-only) or
[open a user's dashboard](https://demo.hybridinference.org/auth/demo/user).

## Trusted by Industry and Research

HybridInference runs production inference services for AI labs, enterprises
and universities.

<p>
  <a href="https://freeinference.org/"><img src=".github/images/freeinference.svg" width="232" height="92" alt="FreeInference at Harvard SEAS" /></a>
  &nbsp;
  <a href="https://freeinference.qq.com/"><img src=".github/images/tencent-freeinference.svg" width="232" height="92" alt="Tencent FreeInference (腾讯公益推理平台)" /></a>
</p>

## Quickstart

There are two ways to start: the whole gateway with both consoles in Docker,
against a simulated provider, or the backend alone against real models through
OpenRouter.

### Gateway with the Web and Admin Consoles

You need Git, Make, Python 3.11–3.13 and a running Docker daemon with Compose.
The example runs the gateway, Postgres and both consoles against a simulated
model provider; no GPU or provider key is needed.

```bash
git clone https://github.com/HarvardMadSys/hybridInference.git hybridinference
cd hybridinference

make up DISTRIBUTION=example
make smoke DISTRIBUTION=example
make demo DISTRIBUTION=example
```

Open [localhost:13001/setup](http://localhost:13001/setup) and enter the
one-time setup code from the backend log (or from
`make logs s=backend DISTRIBUTION=example`):

```bash
docker logs hybridinference-example-backend 2>&1 | grep 'setup code'
```

Create the administrator with a username and a demo-only password: at least
eight characters, with an uppercase letter, a lowercase letter and a number.
Then create an API key under **API Keys**, or open **Chat** to try the model,
which always replies `RUNNABLE_EXAMPLE_OK`. Administrators also get an
**Admin** group: **Admin Console** holds the gateway's settings on its
**Settings** tab, and **pgAdmin** needs the optional pgAdmin service, which the
example does not start.

Stop the stack when you are done; its database volume is kept for the next run:

```bash
make demo-down DISTRIBUTION=example
```

To connect real models, add a provider, credentials and routes in the
[admin console](docs/operator/configuration.md#runtime-configuration-from-the-admin-console),
or follow the [local server setup](docs/operator/router-tutorial.md#stage-3-replace-the-fake-provider-with-local-inference).
The full [Quickstart](docs/operator/router-tutorial.md) also covers API calls,
request history, and resuming or resetting the example.

### Backend with an OpenRouter Key

For a backend-only setup against real models, install
[Python and uv](docs/operator/installation.md#development-checkout-no-docker)
and run this from the repository root. The reference catalog has two models
served through OpenRouter, and `llama-3.1-8b-hybrid`, which prefers a local
server at `localhost:11434` and falls back to OpenRouter.

```bash
uv sync
export OPENROUTER_API_KEY=sk-or-...

PYTHONPATH=apps/backend \
  MODEL_CATALOG="$(cat config/examples/models.openrouter.json)" \
  ROUTING_POLICY="$(cat config/examples/routing.minimal.json)" \
  DB_ENABLED=false USER_AUTH_ENABLED=false \
  uv run uvicorn serving.servers.app:app --no-proxy-headers --port 8080
```

From another terminal:

```bash
curl localhost:8080/v1/models

curl localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "llama-3.1-8b", "messages": [{"role": "user", "content": "hi"}]}'
```

## Admin Console

Admins approve or suspend accounts, set daily quotas and per-user concurrency
limits, and restrict model access. Provider credentials, model routes, routing
weights, RouteWise settings and the gateway's own settings (SMTP, proxy trust,
alerting and the rest) are edited in the console and stored in PostgreSQL, so a
deployment's environment holds little more than its database connection.
Provider pages show availability, latency and generation speed, with endpoint
probes. Request logs show the user, provider, errors, token usage, cost,
first-token latency, cached tokens and, for RouteWise, whether a backup request
was sent and won.

A fresh gateway starts with no models and shows **Ask admin to configure**. It
reads no model, routing, alert, distribution or branding files; a deployment
upgrading from old YAML files stores their settings in Admin, as
[the upgrade notes](docs/operator/configuration.md#model-and-routing-documents-in-the-database)
describe.

## RouteWise

RouteWise decides which provider serves each request. `router: fixed` splits
traffic by weights you choose; `router: routewise` instead solves a small
cost-budgeted linear program per request over every provider that can serve the
model, using their prices and the time-to-first-token it has measured from
each. It samples that solution to pick a provider, and can send a hedged backup
when the primary looks unlikely to meet the latency target. One knob,
`budget_alpha`, moves the policy from "never spend more than the cheapest
provider" to "spend up to the most expensive one if it buys latency".

The algorithm is the MIT-licensed
[`llm-routewise`](https://github.com/HarvardMadSys/RouteWise) library
([documentation](https://harvardmadsys.github.io/RouteWise/)), a required
dependency. It does no network I/O and reads no credentials, so any application
can use it. This repository adds what running it against real providers takes:
adapters, credentials, dispatch, health tracking, hedged execution and
accounting.

### Try it

Two copies of the example's fake provider stand in for two providers of one
model: premium answers at once and costs more, budget is cheap and starts 400 ms
later. No account or database is needed.

```bash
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

The example sets `budget_alpha: 0.0`, so every reply is `ROUTED_TO_BUDGET`: the
linear program may not spend more than the cheapest provider. Set it to `1.0`
in `config/examples/models.routewise.json`, restart, and wait another ten
seconds (the restart discards the measurements): every reply becomes
`ROUTED_TO_PREMIUM`, because the wider budget buys the 400 ms. Stop the fake
providers afterwards; they hold ports 18351 and 18352:

```bash
pkill -f fake-openai-provider/server.py
```

[`config/examples/routewise-options.md`](config/examples/routewise-options.md)
lists every option with its default; the
[routing guide](docs/operator/routing.md#routewise) explains the configuration,
and the [EuroSys '27 paper](#citation) the design and its evaluation.

## Documentation

The documentation is at
**[doc.hybridinference.org](https://doc.hybridinference.org/)**
(also in [Simplified Chinese](https://doc.hybridinference.org/zh_CN/)). Edit
its sources in [`docs/`](docs/), not a copy. It has three guides:
[users](docs/user/index.md) of a gateway, [operators](docs/operator/index.md)
who run one and [developers](docs/developer/index.md) who change its code.

| If you want to | Start here |
|---|---|
| Follow the tutorial through to a local vLLM, SGLang, or Ollama server | [Quickstart](docs/operator/router-tutorial.md) |
| Run your own gateway against real providers | [Installation](docs/operator/installation.md) |
| Understand how a request becomes a routing decision | [Architecture](docs/developer/architecture.md) |
| Add a model, a local server, or a new provider | [Adding a New Model](docs/operator/adding-models.md) |
| Operate one in production | [Deployment Guide](docs/operator/deployment.md) |
| Follow changing Kubernetes proxy Pod addresses | [Proxy discovery deployment guide](deploy/kubernetes/proxy-discovery/README.md) |
| Report a bug, request a feature, or work on the codebase | [Contributing](docs/developer/contributing.md) |

## Community and Support

Report bugs and ask questions in the
[issue tracker](https://github.com/HarvardMadSys/hybridInference/issues);
development discussion happens on
[Slack](https://join.slack.com/t/hybridinference/shared_invite/zt-4a6csrbu8-JgrTHo_CgcK6G0FnejGwfw).
Report security issues privately, as [SECURITY.md](SECURITY.md) describes.

## Repository Map

```text
apps/
  backend/
    serving/      # FastAPI gateway, adapters, auth, storage, observability
    routing/      # Routing strategies, routers, health, circuit breaker
  frontend/       # Next.js web UI
config/
  examples/       # JSON examples the tutorials seed into settings; application
                  # configuration lives in Admin and PostgreSQL
distributions/    # Per-distribution overlays: identity, content, config
                  # (including example/, the public runnable router example)
tests/            # Unit, API, integration, and external tests
ops/              # CI helpers, admin tools and sweeps, local dev scripts, backend-coupled DB analysis
deploy/           # Docker, systemd and Kubernetes manifests
docs/             # Developer docs and current design records
```

A deployment's identity, content and user-facing documentation live in its own
overlay, so a fresh clone is nobody's gateway but your own.

## Citation

If you use HybridInference or RouteWise in your research, please cite
*RouteWise: Latency–Cost Optimization for Multi-Provider LLM Routing*, to
appear at [EuroSys '27](https://2027.eurosys.org/):

```bibtex
@inproceedings{tian2027routewise,
  title     = {{RouteWise}: Latency--Cost Optimization for Multi-Provider {LLM} Routing},
  author    = {Muxin Tian and Haoran Ni and Yiyan Zhai and Yangsun Park and Juncheng Yang},
  booktitle = {22nd European Conference on Computer Systems (EuroSys '27), April 19--23, 2027, Rabat, Morocco},
  year      = {2027},
  month     = apr,
  publisher = {Association for Computing Machinery},
  doi       = {10.1145/3842654.3848534},
  isbn      = {979-8-4007-2971-3},
  url       = {https://doi.org/10.1145/3842654.3848534}
}
```

## Provider Terms

You connect providers with your own credentials; this project ships none, so
each provider's terms bind you, not the gateway. Read them before you add a
route. Some plans, notably the subscription and coding-plan tiers several
providers offer, are licensed for individual personal use and forbid
reselling, sharing or otherwise redistributing their capacity. The gateway will
let you configure such a route, but that does not make it permitted: route a
personally licensed plan only for your own personal, non-commercial or research
use.

## License

This repository is licensed under the [MIT License](LICENSE). It covers the
source code only and grants no rights to any third-party model, API or
subscription you route to.
