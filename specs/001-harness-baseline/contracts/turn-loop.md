# Contract: Turn 四阶段

**适用**: 任何 coding agent harness 实现。阶段名与语义是本基线的稳定契约；
目录结构、函数名可自由实现。

## 阶段顺序

```
assemble ──> model ──> tool ──> replay ──┬──> completed
                ^                        │
                └──────── 继续 ───────────┘
任意阶段 ──取消/失败──> cancelled / failed
```

`tool` 阶段在无工具调用时被跳过；`replay` 每轮恰好执行一次。

## 1. assemble

**输入**

- 会话历史（只读快照）
- 本轮用户意图（文本 + 可选附件）
- 预算账本（只读，含剩余额度）
- 工具目录（已按策略过滤）
- 上下文来源列表（项目规则、技能、记忆、环境事实）

**输出**

```
PromptSnapshot {
  fragments:    [ {source, stability, weight, content|ref, revision} ],
  tools:        [ ToolSpec ],
  intent:       {kind, constraints, acceptance},
  budget_ticket:{steps, tokens, wall_ms, cost},
  cache_plan:   {stable_prefix_hash, breakpoints}
}
```

**必须**

- 确定性：相同输入产出相同片段序列；时间/随机/遍历顺序由调用方注入。
- 隔离：单源失败产生 `ContextWarning`，不阻断。
- 预算：片段总权重 ≤ 剩余额度；超限必须记录压缩决策。
- 静态前缀字节稳定（除非对应来源 `revision` 变化）。

**禁止**：调用模型、执行工具、写会话状态、读取凭据明文。

## 2. model

**输入**：`PromptSnapshot`

**输出**

```
ModelOutcome {
  events:   [ TextDelta | ToolCallReady | Usage | StreamFinished ],
  tool_calls: [ {call_id, name, arguments, raw?} ],
  finish_reason: stop | tool_calls | length | error,
  usage: {input, output, cache_read?, cache_creation?}
}
```

**必须**

- 供应商 wire 差异只在本阶段之前的适配器内出现。
- 能力不支持时在装配期降级并提示，不在本阶段崩溃。
- 重试策略统一；副作用已发生后不得因重试重复执行。
- `length` 必须触发上下文压缩决策，而不是静默截断。

**禁止**：执行工具、修改会话历史、直接写持久化。

## 3. tool

**输入**：`tool_calls` + `ApprovalDecision` + 预算 + `ToolContext`

**输出**

```
ToolBatchResult {
  results: [ ToolResult ],       // 顺序与 tool_calls 对齐
  approval_events: [ ApprovalRequested | ApprovalResolved ],
  budget_delta: {tokens?, wall_ms, cost?}
}
```

**必须**

- 每个调用都产生开始/结束事件，结束事件含状态、耗时、截断标记。
- 错误以 `ToolResult.status=error` 回填，不抛穿循环。
- 有副作用调用必须先取得授权；授权消费原子且单次。
- 超时且可能已产生副作用 → `unknown`，进入待对账。
- 可并行调用必须由 `ToolSpec.parallel_safe` 显式允许。
- 取消令牌贯穿执行与等待。

**禁止**：调用模型、修改历史、绕过审批直接执行。

## 4. replay

**输入**：`ModelOutcome` + `ToolBatchResult`

**输出**

```
ReplayOutcome {
  new_messages: [ Message ],
  checkpoint?:  Checkpoint,
  termination:  continue | completed | failed(reason) | cancelled,
  next_budget:  BudgetLedger
}
```

**必须**

- 工具结果按 `call_id` 对齐回填，缺失结果补 `error`（不得静默跳过）。
- 只有本阶段可以写会话状态与检查点。
- 终止判定先于下一次 `assemble`；终态后不得再产生副作用。
- 写入检查点前必须确认：已消费授权、已落盘大输出、待对账清单完整。

**禁止**：副作用、模型调用、修改已发出的事件。

## 阶段间数据规则

1. 只传声明式值（可序列化、可比较、可回放）。
2. 不传回调、句柄、连接、锁、可变缓存。
3. 阶段内需要的服务一律经端口注入，不从全局取。
4. 任何"跨阶段共享可变状态"的需求，改成事件 + 下一阶段重新读取。
