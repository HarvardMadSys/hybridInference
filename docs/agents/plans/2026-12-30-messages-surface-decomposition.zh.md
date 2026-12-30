# Messages 执行切面拆解与协议边界收敛计划

- **日期**：2026-12-30
- **状态**：已实现（阶段 1–5 / PR 1–5 均已完成，待栈式 PR 合入 `dev` 后按 [AGENTS.md](../../../AGENTS.md) 第 8 节删除本计划记录）
- **关联设计记录**：
  - [可组合的 Hybrid Routing 设计](../specs/2026-09-14-composable-hybrid-routing-design.zh.md)
  - [接入 Nimbus：通过 Unix 套接字申请 SGLang 租约](../specs/2026-11-26-nimbus-admission-design.zh.md)
  - [Serving 顶层模块分包计划](2026-11-29-serving-module-layout.md)
  - [Routing 子系统边界指南](../../../apps/backend/routing/AGENTS.md)

## 1. 背景与目标

`#2595` 修复 `/v1/messages` 混合协议池容量/配额约束、预预留校验以及 Auto / 小请求改派后的 Nimbus 同模型转云后，[anthropic_messages.py](../../../apps/backend/serving/servers/routers/anthropic_messages.py) 增长至 6,795 行，其中 `_execute_messages_bound` 单函数达 2,407 行、持有 69 个外层 `cellvars`（流式生成器 `_run_messages_stream_gen` 隐式捕获 46 个外层变量，转云闭包 `_serve_on_cloud` 捕获 22 个，预预留校验 `_validate_and_narrow_for_routewise` 捕获 8 个）。同时，[batch/dispatch.py](../../../apps/backend/serving/batch/dispatch.py)、[experiments/runner.py](../../../apps/backend/serving/experiments/runner.py) 与 [experiments/shadow.py](../../../apps/backend/serving/experiments/shadow.py) 仍反向 import HTTP 路由模块 `serving.servers.routers.anthropic_messages`。

本计划在**零行为变更（不改协议语义、不改选路分布、不改计费与日志字段）**的前提下：

1. 固化网关 **“两套半执行链 + 四层资源所有权”** 边界，不做跨三协议的统一 `InferenceService.execute()` 或共用流式状态机；
2. 逐步消除 `_execute_messages_bound` 内的巨型闭包，以显式 `slots=True` 数据类表达阶段间状态；
3. 将脱离 FastAPI `Request` 的请求执行编排迁入 `serving/surfaces/messages/`，将无网络 I/O、无存储访问的纯协议处理迁入 `serving/protocols/anthropic/`，理顺 `routers / batch / experiments -> surfaces -> protocols & routing` 的单向依赖。

## 2. 必须保持的架构不变量

### 2.1 两套半执行链

- **Chat 执行链（`execute_chat`）**：服务 `/v1/chat/completions`、`/v1/completions`、Chat Batch，以及通过 `ChatOptions.delegated(...)` 委托执行的 [responses.py](../../../apps/backend/serving/servers/routers/responses.py)（`/v1/responses` 继续作为会话状态与协议转换薄层，不拆第三套独立执行引擎）。
- **Messages 执行链（`execute_messages`）**：服务 `/v1/messages`、`/anthropic/v1/messages`、Anthropic Batch、Playground 与 Experiments，保留原生 Anthropic 内容块（签名 `thinking`、`cache_control`、PDF / Citations、原生 `tool_use`）、独立 SSE 状态机以及混合池默认 `preserve_order` 选路分布。

### 2.2 四层资源生命周期所有权

| 资源类别 | 唯一所有者 | 关键模块 | 职责边界 |
|---|---|---|---|
| 账户侧并发、余额与账本 | `Serving` | [concurrency.py](../../../apps/backend/serving/servers/concurrency.py)、[quota.py](../../../apps/backend/serving/quota.py)、[spend_ledger.py](../../../apps/backend/serving/spend_ledger.py) | 用户并发限制、余额预检与后置结算入账副作用 |
| 路由快照与世代围栏 | `Routing Runtime` | [checkout.py](../../../apps/backend/serving/routing_runtime/checkout.py) (`BoundRequestExecution`) | 绑定单次请求可见的路由 Bundle，保证热更新期间在途请求归属一致 |
| 供应商选路、配额与重试 | `Routing` | `FixedRouter`、[nimbus.py](../../../apps/backend/routing/nimbus.py)、`RouteWiseRouter`、[backends_leaf.py](../../../apps/backend/routing/backends_leaf.py) | 选路决策、RouteWise 配额/并发槽预留释放、对冲、Nimbus 准入决策与健康反馈 |
| 引擎租约通信与生成进度 | `Adapter` | [nimbus_lease.py](../../../apps/backend/serving/adapters/nimbus_lease.py)、[openai_compat.py](../../../apps/backend/serving/adapters/openai_compat.py) | Unix 套接字租约申请、`sent()`、逐块 `observe()` Token 进度与 `complete()` |

## 3. 目标模块职责与分阶段 PR 路线

遵循 [Serving 顶层模块分包计划](2026-11-29-serving-module-layout.md) 约定：新建包 `__init__.py` 仅含模块说明文档，不做桶式重导出；`serving/protocols/` 下模块不触碰网络连接或数据库存储；所有迁入 `serving/surfaces/` 的模块从第一天起纳入 [test_error_redaction.py](../../../tests/unit/serving/servers/middleware/test_error_redaction.py) 的客户端错误脱敏 AST 扫描范围。

| 阶段 | 模块范围 | 目标 |
|---|---|---|
| **PR 1（已实现）** | [routewise_gate.py](../../../apps/backend/serving/surfaces/messages/routewise_gate.py) | 提取 `_validate_and_narrow_for_routewise` 与混合池排序/OpenAI 请求体预备辅助函数，以 `RouteWisePoolPlan` 取代无名 6 元组与 8 变量闭包；将 `serving/surfaces/` 纳入错误脱敏 AST 门禁 |
| **PR 2（已实现）** | [models.py](../../../apps/backend/serving/surfaces/messages/models.py)、[preparation.py](../../../apps/backend/serving/surfaces/messages/preparation.py)、[token_count.py](../../../apps/backend/serving/protocols/anthropic/token_count.py) | 隔离模型解析、会话身份提取、小请求改派、协议能力校验与不可变 `PreparedMessagesRequest` 快照 |
| **PR 3（已实现）** | [dispatch.py](../../../apps/backend/serving/surfaces/messages/dispatch.py) | 整理 Nimbus 本地准入、`_SpillCarry` 转云生命周期（消除 `_serve_on_cloud` 22 变量闭包）与 `MessagesDispatchBinding` |
| **PR 4（已实现）** | [sse_parser.py](../../../apps/backend/serving/protocols/anthropic/sse_parser.py)、[accumulator.py](../../../apps/backend/serving/protocols/anthropic/accumulator.py)、[streaming.py](../../../apps/backend/serving/surfaces/messages/streaming.py)、[settlement.py](../../../apps/backend/serving/surfaces/messages/settlement.py) | 拆分流式生成器（以 `MessagesStreamLedger` 消除 `_run_messages_stream_gen` 46 变量闭包）、SSE 帧聚合与结算日志 |
| **PR 5（已实现）** | [execution.py](../../../apps/backend/serving/surfaces/messages/execution.py)、[anthropic_messages.py](../../../apps/backend/serving/servers/routers/anthropic_messages.py) | HTTP 路由入口与 `execute_messages` 正式分离，消除 `batch` 与 `experiments` 对 HTTP 路由层的反向依赖 |

## 4. 经负责人批准的行为例外

“零行为变更”仅有以下一项例外，由负责人在评审中明确批准，属于错误脱敏收紧，不改变状态码、选路或计费：

- **PR 1：RouteWise 预预留定价校验的 `ValueError`**。`validate_and_narrow_for_routewise` 在 `require_source_pricing` / `require_reference_pricing` 抛出 `ValueError`（例如定价币种与记账币种不兼容、定价字段无法解析）时，`dev` 原先把 `str(exc)` 原样作为 400 错误正文返回给客户端，其中可能包含端点 ID 等内部定价配置文本。PR 1 改为先以 `logger.warning` 为运维记录原始异常，再返回 `scrub_error_for_user(exc, request_id, 400)`：状态码仍为 400，`rejection_error_code` 仍为 `None`，客户端只看到通用的 400 说明与请求 ID。[test_error_redaction.py](../../../tests/unit/serving/servers/middleware/test_error_redaction.py) 的 AST 门禁据此覆盖 `RouteWiseGateRefusal` / `_refused_plan` 的 `detail`，以及 `_messages_error` / `MessagesError` / `error_factory` / `_error_frame` 的 `message` 与 `error_type`。
