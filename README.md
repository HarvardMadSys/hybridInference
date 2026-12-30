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

Try the [live demo](https://demo.hybridinference.org/) in your browser, or
start your own gateway with Docker:

```bash
git clone https://github.com/HarvardMadSys/hybridInference.git
cd hybridInference
make up
```

1. Open `http://localhost:3001` and enter the setup code printed in your terminal to create an admin account.
2. In **Admin → Routing**, connect a local GPU server or cloud provider and create a model.
3. In **API Keys**, create a key and point your client at `http://localhost:8080/v1`.

To configure Nimbus and RouteWise, follow the
[hybrid inference tutorial](https://www.hybridinference.org/tutorial/).

## Features

- **Unified API.** Access local models and cloud APIs through a single endpoint
  compatible with OpenAI and Anthropic SDKs, Claude Code, and other AI
  applications.
- **Hybrid inference.** Combine local GPU servers with cloud APIs. Nimbus and
  RouteWise optimize latency and cost across local and cloud resources.
- **Batch inference.** Use spare GPU capacity for offline workloads such as
  large-scale evaluations. Batch requests yield to interactive traffic.
- **Access and budgets.** Manage users, teams, and organizations with SSO,
  model access controls, concurrency limits, and spending limits per account,
  project, or API key.
- **Centralized management.** Manage models, providers, credentials, and
  routing policies through the admin console. Users can create API keys, track
  usage, and interact with models through the web console.
- **Full-stack observability.** Track request logs, routing decisions, latency,
  cost, and usage analytics in the admin console. Monitor inference engine
  throughput, KV-cache utilization, GPU utilization, and power consumption with
  OpenInfra.
- **Shadow experiments.** Evaluate new models, inference engines, and routing
  algorithms on sampled production traffic without changing the responses users
  receive.

## Trusted by Industry and Research

<p>
  <a href="https://freeinference.org/"><img src=".github/images/freeinference.svg" width="232" height="92" alt="FreeInference at Harvard SEAS" /></a>
  &nbsp;
  <a href="https://freeinference.qq.com/"><img src=".github/images/tencent-freeinference.svg" width="232" height="92" alt="Tencent FreeInference (腾讯公益推理平台)" /></a>
</p>

Harvard SEAS and Tencent SSV use HybridInference to run public inference
services for research and education.

## Citation

If you use HybridInference, RouteWise or Nimbus in your research, please cite:

- *[RouteWise: Latency–Cost Optimization for Multi-Provider LLM Routing](https://github.com/HarvardMadSys/RouteWise/blob/main/docs/paper/routewise.pdf)* (EuroSys '27)
- *[Hybrid Inference: Serving LLMs on Local GPUs with SLO-Aware Remote Offloading](https://arxiv.org/abs/2612.26123)*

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
  Every issue created by an agent must have the `agent` label.

Please [report security vulnerabilities privately](SECURITY.md).

## License

The [MIT License](LICENSE) covers the source code only.

Bring your own credentials and check each provider's terms before routing traffic.
Many personal subscriptions and coding plans prohibit sharing or reselling
access. Use them only for workloads the provider permits.
