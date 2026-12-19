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
<a href="https://arxiv.org/abs/2612.26123"><b>Nimbus</b></a> |
<a href="#routewise"><b>RouteWise (EuroSys '27)</b></a> |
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

- **Cost-aware routing.** [RouteWise](ROUTING.md#start-routewise), introduced in
  our EuroSys '27 paper, selects a provider for each request based on price and
  observed time-to-first-token (TTFT). A single knob controls your spending
  budget. When a request risks missing its latency target, RouteWise can hedge
  it with a backup provider.

- **Local GPUs first, cloud on demand.** [Nimbus](https://arxiv.org/abs/2612.26123)
  runs alongside your inference engine. [Enable Nimbus](ROUTING.md#enable-nimbus)
  to offload requests to the cloud when its calibrated timing model predicts
  that local GPUs would miss the latency target.

- **Flexible routing.** Route requests across local and cloud
  providers with weighted traffic splits, health-aware failover, and
  [session affinity](docs/operator/routing.md#session-affinity).
  [Queue-wait offload](docs/operator/routing.md#queue-wait-offload) sends
  requests to the cloud only when local servers cannot start them in time.

- **OpenAI- and Anthropic-compatible APIs.** Support for OpenAI's Chat
  Completions, Completions, [Responses](docs/user/api.md#the-responses-api),
  and Embeddings APIs, as well as
  [Anthropic's Messages API](docs/user/api.md#anthropics-messages-api).
  Most existing SDKs and tools work unchanged, including
  [Claude Code](docs/user/claude-code-setup.md).

- **Batch inference on spare GPU capacity.** Run benchmarks and offline
  workloads through an OpenAI-compatible [Batch API](docs/user/batches.md).
  By default, batch jobs run locally and yield to interactive traffic.
  They can also borrow idle [lab GPUs](docs/operator/batches.md#lab-machines)
  that owners can reclaim at any time, or
  [wait for cluster jobs](docs/operator/add-local-model.md#showing-the-queue-in-the-admin-console)
  to launch models on demand.

- **Shadow experiments on production traffic.**
  [Experiments](docs/operator/experiments.md) replay sampled requests against
  alternative inference engines, models, routers, or prompts to compare
  latency, success rates, and cost without affecting user responses or bills.
  External researchers can propose experiments through the
  [research platform](docs/operator/research-platform.md), with administrators
  retaining control over execution.

- **Multi-tenant access and cost management.** Manage user approvals and
  suspensions, daily quotas, per-user concurrency limits, and model access.
  Create [organizations](docs/operator/organizations.md) with
  [single sign-on (SSO)](docs/operator/sso.md) and independent spending limits.

- **Public infrastructure observability.**
  [OpenInfra](docs/operator/openinfra.md) provides a public dashboard with
  live metrics from your GPU fleet.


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
an uppercase letter, a lowercase letter and a number. The next step,
**Configure**, lists the deployment's settings, already filled in for the
example: press **Save and continue**, or skip it, since you can't come back to
this page later and every setting is also in **Admin**.

Then create an API key under **API Keys**, or open **Chat** and send a message
with Ctrl+Enter (Cmd+Enter on macOS): the model always replies
`RUNNABLE_EXAMPLE_OK`. Run `make demo-down DISTRIBUTION=example` to stop; the
database volume is kept.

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

## Hybrid Routing

The Quickstart uses the default `fixed` router, which splits traffic by the
weights you choose. [ROUTING.md](ROUTING.md) turns on the two routers that
decide request by request between your GPUs and the cloud:

- **[Start RouteWise](ROUTING.md#start-routewise)**: a runnable demo in which
  RouteWise picks between a cheap, slow provider and a fast, expensive one, and
  how to use it for a real model.
- **[Enable Nimbus](ROUTING.md#enable-nimbus)**: put an admission process in
  front of your engine, give the model `router: nimbus`, and send what the
  engine declines to the cloud.

## Documentation

**[doc.hybridinference.org](https://doc.hybridinference.org/)**, also in
[Simplified Chinese](https://doc.hybridinference.org/zh_CN/), has guides for
[users](docs/user/index.md), [operators](docs/operator/index.md) and
[developers](docs/developer/index.md). Edit its sources in [`docs/`](docs/), not a copy.

| If you want to | Start here |
|---|---|
| Follow the tutorial through to a local vLLM, SGLang, or Ollama server | [Full tutorial](docs/operator/router-tutorial.md) |
| Run your own gateway against real providers | [Installation](docs/operator/installation.md) |
| Start RouteWise or enable Nimbus | [ROUTING.md](ROUTING.md) |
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

### RouteWise

If you use HybridInference or RouteWise in your research, please cite
*[RouteWise: Latency–Cost Optimization for Multi-Provider LLM Routing](https://github.com/HarvardMadSys/RouteWise/blob/main/docs/paper/routewise.pdf)*,
to appear at [EuroSys '27](https://2027.eurosys.org/).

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

### Nimbus

If you use Nimbus in your research, please cite
*[Hybrid Inference: Serving LLMs on Local GPUs with SLO-Aware Remote Offloading](https://arxiv.org/abs/2612.26123)*.

```bibtex
@misc{liu2026nimbus,
  title         = {Hybrid Inference: Serving {LLMs} on Local {GPUs} with {SLO}-Aware Remote Offloading},
  author        = {Glen Liu and Muxin Tian and Yiyu Liu and Zhaoyuan Su and Juncheng Yang},
  year          = {2026},
  eprint        = {2612.26123},
  archivePrefix = {arXiv},
  primaryClass  = {cs.DC},
  url           = {https://arxiv.org/abs/2612.26123}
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
