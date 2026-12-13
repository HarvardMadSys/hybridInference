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

HybridInference is an open-source, self-hosted LLM gateway. It puts your own
GPUs (vLLM, SGLang, Ollama) and remote providers (DeepSeek, Zhipu, OpenRouter,
Anthropic, Gemini and more) behind one OpenAI- and Anthropic-compatible API,
with accounts, quotas and an admin console. It is built by the
[Harvard MadSys Lab](https://juncheng.seas.harvard.edu/) at Harvard SEAS and
runs [FreeInference](https://freeinference.org/), Harvard SEAS's free inference
service.

## Why HybridInference

- **Cost-aware routing.** [RouteWise](#routewise), from our EuroSys '27 paper,
  picks a provider for each request by price and measured time-to-first-token,
  within a budget you set with one knob. When the first choice looks slow, it
  can send a hedged backup.
- **Your GPUs first, the cloud on overflow.** Weighted splits, health-aware
  fallback and [session affinity](docs/operator/routing.md#session-affinity)
  across local and remote routes.
  [Queue-wait offload](docs/operator/routing.md#queue-wait-offload) sends a
  request to the cloud only when your servers can't start it in time;
  [Nimbus admission](docs/operator/routing.md#nimbus-admission) lets a process
  beside the engine decide which requests it takes.
- **Both major APIs.** OpenAI's Chat Completions, Completions,
  [Responses](docs/user/api.md#the-responses-api) and Embeddings, plus
  [Anthropic's Messages API](docs/user/api.md#anthropics-messages-api). Most
  SDKs and tools work unchanged, [Claude Code](docs/user/claude-code-setup.md)
  included.
- **Cost on every response.** Each OpenAI-compatible response reports what the
  request cost and the
  [quota left](docs/user/api.md#what-the-gateway-adds-to-a-response) on its
  key, project or account.
- **Batches that yield to people.** [Batches](docs/user/batches.md) follow
  OpenAI's Batch API. By default they run only on your own servers and give way
  to interactive traffic. They can also borrow
  [lab GPUs](docs/operator/batches.md#lab-machines) whose owners take them back
  at will, or
  [wait for cluster jobs](docs/operator/add-local-model.md#showing-the-queue-in-the-admin-console)
  that start models on demand.
- **Shadow experiments on real traffic.**
  [Experiments](docs/operator/experiments.md) replay sampled requests against a
  new engine, model, router or prompt and compare latency, success and cost.
  Users see only their own answers and bills. Outside researchers can propose
  experiments through the [research platform](docs/operator/research-platform.md);
  only an administrator can start one.
- **Accounts for a whole university.** Approvals and suspensions, daily
  quotas, per-user concurrency limits, model access controls,
  [organizations](docs/operator/organizations.md) with
  [single sign-on](docs/operator/sso.md) and their own spend limits, and
  [OpenInfra](docs/operator/openinfra.md), a public page of live metrics from
  your GPU fleet.
- **Configured in the console, not in files.** Providers, credentials, routes,
  weights, RouteWise and the gateway's own settings are edited in Admin and
  stored in PostgreSQL. The environment holds little more than the database
  connection. Admin also shows each provider's latency and speed, runs endpoint
  probes, and logs every request with its tokens, cost and first-token latency.

## See It Running

The [live demo](https://demo.hybridinference.org/) runs both consoles with
invented data and no sign-up:
[open the admin console](https://demo.hybridinference.org/auth/demo/admin)
(read-only) or
[a user's dashboard](https://demo.hybridinference.org/auth/demo/user).

HybridInference runs production inference services for AI labs, enterprises
and universities:

<p>
  <a href="https://freeinference.org/"><img src=".github/images/freeinference.svg" width="232" height="92" alt="FreeInference at Harvard SEAS" /></a>
  &nbsp;
  <a href="https://freeinference.qq.com/"><img src=".github/images/tencent-freeinference.svg" width="232" height="92" alt="Tencent FreeInference (腾讯公益推理平台)" /></a>
</p>

## Quickstart

### Full stack in Docker

You need Git, Make, Python 3.11–3.13 and Docker with Compose. A simulated
provider stands in for real models, so you need no GPU or provider key.

```bash
git clone https://github.com/HarvardMadSys/hybridInference.git hybridinference
cd hybridinference

make up DISTRIBUTION=example
make smoke DISTRIBUTION=example
make demo DISTRIBUTION=example
```

Open [localhost:13001/setup](http://localhost:13001/setup) and enter the
one-time setup code from the backend log:

```bash
docker logs hybridinference-example-backend 2>&1 | grep 'setup code'
```

Create the administrator. The password needs at least eight characters, with
an uppercase letter, a lowercase letter and a number. Then create an API key, or
open **Chat**: the model always replies `RUNNABLE_EXAMPLE_OK`. Run
`make demo-down DISTRIBUTION=example` to stop; the database volume is kept.

A gateway starts with no models and shows **Ask admin to configure** until you
[add providers and routes](docs/operator/configuration.md#runtime-configuration-from-the-admin-console).
The [full tutorial](docs/operator/router-tutorial.md) goes on to API calls,
request history and a
[local inference server](docs/operator/router-tutorial.md#stage-3-replace-the-fake-provider-with-local-inference).

### Backend only, against real models

With [Python and uv](docs/operator/installation.md#development-checkout-no-docker)
and an OpenRouter key, run this from the repository root. The reference catalog
serves two models through OpenRouter, and `llama-3.1-8b-hybrid`, which prefers
a local server at `localhost:11434` and falls back to OpenRouter.

```bash
uv sync
export OPENROUTER_API_KEY=sk-or-...

PYTHONPATH=apps/backend \
  MODEL_CATALOG="$(cat config/examples/models.openrouter.json)" \
  ROUTING_POLICY="$(cat config/examples/routing.minimal.json)" \
  DB_ENABLED=false USER_AUTH_ENABLED=false \
  uv run uvicorn serving.servers.app:app --no-proxy-headers --port 8080
```

Then, from another terminal:

```bash
curl localhost:8080/v1/models

curl localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "llama-3.1-8b", "messages": [{"role": "user", "content": "hi"}]}'
```

## RouteWise

`router: fixed` splits traffic by the weights you choose. `router: routewise`
solves a small cost-budgeted linear program for each request, over every
provider that can serve the model, using their prices and the time-to-first-token
it has measured from each. It samples that solution to pick a provider, and can
send a hedged backup when the primary looks unlikely to meet the latency target.
One knob, `budget_alpha`, ranges from "never spend more than the cheapest
provider" to "spend up to the most expensive one if it buys latency".

The algorithm is the MIT-licensed
[`llm-routewise`](https://github.com/HarvardMadSys/RouteWise) library
([documentation](https://harvardmadsys.github.io/RouteWise/)). It does no
network I/O and reads no credentials, so any application can use it. This
repository adds adapters, credentials, dispatch, health tracking, hedged
execution and accounting.

### Try it

Two copies of the example's fake provider play two providers of one model.
Premium answers at once and costs more; budget is cheap and starts 400 ms
later. You need no account or database.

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

The example sets `budget_alpha: 0.0`, so every reply is `ROUTED_TO_BUDGET`.
Set it to `1.0` in `config/examples/models.routewise.json`, restart, and wait
another ten seconds, because the restart discards the measurements. Every reply
then becomes `ROUTED_TO_PREMIUM`: the wider budget buys the 400 ms. Stop the
fake providers when you're done (they hold ports 18351 and 18352):

```bash
pkill -f fake-openai-provider/server.py
```

Every option is listed in
[`config/examples/routewise-options.md`](config/examples/routewise-options.md),
and the [routing guide](docs/operator/routing.md#routewise) explains them.

## Documentation

**[doc.hybridinference.org](https://doc.hybridinference.org/)**, also in
[Simplified Chinese](https://doc.hybridinference.org/zh_CN/), has guides for
[users](docs/user/index.md), [operators](docs/operator/index.md) and
[developers](docs/developer/index.md). Edit its sources in [`docs/`](docs/), not a copy.

| If you want to | Start here |
|---|---|
| Follow the tutorial through to a local vLLM, SGLang, or Ollama server | [Full tutorial](docs/operator/router-tutorial.md) |
| Run your own gateway against real providers | [Installation](docs/operator/installation.md) |
| Understand how a request becomes a routing decision | [Architecture](docs/developer/architecture.md) |
| Add a model, a local server, or a new provider | [Adding a New Model](docs/operator/adding-models.md) |
| Operate one in production | [Deployment Guide](docs/operator/deployment.md) |
| Upgrade a deployment that used YAML configuration files | [Upgrade notes](docs/operator/configuration.md#model-and-routing-documents-in-the-database) |
| Follow changing Kubernetes proxy Pod addresses | [Proxy discovery deployment guide](deploy/kubernetes/proxy-discovery/README.md) |
| Report a bug, request a feature, or work on the codebase | [Contributing](docs/developer/contributing.md), with the [repository layout](docs/developer/contributing.md#repository-layout) |

## Community and Support

Ask questions and report bugs in the
[issue tracker](https://github.com/HarvardMadSys/hybridInference/issues), and
join development on [Slack](https://join.slack.com/t/hybridinference/shared_invite/zt-4a6csrbu8-JgrTHo_CgcK6G0FnejGwfw).
Report security issues privately, as [SECURITY.md](SECURITY.md) describes.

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

You connect providers with your own credentials. This project ships none, so
each provider's terms bind you, not the gateway. Read them before you add a
route. Many subscription and
coding-plan tiers are licensed for individual personal use and forbid
reselling, sharing or otherwise redistributing their capacity. The gateway will
let you configure such a route, but that doesn't make it permitted. Route a
personally licensed plan only for your own personal, non-commercial or
research use.

## License

This repository is licensed under the [MIT License](LICENSE). It covers the
source code only and grants no rights to any third-party model, API or
subscription you route to.
