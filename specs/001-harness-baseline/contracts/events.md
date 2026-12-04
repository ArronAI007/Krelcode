# Contract: 事件模型

**适用**: 所有实现。事件是唯一可观察真相；UI、审计、指标、回放只消费事件。

## 通用字段

每个事件必须包含：

| 字段 | 说明 |
|---|---|
| `seq` | 会话内单调递增，无空洞 |
| `type` | 家族 + 具体类型，稳定 |
| `occurred_at` | 注入时钟提供 |
| `trace_id` / `span_id` / `parent_span_id` | 端到端串联 |
| `payload` | 冻结对象，可序列化，无凭据 |

规则：

1. 事件不可变；追加后不得修改。
2. 订阅者异常隔离，计数可观察。
3. 队列有界，丢弃有计数。
4. 同一 `call_id` 的开始/结束必须配对。
5. 事件顺序即因果顺序；回放不得重排。

## 家族与必备事件

### run

| 事件 | 载荷 |
|---|---|
| `RunStarted` | `run_id`、`user_input`、`session_id` |
| `RunFinished` | `status`、`termination_reason`、`duration_ms` |

### turn

| 事件 | 载荷 |
|---|---|
| `TurnStarted` | `turn_id`、`index`、`budget_limit` |
| `TurnPhaseChanged` | `turn_id`、`phase`、`reason` |
| `TurnCompleted` | `turn_id`、`status`、`termination_reason` |

### step

| 事件 | 载荷 |
|---|---|
| `StepStarted` | `turn_id`、`step` |
| `StepCompleted` | `step`、`duration_ms`、`outcome` |

### model

| 事件 | 载荷 |
|---|---|
| `TextDelta` | `text` |
| `ToolCallStarted` | `call_id`、`name` |
| `ToolCallArgumentsDelta` | `call_id`、`delta` |
| `ToolCallReady` | `call_id`、`arguments`、`raw?` |
| `Usage` | `input`、`output`、`cache_read?`、`cache_creation?` |
| `StreamFinished` | `finish_reason`、`provider`、`adapter_version` |

### tool

| 事件 | 载荷 |
|---|---|
| `ToolCallStarted` | `call_id`、`name`、`args_digest` |
| `ToolCallCompleted` | `call_id`、`status`、`duration_ms`、`truncated`、`output_ref?` |
| `ToolCallDenied` | `call_id`、`reason`、`scope` |

### approval

| 事件 | 载荷 |
|---|---|
| `ApprovalRequested` | `request_id`、`action_digest`、`scope`、`summary`、`impact` |
| `ApprovalResolved` | `request_id`、`decision`、`rule_id?`、`latency_ms` |

`decision` 必须区分：`allow_once` / `allow_scope` / `auto_allowed` / `deny` / `expired` / `cancelled`。

### context

| 事件 | 载荷 |
|---|---|
| `ContextAssembled` | `fragments[]`、`total_weight`、`budget`、`stable_prefix_hash` |
| `ContextCompressed` | `strategy`、`dropped[]`、`before/after_weight` |
| `ContextWarning` | `source`、`error_code`、`message` |

### state

| 事件 | 载荷 |
|---|---|
| `CheckpointWritten` | `upto_seq`、`format_version`、`state_digest` |
| `TaskRecovered` | `upto_seq`、`pending_side_effects[]` |
| `SubscriberFailed` | `subscriber`、`error_code`；实现也可用 `ErrorClassified(code="subscriber_failed")` 承载 |

## 事件到渲染

任一前端必须能仅凭事件序列重建：

1. 用户输入与最终答复；
2. 每次工具调用的名称、参数摘要、状态、耗时；
3. 每次审批请求与决策；
4. 上下文告警与压缩决策；
5. 终止原因。

无法从事件重建的信息，说明事件模型缺字段，必须补事件而不是让前端读内部状态。

## 禁止

- 事件里放凭据、完整环境变量、不可序列化句柄。
- 用日志替代事件（日志可以丢，事件不能丢）。
- 在事件回调里执行副作用或阻塞等待。
- 同一语义在不同家族用不同字段名。
