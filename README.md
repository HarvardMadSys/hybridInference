<p align="center">
  <a href="https://seas.harvard.edu/"><img src=".github/images/harvard-seas.svg" width="343" height="114" alt="Harvard John A. Paulson School of Engineering and Applied Sciences" /></a>
</p>

<h1 align="center">HybridInference</h1>

<p align="center">
  <b>Serve LLMs on GPUs you already own, and route overflow across cloud APIs for latency and cost.</b>
</p>

<p align="center">
<a href="https://www.hybridinference.org/"><b>Website</b></a> |
<a href="https://demo.hybridinference.org/"><b>Live Demo</b></a> |
<a href="https://doc.hybridinference.org/"><b>Documentation</b></a> |
<a href="https://github.com/HarvardMadSys/Nimbus"><b>Nimbus</b></a> |
<a href="https://github.com/HarvardMadSys/RouteWise"><b>RouteWise (EuroSys '27)</b></a> |
<a href="https://join.slack.com/t/hybridinference/shared_invite/zt-4a6csrbu8-JgrTHo_CgcK6G0FnejGwfw"><b>Join Slack</b></a>
</p>

HybridInference is an open-source, self-hosted LLM gateway that puts your own
GPUs (vLLM, SGLang, Ollama) and cloud providers (OpenRouter, DeepSeek, Zhipu,
Anthropic, Gemini, and more) behind one OpenAI- and Anthropic-compatible API.
Steady traffic stays on hardware you already have while bursts and additional
models route to cloud APIs—from a single developer workstation to a shared
multi-tenant service with accounts, quotas, and an admin console. Built by the
[Harvard MadSys Lab](https://juncheng.seas.harvard.edu/), it powers
FreeInference at Harvard SEAS.

<p align="center">
  <img src=".github/images/overview.svg" width="480" alt="Apps send requests to the HybridInference Gateway. Nimbus checks whether your GPUs can meet the latency target locally; if not, RouteWise selects a cloud API provider within your budget." />
</p>

## Why HybridInference

- **Local GPUs first, cloud on overflow.** [Nimbus](https://github.com/HarvardMadSys/Nimbus)
  uses a calibrated timing model of your inference engine to decide which
  requests local GPUs can serve within your time-to-first-token (TTFT) and
  time-per-output-token (TPOT) targets, and when to start them. Requests that
  would miss their target overflow to the cloud, cutting cloud API spend by up
  to 90% compared with all-remote serving and P99 TTFT by up to 75× compared
  with all-local queues in trace replay.

- **Cost-budgeted cloud routing.** [RouteWise](https://github.com/HarvardMadSys/RouteWise)
  (EuroSys '27) picks a provider for each cloud or overflow request from live
  prices and measured TTFT within a spending budget controlled by a single
  knob, and can hedge slow requests with a backup provider. Both Nimbus and
  RouteWise are also available as standalone MIT-licensed Python packages
  (`llm-nimbus` and `llm-routewise`).

- **Built-in traffic policies and failover.** When you do not need a calibrated
  engine profile, route across local and cloud endpoints with weighted traffic
  splits, circuit-breaking failover, session affinity, and heuristic queue-wait
  offload when local queues back up.

- **Elastic local GPUs and batch inference.** Expose one stable model API
  across dedicated GPU servers, borrowed lab workstations that owners can
  reclaim at any time, and on-demand Slurm/HPC allocations—distinguishing
  capacity waits and cold model loads from endpoint failures. An
  OpenAI-compatible Batch API runs offline workloads on spare local capacity
  and yields automatically to interactive traffic.

- **Drop-in OpenAI and Anthropic APIs.** Supports OpenAI's Chat Completions,
  Completions, Responses, Embeddings, and Batch APIs alongside Anthropic's
  Messages API, so existing SDKs and coding agents such as Claude Code work
  unchanged.

- **Multi-tenant governance for small operator teams.** Manage user approvals,
  model access, and organizations with single sign-on (SSO) and independent
  budgets. Pre-dispatch cost and concurrency reservations keep bursty agent
  workloads within quota, while provider keys, live routes, and gateway
  settings live in PostgreSQL through the admin console rather than static YAML
  files.

- **Shadow experiments and fleet observability.** Replay sampled production
  requests against candidate engines, models, routers, or prompts to compare
  latency, success rates, and cost without affecting user responses or
  bills—including administrator-gated proposals from external researchers—and
  publish live GPU fleet metrics through a built-in public status dashboard
  (OpenInfra).

## See It Running

The live demo runs with sample data and no sign-up: explore the
[admin console](https://demo.hybridinference.org/auth/demo/admin) (read-only)
or the [user dashboard](https://demo.hybridinference.org/auth/demo/user).

HybridInference runs public and institutional inference services maintained by
small operator teams across heterogeneous GPU clusters and cloud providers:

<p>
  <a href="https://freeinference.org/"><img src=".github/images/freeinference.svg" width="232" height="92" alt="FreeInference at Harvard SEAS" /></a>
  &nbsp;
  <a href="https://freeinference.qq.com/"><img src=".github/images/tencent-freeinference.svg" width="232" height="92" alt="Tencent FreeInference (腾讯公益推理平台)" /></a>
</p>

- **FreeInference** (Harvard SEAS): free OpenAI- and Anthropic-compatible
  inference for research, education, and open-source development.
- **Tencent FreeInference** (腾讯公益推理平台): Tencent SSV's public-interest
  inference platform for research, education, and nonprofit use.

## Quickstart

Run the **full Docker stack** to explore the web and admin consoles against a
simulated provider (no GPU or API key needed), or start the **backend only** to
route real requests with an OpenRouter key.

### Full stack in Docker

You need Git, Make, Python 3.11–3.13, and Docker with Compose.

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

Create an administrator account and finish the prefilled **Configure** step
(every setting remains editable later in **Admin**). Then create a key under
**API Keys** or send a message in **Chat**—the simulated model always replies
`RUNNABLE_EXAMPLE_OK`. Run `make demo-down DISTRIBUTION=example` to stop while
keeping the database volume.

Outside the example, a fresh gateway starts with no models and shows **Ask
admin to configure** until you add providers and routes in **Admin**. The
[full tutorial](docs/operator/router-tutorial.md) continues with API calls,
request history, and connecting a local inference server.

### Backend only, against real models

With Python 3.11–3.13, `uv`, and an OpenRouter key, run a stateless gateway
from the repository root. The example catalog serves two models through
OpenRouter plus `llama-3.1-8b-hybrid`, which prefers a local server at
`localhost:11434` and falls back to OpenRouter.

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

The Quickstart uses the default `fixed` router to split traffic by weight. You
can choose a router per model:

- **[Enable Nimbus](ROUTING.md#enable-nimbus)** to admit requests onto your
  GPUs only when they can finish in time, offloading the rest to the cloud
  through `fixed` or RouteWise.
- **[Start RouteWise](ROUTING.md#start-routewise)** to try cost-budgeted
  routing with two simulated providers, then connect your own.

## Documentation

**[doc.hybridinference.org](https://doc.hybridinference.org/)**, also in
[Simplified Chinese](https://doc.hybridinference.org/zh_CN/), has guides for
[users](docs/user/index.md), [operators](docs/operator/index.md), and
[developers](docs/developer/index.md). Documentation sources live in `docs/`.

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
to appear at EuroSys '27.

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

This project ships no provider credentials; each provider's terms bind your
deployment. Review them before adding a route. Many personal subscription and
coding-plan tiers forbid reselling, sharing, or redistributing capacity—even
though the gateway can route to them, use personally licensed plans only for
your own permitted personal, non-commercial, or research workloads.

## License

This repository is licensed under the [MIT License](LICENSE). It covers the
source code only and grants no rights to any third-party model, API, or
subscription you route to.
