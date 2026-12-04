# Contract: 端口与依赖方向

**适用**: 任何实现。签名用伪代码表达，语言可用 Protocol / interface / trait 落地。

## 依赖方向

```
entrypoints / ui / webui / channel
        │  只依赖事件与命令契约
        v
    bootstrap  ──────────────┐
        │  唯一装配者         │
        v                     v
    session              runtime
        │                     │
        v                     │
  agent/turn ──contracts──> tools / safety / llm
        │                     │
        └──────> core <───────┘
```

硬规则：

1. `core` 不依赖任何上层。
2. `contracts` 只依赖 `core`；无 IO / 进程 / 网络 / 线程 / asyncio。
3. `agent` 与 `runtime` 互不 import。
4. `tools` 不 import `agent` / `session`；`safety` 不 import `tools`。
5. 只有 `bootstrap` 同时认识两侧。

## 端口

### LLMProvider

```
interface LLMProvider {
  name: string
  adapter_version: string
  capabilities: { tools, streaming, vision, cache }

  stream(messages: Message[], tools: ToolSpec[], options): Iterator[LLMEvent]
}
```

- 事件：`TextDelta` / `ToolCallStarted` / `ToolCallArgumentsDelta` / `ToolCallReady` /
  `Usage` / `StreamFinished`。
- `finish_reason` 规范化为 `stop | tool_calls | length | error`。
- usage 规范化；拿不到就留空，不得伪造。
- 非法 JSON 参数：保留原文，由 tool 阶段转成结构化错误。

### ToolRuntime

```
interface ToolRuntime {
  catalog(context): ToolSpec[]
  invoke(spec: ToolSpec, args: JSON, ctx: ToolContext) -> ToolResult
}
```

- `invoke` 不抛业务异常；所有失败映射为 `ToolResult.status`。
- `ToolContext` 含工作区、取消令牌、审批端口、事件端口、输出端口；不含模型与历史。
- 同一 `call_id` 重复 invoke 必须幂等或显式返回"已执行"。

### ApprovalPort

```
interface ApprovalPort {
  decide(request: ApprovalRequest) -> Decision   // allow_once | allow_scope | deny | pending
  await(request_id, timeout, cancellation) -> Decision
  reserve(grant_id, consumer_id) -> Reservation | Conflict
  commit(grant_id) -> Consumption
  release(grant_id) -> Consumption
}
```

- `reserve` 必须原子；并发只允许一个成功。
- `await` 必须可被取消、超时、上游死亡唤醒。
- 无持久化 store 时用进程内实现，语义不变。

### EventSink

```
interface EventSink {
  emit(event: SessionEvent): void
  subscribe(filter, handler): unsubscribe
}
```

- 分发不得因订阅者异常而中断主链。
- 队列有界；丢弃计数可观察。
- 事件不可变；emit 后不得修改。

### SessionStore

```
interface SessionStore {
  append(session_id, events: SessionEvent[]) -> last_seq
  load(session_id, from_seq) -> Event[]
  write_checkpoint(checkpoint) -> void
  latest_checkpoint(session_id) -> Checkpoint?
}
```

- `append` 必须保证序号连续；并发追加由实现串行化。
- 不包含业务规则（压缩、对账策略在 session 层）。
- 格式带版本；不兼容时给出迁移提示。

### Clock / IdSource

```
interface Clock { now(): timestamp }
interface IdSource { new_id(prefix): string }
```

- 契约层与纯函数不得直接取系统时间/随机数。
- 测试注入固定时钟即可获得确定性。

### WorkspacePort

```
interface WorkspacePort {
  resolve(path) -> absolute_path
  within_writable(path) -> bool
  detect_conflict(path, expected_revision) -> Conflict?
}
```

- 路径解析唯一实现；越界写入必须拒绝并产生事件。
- 冲突检测用于"外部修改后不得盲写"。

### ProcessPort

```
interface ProcessPort {
  run(argv, timeout, output_limit) -> {exit_code, stdout, stderr, truncated}
  spawn(argv) -> handle {poll, kill, output}
}
```

- 必须使用容错解码（`errors="replace"` 语义）。
- 超时必须返回可判定状态；后台进程必须可终止。

### BudgetPort

```
interface BudgetPort {
  reserve(turn_id, estimate) -> ticket | Exhausted
  commit(ticket, actual) -> Ledger
  release(ticket) -> Ledger
}
```

- 四类预算统一记账；超限发生在发起模型调用之前。
- 账本只增；退回只发生在未消费的预留。

## 测试替身要求

替身必须满足被替换端口的完整契约，包括：

- 接受端口声明之外的可选参数（不得因签名更窄而让调用方特判）；
- 支持取消与超时；
- 失败时返回契约定义的错误状态，而不是抛异常；
- 不依赖真实网络、时间、文件系统（除显式传入的临时目录）。
