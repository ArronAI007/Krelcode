# Contract: 工具声明与审批

## 1. 工具声明

```
ToolSpec {
  name: string                  // 全局唯一、稳定、小写下划线
  description: string           // 何时用 / 何时不用 / 输出形态
  parameters: JSONSchema        // 顶层必须是 object
  permission: read | write | exec | network
  parallel_safe: bool           // 默认 false
  timeout_ms?: int
  output_limit?: int
}
```

规则：

1. `permission` 必须显式声明，没有默认值；声明不足视为实现缺陷。
2. 参数 schema 必须能在无模型环境下被校验器执行。
3. `description` 必须包含一次反例（何时不要用），否则模型会过度调用。
4. 扩展工具（MCP / 技能 / 插件）与内置工具同构，不得有旁路。
5. 工具实现只依赖 `ToolContext` 与端口，不依赖会话、历史、模型。

## 2. 基线内置工具

| 工具 | 权限 | 关键约束 |
|---|---|---|
| `read_file` | read | 带行号；大文件截断并提示范围 |
| `write_file` | write | 全量覆盖；父目录缺失时显式创建；写前冲突检测 |
| `edit_file` | write | 唯一匹配；未找到 / 多处匹配必须可区分；保留缩进与换行 |
| `run_command` | exec | 超时、输出上限、退出码、容错解码；后台可查询/终止 |
| `grep` | read | 结构化匹配结果；跳过二进制与忽略目录 |
| `glob` | read | 稳定排序；结果上限 |

## 3. 审批判定顺序

```
1. 工具未注册 / 参数非法        -> denied（不进入审批）
2. 动作命中显式拒绝规则          -> denied
3. 权限为只读                    -> auto_allowed（仍发事件）
4. 命中允许规则（带作用域）      -> auto_allowed（记录 rule_id）
5. 其余副作用动作                -> pending
```

关键点：**只读也要发事件**，否则无法解释"为什么没有弹审批"。

## 4. 审批状态机

```
requested
  ├─ auto_allowed
  ├─ denied
  └─ pending ──approve──> approved ──reserve──> consumed
        │                     │                 └─> released（执行失败/取消）
        ├─ deny ──> denied
        ├─ timeout ──> expired
        └─ cancel / upstream dead ──> cancelled
```

不变量：

1. `reserve` 原子：并发只有一个成功，其余收到 `conflict`。
2. `consumed` 的 `grant_id` 全局唯一；复用即缺陷。
3. 迟到的批准不得生效；`expired` / `cancelled` 不可复活。
4. 无持久化 store 时使用进程内实现，规则语义不变。
5. 授权作用域至少包含：工具名 + 动作指纹 + 会话；跨会话复用必须显式重新授权。
6. 执行开始后才取消：已消费的授权不退回（副作用可能已发生），但必须记录。

## 5. 审批请求载荷

```
ApprovalRequest {
  request_id: string
  tool: string
  action_digest: string        // 工具名 + 规范化参数 的稳定哈希
  summary: string              // 一句话：将要做什么
  impact: {                    // 影响面
    paths?: string[],
    commands?: string[],
    network?: bool,
    reversible?: bool
  }
  suggested_rule?: {           // 可持久化规则建议
    scope: string,
    ttl?: string
  }
}
```

要求：

- `summary` 必须让非作者也能判断风险（不要只写"运行命令"）。
- `impact` 必须来自实际参数，不得是模板占位。
- 凭据、完整环境变量不得出现在载荷中。

## 6. 结果状态

| 状态 | 含义 | 是否可重试 |
|---|---|---|
| `ok` | 成功 | 不重试 |
| `error` | 明确失败，无副作用 | 可重试（由模型决定） |
| `denied` | 未获授权 | 需重新审批 |
| `timeout` | 超时且确定无副作用 | 可重试 |
| `unknown` | 超时/中断但可能已产生副作用 | **不可自动重试**，进入对账 |
| `cancelled` | 用户取消 | 不可重试 |

## 7. 测试断言清单

1. 只读工具不触发审批，但产生 `auto_allowed` 事件。
2. 写工具在批准前不改变文件系统。
3. `allow_once` 第二次调用仍进入审批。
4. 并发消费同一授权只有一个成功。
5. 审批等待中杀死上游，等待在超时内返回 `cancelled`。
6. 拒绝后工具结果 `status=denied`，且不产生副作用。
7. 超时且副作用未知时状态为 `unknown`，检查点待对账清单包含该调用。
