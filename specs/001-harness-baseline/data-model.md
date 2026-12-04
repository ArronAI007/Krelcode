# Data Model: Coding Agent Harness 基线

**Input**: [spec.md](./spec.md) | **Plan**: [plan.md](./plan.md)

约定：字段名是**概念名**，不绑定语言。`?` 表示可选；`→` 表示引用；"冻结"表示创建后不可变，
变化必须产生新对象（配合事件流与检查点）。

## 1. 实体

### Turn

| 字段 | 类型 | 约束 |
|---|---|---|
| `turn_id` | string | 全局唯一，冻结 |
| `session_id` | → Session | 必须存在 |
| `index` | int | 会话内单调递增，无空洞 |
| `phase` | enum `assemble/model/tool/replay` | 只按状态机迁移 |
| `status` | enum `running/completed/failed/cancelled/waiting` | 终态不可逆 |
| `termination_reason` | enum? | 终态时必填 |
| `budget` | → BudgetLedger | 四账本 |
| `started_at/finished_at` | timestamp | 由注入时钟产生 |

**不变量**：同一 `session_id` 下最多一个 `running` turn；`index` 唯一；终态后不再产生副作用。

### Session

| 字段 | 类型 | 约束 |
|---|---|---|
| `session_id` | string | 唯一、冻结 |
| `workspace` | → Workspace | 必须存在 |
| `format_version` | int | 落盘格式版本 |
| `last_event_seq` | int | 与事件日志一致 |
| `checkpoint` | → Checkpoint? | 最近一次已确认检查点 |

### Message

| 字段 | 类型 | 约束 |
|---|---|---|
| `role` | enum `user/assistant/tool/system` | — |
| `content` | text 或内容块列表 | 不含凭据 |
| `tool_calls` | list → ToolCall | 仅 assistant |
| `tool_call_id` | string? | 仅 tool，必须指向已存在的调用 |

**不变量**：`tool` 消息必须能对应到一个 `ToolCall`；历史顺序不可重排。

### ToolSpec

| 字段 | 类型 | 约束 |
|---|---|---|
| `name` | string | 全局唯一，稳定 |
| `description` | string | 面向模型，说明何时用/不用 |
| `parameters` | JSON Schema | 必须是对象类型 schema |
| `permission` | enum `read/write/exec/network` | 必填，无默认 |
| `parallel_safe` | bool | 默认 false |
| `source` | enum `builtin/mcp/skill/plugin` | 用于审计 |

### ToolCall / ToolResult

| 字段 | 类型 | 约束 |
|---|---|---|
| `call_id` | string | 唯一，冻结 |
| `name` | → ToolSpec.name | 必须已注册 |
| `arguments` | JSON 值 | 非法 JSON 保留原文并标记 |
| `status` | enum `ok/error/timeout/denied/unknown/cancelled` | 必须显式，禁止空 |
| `output` | text + 截断标记 + 落盘引用? | 超阈值必须落盘 |
| `duration_ms` | int | ≥0 |

**不变量**：`timeout` 且已产生副作用时状态必须是 `unknown`，不得改写为 `error` 后重试。

### ApprovalRequest / ApprovalGrant / GrantConsumption

| 实体 | 关键字段 | 约束 |
|---|---|---|
| Request | `request_id`、`action_digest`、`scope`、`summary`、`impact` | `action_digest` 由工具名 + 规范化参数生成 |
| Grant | `grant_id`、`scope`、`expires_at`、`single_use` | `single_use` 默认 true |
| Consumption | `grant_id`、`status`、`consumer_id` | 状态 `reserved/consumed/released` |

**不变量**：`grant_id` 对应消费记录唯一；同一 `grant_id` 永远只有一个 `consumed`；
`reserved` 必须有租约或超时回收；`expired`/`cancelled` 的批准不可复活。

### ContextFragment / ContextSnapshot

| 字段 | 类型 | 约束 |
|---|---|---|
| `source` | string | 可定位到来源（文件/技能/记忆/工具） |
| `stability` | enum `static/session/turn` | 决定压缩顺序 |
| `weight` | int | 预算估算；≥0 |
| `content` | text 或引用 | 大内容用引用 |
| `revision` | string? | 来源版本，用于判定前缀是否变化 |

**Snapshot 不变量**：片段顺序确定；`static` 前缀在相邻快照间字节一致，除非 `revision` 变化；
总权重不超过预算；超预算必须有压缩决策记录。

### SessionEvent

| 字段 | 类型 | 约束 |
|---|---|---|
| `seq` | int | 会话内单调递增，无空洞 |
| `type` | 事件类型 | 属于 8 个家族之一 |
| `occurred_at` | timestamp | 由注入时钟产生 |
| `trace_id/span_id/parent_span_id` | string | 支持端到端串联 |
| `payload` | 冻结对象 | 不含凭据；不含不可序列化句柄 |

**不变量**：事件一旦追加不可修改；回放只读；订阅者不得改变事件。

### Checkpoint

| 字段 | 类型 | 约束 |
|---|---|---|
| `session_id` | → Session | — |
| `upto_seq` | int | 最后一条已确认事件序号 |
| `state_digest` | string | 用于完整性校验 |
| `format_version` | int | 与 Session 一致 |
| `pending_side_effects` | list → ToolResult(`unknown`) | 恢复时进入待对账 |

**不变量**：恢复只能回到 `upto_seq`；`pending_side_effects` 不得自动重放。

### BudgetLedger

| 字段 | 类型 | 约束 |
|---|---|---|
| `steps_used/limit` | int | limit > 0 |
| `tokens_used/limit` | int | 含输入与输出 |
| `wall_ms_used/limit` | int | 单调 |
| `cost_used/limit` | decimal | 由定价表计算 |

**不变量**：任一 used > limit 时必须在**发起下一次模型调用前**终止；账本只增不减，
退回只发生在预留未消费时。

### ProviderProfile

| 字段 | 类型 | 约束 |
|---|---|---|
| `name` / `adapter_version` | string | 进入事件，便于归因 |
| `capabilities` | 能力位（tools/streaming/vision/cache） | 装配期读取 |
| `wire_config` | 不透明配置 | 不含凭据明文 |
| `credential_ref` | 引用 | 只在私有 store 解析 |

### Workspace

| 字段 | 类型 | 约束 |
|---|---|---|
| `root` | 路径 | 唯一，来自 layout |
| `writable_roots` | 路径列表 | 默认仅 `root` |
| `temp_root` | 路径 | 沙箱内可写 |
| `vcs` | 元数据? | 只读探测 |

## 2. 关系

```
Session 1─n Turn 1─n Message
Turn 1─n ToolCall 1─1 ToolResult
ToolCall n─1 ApprovalRequest 1─n Grant 1─0..1 Consumption
Turn 1─1 ContextSnapshot 1─n ContextFragment
Session 1─n SessionEvent
Session 1─1 Checkpoint
Turn 1─1 BudgetLedger
Session n─1 Workspace
Turn n─1 ProviderProfile
```

## 3. 状态机汇总

| 实体 | 迁移 | 禁止 |
|---|---|---|
| Turn | `running → waiting → running → completed/failed/cancelled` | 终态回退 |
| ToolResult | `ok/error/denied/cancelled` 直接终态；`timeout → unknown` | `unknown → 重试` |
| Approval | `requested → pending → approved/denied/expired/cancelled`；`approved → reserved → consumed/released` | `expired/cancelled → approved` |
| Checkpoint | 单调追加，`upto_seq` 只增 | 覆盖旧检查点导致回退 |
| Context | 每轮重建，不跨轮复用可变片段 | 修改已发出的快照 |

## 4. 校验规则（可执行）

1. 任何终态 Turn 的 `termination_reason` 必须属于枚举。
2. 任何 `tool` 消息必须能解析到 `ToolCall`。
3. 任何 `ToolResult.status == unknown` 必须出现在下一次 Checkpoint 的待对账清单。
4. 任何 `GrantConsumption.status == consumed` 的 `grant_id` 在全量记录中唯一。
5. `ContextSnapshot` 的静态前缀哈希与上一快照相等，或对应来源 `revision` 已变化。
6. `BudgetLedger` 任一 used 超过 limit 时，其后不得存在新的 `model` 事件。
7. 事件 `seq` 连续且单调；检查点 `upto_seq` 必须指向已存在事件。
8. 序列化后的任何实体不得包含凭据明文（用密钥扫描断言）。
