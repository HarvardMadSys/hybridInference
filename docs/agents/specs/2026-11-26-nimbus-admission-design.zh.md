# 接入 Nimbus：通过 Unix 套接字申请 SGLang 租约

- 日期：2026-11-26
- 协议更新（2026-12-20）：网关改用 `llm-nimbus` 0.3.0 引入的租约协议，现在要求 `>=0.4.0,<0.5`。原有 HTTP 代理接法已移除。配置与迁移步骤见[路由指南](../../operator/routing.md#nimbus-admission)。
- 前序设计：[可组合的 Hybrid Routing 设计](2026-09-14-composable-hybrid-routing-design.zh.md)。

## 1. 结论

模型使用 `router: nimbus` 时，Nimbus 管理每台自建引擎的队列。网关通过 Unix 域套接字（UDS）申请租约，获准后直接向 SGLang 发起一次 HTTP 生成请求。Nimbus 可以在请求到达时退回，也可以排队到 cutoff 再退回。退回后，网关把请求交给云端池。

## 2. 背景

Nimbus 需要精确的 token 数、引擎的负载快照和 KV 缓存事件，才能判断本地执行能否满足首 token 和后续 token 的时延目标。网关负责鉴权、选路、转发响应和记账。改用租约后，Nimbus 继续计算准入和截止时间，网关负责从 SGLang 读取生成结果并报告进度。

## 3. 设计决定

1. **Nimbus 决定，网关执行。** 网关不为这台引擎登记引擎队列，也不自己算期限。首 token 预算只放在 Nimbus 的 profile 里，网关的配置里不重复。
2. **退回按未发送处理。** 引擎没有收到请求，不计入上游失败、熔断或请求拒绝次数，也不触发换 key。
3. **每个请求最多走两个池。** 先尝试本地，再按需交给云端。云端失败后直接返回错误，不回本地重试。
4. **网关耗时单独报告。** 它影响整段首 token 预算，见 5.2 节。
5. **`/v1/messages` 复用适配器转换。** 退回后的第二遍沿用 `_SpillCarry`。
6. **一台引擎只有一个准入进程。** 所有网关 worker 和滚动更新期间的新旧实例都要共享这个 Nimbus 进程。

### 3.1 不做

- 网关 worker 只引入租约客户端。可选的独立服务 `nimbus-manager` 负责[托管 Nimbus 进程](../../operator/routing.md#managing-nimbus-in-admin)，也可继续使用外部套接字。
- 保留 `FixedRouter` 和 RouteWise 各自的选路规则。
- 不在网关里重算 Nimbus 的决定，也不在网关里维护引擎状态。
- 不给 Nimbus 加 `/v1/messages`。

## 4. 一个请求的流程

1. 网关记下收到请求的时刻，完成鉴权并选择模型。
2. 策略在模型的本地路由里选一条（5.5 节）。适配器通过 `LeaseClient.acquire` 提交对话、工具、模板参数、输出上限和准入信息（5.2 节）。
3. `DeclinedFrame` 触发退回。`AcquireError` 或套接字错误按普通上游错误处理。两者都不会向 SGLang 发送生成请求。
4. 拿到 `ClientLease` 后，适配器将租约提供的 `engine_fields`（含 `rid`）放进请求，在发送前调用 `sent()`。一个租约只发起一次 POST，即使复用的连接失效也不以同一个 `rid` 重发。
5. 网关读取 SGLang 响应流，通过 `observe()` 报告新增 token，结束时调用 `complete()` 上报输出和缓存命中数。未完成的请求见 5.8 节。

## 5. 网关的改动

### 5.1 认出退回

- 只有 `DeclinedFrame` 转为 `EngineDeclined`，携带 `decision`、`ttft_left_ms` 和 Nimbus 的 `request_id`。来自引擎的 HTTP 409 按普通上游响应处理。
- `routing.pool_attempts` 的 `left_unsent` 将退回放入 `AttemptLedger.unsent`。退回后没有可用云端路由时，两个入口均返回 503。云端也失败时，用户看到云端错误。
- `/v1/chat/completions` 在本地输出前遇到普通故障也可以回退到云端。`/v1/messages` 只有明确退回才会从已尝试的本地池切到云端池。

### 5.2 租约请求中的准入信息

- `remote_ttft_ms` 是 `cloud_ttft.fixed_ms + cloud_ttft.per_input_token_ms × n`，其中 `n` 是网关估算的 prompt token 数。云端可用时一并传 `remote_ttft_fixed_ms` 与 `remote_ttft_per_token_ms`。Nimbus 用精确 token 数代入这条直线，避免长 prompt 的估算误差推迟 cutoff。
- 云端不可用（包括超过 `cloud_max_input_tokens`）或派发没有策略提供的云端条件时，传 `inf`，省略直线参数。Nimbus 不设转云 cutoff，仍可因上下文或本地时限退回请求。
- `elapsed_ms` 是从网关收到请求到发起准入的耗时，包含读取请求、估算 token 和选路。Nimbus 从预算中扣除这段时间，同时修正首 token 的 deadline、转云 cutoff 和本地最晚开始时刻。把这段时间加进云端估计值只能修正 cutoff。
- `session_id` 和 `caller_request_id` 用于关联会话和两边的请求记录。Nimbus 保留自己的内部请求 ID。

### 5.3 路由策略

- Nimbus 是模型的入口策略。本地池通过共享的 `FixedRouter` 联系准入进程。`router_params.routewise` 决定云端池如何选路。
  - 省略或设为 `null` 时，`FixedCloudBackend` 复用同一个 `FixedRouter`，按权重在 `on_demand` 云端路由中选路，不创建 RouteWise 实例。转云不会改写本地引擎的会话亲和记录。
  - 设为 JSON 对象时，`RouteWiseCloudBackend` 使用该模型专属的 `RouteWiseRouter`。它只在云端池内选路，支持 `quota` 和 `concurrency` 资源记账、对冲请求、延迟探测和管理台的 RouteWise 设置。
- 每一步经过 `routing.pool_attempts`，`left_unsent` 认 `EngineDeclined`。
- 它不登记引擎队列，不给派发设期限，不读 `engine_queue_limit`。

### 5.4 配置

下面只列模型的策略参数，完整路由示例见[路由指南](../../operator/routing.md#nimbus-admission)。

```json
{
  "id": "example-model",
  "router": "nimbus",
  "router_params": {
    "cloud_ttft": { "fixed_ms": 1000, "per_input_token_ms": 0.1 },
    "cloud_max_input_tokens": null
  }
}
```

| 参数 | 含义 | 取值 |
|---|---|---|
| `cloud_ttft` | 云端首 token 时间的直线 | `fixed_ms`、`per_input_token_ms`，都不小于 0 |
| `cloud_max_input_tokens` | 估算的 prompt 超过这个长度的请求不上云。这样的请求带 `inf` 发给 Nimbus（5.2 节），被退回就以 503 结束 | 整数，不小于 1，`null` 表示不限，默认 `null` |
| `routewise` | 管理台的 **Remote router** 选项 | 省略或 `null` 使用 Fixed，`{}` 启用 RouteWise 默认参数，也可填入 `{"budget_alpha": 0.4}` 等配置 |

- 首 token 预算和 margin 保存在 Nimbus 的 profile 里（`slo` 和 `provider.margin_ms`）。
- 升级前请检查 `--policy`。从 0.3.0 起，Nimbus 只接受 `certified_commit`（默认）、`eager` 和 `lazy`。如果启动命令使用了 `greedy` 或 `all_remote`，请在重启前重新选择策略。这两个旧值都没有直接等价的替代项。
- **旧配置要手动迁移。** 保留 `admission: "nimbus"`，在同一次目录编辑中将 `base_url` 改为 SGLang 的 `/v1` 地址，并将 `admission_lease_socket` 设为管理该引擎的 Nimbus 套接字绝对路径。缺少路径的配置无法加载。套接字不可用时，网关不会跳过准入直连引擎。
- 启动时校验模型与路由。
  - 选了这个策略的模型，至少有一条带标记的本地路由和一条云端路由。
  - 本地路由显式设置 `deployment_type: self_hosted`，使用 `kind: sglang` 或 `kind: openai_compat`，且模型类型为 `chat`。
  - 带标记的路由只声明文本输入，且只能用 `provider_type: on_demand`。只有启用 RouteWise 的云端池才能使用 `quota` 或 `concurrency` 路由。
  - 其余路由必须是云端路由，不能与准入路由共用引擎地址。

网关和 Nimbus 需要在同一台主机上共享套接字。SGLang 可以远程部署。Nimbus 的 `--engine-url` 必须指向同一台引擎，模型、分词器与对话模板也要一致。外部 Nimbus 可用 `--kv-events-endpoint` 覆盖 SGLang 公布的缓存事件地址。托管实例默认使用引擎主机的 `5557` 端口，关闭私网访问时须显式指定公网 TCP 地址。运维侧仍要防止其他服务或地址别名绕过准入向这台引擎发流量。

托管实例沿用原有路由 ID。只要模型目录中仍有路由引用该实例，就不能原地修改引擎地址。切换引擎时，在模型目录中改绑新实例，保存后重启网关。修改策略、SLO 或 Profile 时，管理服务会等待已有请求结束，再重启对应的 Nimbus 进程。

### 5.5 多个本地引擎

- 一台引擎一个 Nimbus 进程，一条本地路由。
- 一个请求只发给一个 Nimbus。退回可能发生在 cutoff，这时剩下的时间只够云端。
- 本地池由 `FixedRouter` 按权重和会话亲和选择一条路由，关闭池内 fallback（`allow_fallback=False`）。同一会话回到同一台引擎，才能复用它的 KV 缓存。

### 5.6 非流式请求

本地请求统一以流式方式调用 SGLang。网关将非流式调用的 chunk 拼回完整回复，包含正文、reasoning、按 index 合并的 tool call、finish reason 和 usage。直接指定路由的非流式调用也遵守租约约束。

### 5.7 `/v1/messages`

- `BaseAdapter` 把 Anthropic 请求转成 chat completions。非流式调用沿用 5.6 节的缓冲逻辑。
- `_unless_spilled` 或流式分支收到 `EngineDeclined` 后，由 `_SpillCarry` 保留原来的 request id 和起始时刻，只走云端路由。没有第二遍可走时返回 503 `overloaded_error`。
- 云端池只含 OpenAI 协议路由时，按配置使用 Fixed 或 RouteWise。含原生 Anthropic 路由时保留直接选择适配器的逻辑，以保留原生内容块。
- 带图片的请求沿用 `required_modalities` 过滤。`tool_choice` 的 `any` 和 `tool` 表示强制调用，`disable_parallel_tool_use` 表示不许并行，见 5.10 节。

### 5.8 客户端断开

同一 worker 对同一路径复用租约连接。等待准入时取消单个申请（`CancelAcquire`）。获准后若客户端断开或上游出错，未完成的租约通过 `Release(abort=True)` 通知 Nimbus 终止对应引擎请求。其他并发租约保留连接。

### 5.9 状态查询

通过 Nimbus 的 `--listen` 管理 HTTP 地址查询 `GET /router/state`。该地址与租约套接字和 SGLang 的 `base_url` 分开配置。

### 5.10 选路时就跳过 Nimbus 的请求

本地不支持的参数会让请求直接转云，记录 `route_offload`，`reason` 为 `unsupported_local`。这包括强制工具调用、`parallel_tool_calls: false`、旧的 `functions` 或 `function_call` 字段，以及路由不支持的 `response_format`。带工具的请求要求本地路由声明 `supports_tools`。

默认仅支持文本格式。要启用 `json_object` 或带 `name` 和 `schema` 的 `json_schema`，先确认模型启用了 `supports_structured_output`，SGLang 能约束输出格式，Nimbus 的 `/router/state` 报告 `json_formats: true`，再在准入路由设置 `admission_json_formats: true`。

## 6. 观测

- 因退回而转云时，`route_offload` 的 `router` 为 `nimbus`，`reason` 是 Nimbus 给的 `decision`（`declined_at_arrival`、`declined_at_cutoff`、`declined_at_latest_start`、`declined_over_context`），外加 `ttft_left_ms` 和 Nimbus 的 `request_id`。
- 请求日志的 `_routing["offload"]` 写同一个 `reason`。
- 网关的 `request_id` 对应 Nimbus 的 `caller_request_id`，Nimbus 的 `request_id` 对应网关的 `engine_request_id`。
- `api_logs.ttft_ms` 从网关收到请求算起。

## 7. 验证

- 流式和非流式 chat、`/v1/messages` 都要验证获准、退回和无云端可用三种情况。另测输出前故障时两个入口的回退差异。
- 退回时引擎收到零次请求，获准时只发一次。收到 409、租约服务不可达、流中途失败和客户端断开时，分别核对失败分类、租约清理及其他并发请求的状态。
- 联调时核对 `elapsed_ms`、云端时间直线、首 token 及缓存计数。按请求 ID 对照网关的 `route_offload` 和 Nimbus 的决定，并确认客户端断开后引擎停止生成。

## 8. 未决问题

- `cloud_ttft` 是否改用实测的云端首 token 时间。
- 多台引擎时是否按 Nimbus 的负载选路。
- 远程部署 SGLang 时如何计入额外网络耗时。
