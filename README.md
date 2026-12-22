<p align="center">
  <a href="https://seas.harvard.edu/"><img src=".github/images/harvard-seas.svg" width="258" alt="Harvard John A. Paulson School of Engineering and Applied Sciences" /></a>
</p>

<h1 align="center">HybridInference</h1>

<p align="center">
  <b>A Hybrid LLM Inference Gateway for Local GPUs and Cloud APIs</b>
</p>

<p align="center">
<a href="https://www.hybridinference.org/"><b>Website</b></a> |
<a href="https://demo.hybridinference.org/"><b>Live Demo</b></a> |
<a href="https://doc.hybridinference.org/"><b>Documentation</b></a> |
<a href="https://github.com/HarvardMadSys/RouteWise"><b>RouteWise</b></a> |
<a href="https://github.com/HarvardMadSys/Nimbus"><b>Nimbus</b></a> |
<a href="https://join.slack.com/t/hybridinference/shared_invite/zt-4a6csrbu8-JgrTHo_CgcK6G0FnejGwfw"><b>Join Slack</b></a>
</p>

HybridInference is an open-source LLM gateway from the
[Harvard MadSys Lab](https://juncheng.seas.harvard.edu/). You host the gateway
and point your OpenAI or Anthropic clients at a single endpoint. Each model
can run locally, in the cloud, or both.

## Why Hybrid?

When several coding agents start at once, requests can pile up on a shared
GPU server. You could buy enough GPUs for the busiest hour, but many would
sit idle the rest of the day. HybridInference lets you use your GPUs for
steady traffic and pay for cloud inference as demand rises.

- **[Nimbus](https://github.com/HarvardMadSys/Nimbus)** keeps cloud costs down
  by offloading only when it predicts your GPUs would miss a latency target.
  Even on a busy GPU, a request can wait locally if its first token will
  arrive on time and active streams can maintain their target speed.
- **[RouteWise](https://github.com/HarvardMadSys/RouteWise)** (EuroSys '27)
  routes requests across multiple providers serving the same model. A single
  knob (α) lets you choose a point on the cost–latency Pareto frontier.
  With hedging enabled, RouteWise can send a backup request to another
  provider if the first is slow to respond, reducing tail latency.

You can use either router on its own or let RouteWise choose the provider
for each request Nimbus offloads.

## Deployment Scenarios

| Personal | Team |
|:---:|:---:|
| <a href="https://www.hybridinference.org/tutorial/#personal"><img src=".github/images/scenario-personal.svg" width="390" alt="Personal setup guide. A workstation offloads requests to a cloud API." /></a> | <a href="https://www.hybridinference.org/tutorial/#company"><img src=".github/images/scenario-team.svg" width="390" alt="Team setup guide. RouteWise selects a cloud provider for offloaded requests." /></a> |
| Run a model on your workstation, such as an NVIDIA DGX Spark. Offload requests to a cloud API serving the same model. | Share a GPU server with separate keys and quotas for each team. RouteWise selects a cloud provider for each offloaded request. |

## Quickstart

### With Docker

Run the gateway with a simulated provider. You need Git, GNU Make, Python
3.11–3.13 and Docker with Compose v2. No GPU or API key is required.

```bash
git clone https://github.com/HarvardMadSys/hybridInference.git
cd hybridInference
make up DISTRIBUTION=example
make smoke DISTRIBUTION=example
```

`EXAMPLE_SMOKE_OK` means the gateway routed a chat request and received the
expected reply. Run `make down DISTRIBUTION=example` to stop.

### Without Docker

Set `OPENROUTER_API_KEY` in your shell, then run the following commands
from the repository root with `uv`. The gateway listens on localhost with
authentication and the database disabled.

```bash
uv sync
PYTHONPATH=apps/backend \
  MODEL_CATALOG="$(cat config/examples/models.openrouter.json)" \
  ROUTING_POLICY="$(cat config/examples/routing.minimal.json)" \
  DB_ENABLED=false USER_AUTH_ENABLED=false \
  uv run uvicorn serving.servers.app:app --no-proxy-headers --port 8080
```

In another terminal, send a test request. OpenRouter may charge for it.

```bash
curl localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"llama-3.1-8b","messages":[{"role":"user","content":"Hello"}]}'
```

## Features

- **API compatibility.** Use OpenAI Chat Completions, Completions, Responses,
  Embeddings and Batch, or Anthropic Messages.
- **Shared GPUs.** Connect vLLM, SGLang or Ollama on dedicated servers, lab
  workstations or GPUs allocated through Slurm. Clients keep the same model
  name as GPU allocations change.
- **Per-model routing.** The default `fixed` router supports weighted traffic
  splits and session affinity. You can also use RouteWise, Nimbus or both.
- **Failover.** Before streaming starts, the default router can retry a failed
  request on another endpoint serving the same model.
- **Team access and budgets.** Configure SSO, model access and per-user
  concurrency limits in the admin console. Set budgets per account, project
  or API key. The gateway reserves each request's estimated cost until it finishes.
- **Batch inference.** Run offline jobs on spare capacity. As interactive
  traffic grows, the scheduler starts fewer batch requests.
- **Request logs.** See the endpoint, time to first token, token counts and
  cost for each request. Prompt and response logging is off by default.
- **Shadow experiments.** Compare latency, cost and success rates across engines
  or routers on a sample of live requests. Users see only the original response.

## Trusted by Industry and Research

<p>
  <a href="https://freeinference.org/"><img src=".github/images/freeinference.svg" width="232" alt="FreeInference at Harvard SEAS" /></a>
  <a href="https://freeinference.qq.com/"><img src=".github/images/tencent-freeinference.svg" width="232" alt="Tencent FreeInference (腾讯公益推理平台)" /></a>
</p>

Harvard SEAS and Tencent SSV use HybridInference to run public inference
services for research and education.

## Citation

If you use [RouteWise](https://github.com/HarvardMadSys/RouteWise/blob/main/docs/paper/routewise.pdf)
or [Nimbus](https://arxiv.org/abs/2612.26123) in your research, please cite
the corresponding paper.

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

## Community

- [Join Slack](https://join.slack.com/t/hybridinference/shared_invite/zt-4a6csrbu8-JgrTHo_CgcK6G0FnejGwfw).
- Report bugs or request features in [GitHub Issues](https://github.com/HarvardMadSys/hybridInference/issues).
  The [contributing guide](docs/developer/contributing.md) explains what to include.

Please [report security vulnerabilities privately](SECURITY.md).

## License

The [MIT License](LICENSE) covers the source code only.

Bring your own credentials and check each provider's terms before routing traffic.
Many personal subscriptions and coding plans prohibit sharing or reselling
access. Use them only for workloads the provider permits.
