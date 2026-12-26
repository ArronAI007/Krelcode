# 平坦多代理协作评估（Flat Multi-Agent Evaluation）

本文是一份**设计评估**，不是实现规格：回答"要不要让同层子代理（siblings）直接协作、
如果要该怎么做、代价是什么、什么时候才值得做"。结论先行：**短期维持现状（方案 A），
只有在主代理转发成为可观测瓶颈时才考虑方案 B**。

## 1. 问题

Krelcode 现在是"单主代理 + 单层子代理"的**树形**编排：

```text
主代理（root turn）
  ├── 子代理 a1（独立 AgentLoop / history / ToolRegistry / child EventBus）
  ├── 子代理 a2
  └── 子代理 a3
```

- 父子边：`spawn_agent` / `wait_agent` / `agent_read` / `send_to_agent` / `get_agent_feed`
  / `pause_agent` / `resume_agent` / `kill_agent` / `list_agents`
  （`src/krelcode/scheduling/subagent/tools.py`、`action_tools.py`）。
- 子代理之间**没有**共享任务板、没有兄弟消息通道、看不到彼此的 id/feed。
- 嵌套被硬拒绝：`src/krelcode/scheduling/subagent/limits.py::assert_no_nesting`（定义期 + 派生期双重校验）。
- 有 `PlanControl` DAG + `LocalWorkflowRunner`（`src/krelcode/contracts/plan.py`、
  `src/krelcode/scheduling/runtime/execution/workflow_runner.py`）做"节点间依赖"编排，
  但那是**确定性任务图**，不是对等 agent 的交互式协作。
- 跨进程/远程协作已有 A2A gateway（`src/krelcode/scheduling/gateway/a2a.py`）。

"平坦多代理协作"指把树改成**同一层多 agent 平等协作**：共享任务板、兄弟间消息/交接、
共享范围约束与结果汇聚，主代理只做最终验收。

## 2. 对照（置信度口径见 `docs/agent-architecture-comparison.md`）

| 能力 | Claude Code | Pi | Krelcode 现状 |
|---|---|---|---|
| 子代理独立上下文 | 有（Task 工具）（`证据：公开资料 \| 置信度：高`） | 有（扩展式 subagent） | 有（`subagent/manager.py`） |
| 嵌套子代理 | 公开资料未见支持（`证据：推断 \| 置信度：中`） | 无公开支持 | 明确拒绝（`assert_no_nesting`） |
| 兄弟间直接通信 | Agent Teams：共享任务列表 + 互相通信（`证据：公开资料 \| 置信度：中`） | 无 | 无（只能经主代理转发） |
| 共享任务板 | Agent Teams 形态（`证据：公开资料 \| 置信度：中`） | 无 | 无（有 PlanControl 静态 DAG，不是动态板） |
| 多任务并发/恢复 | 单会话调度为主（`证据：推断 \| 置信度：中`） | 轻量进程内 | `LocalTaskRuntime`（排队/租约/检查点/恢复） |
| 跨进程协作 | 无公开内建 | 无 | A2A gateway |

## 3. 现状基线的优劣势

**已覆盖（约 80% 场景）**：主代理拆分独立子任务、后台并行、独立上下文、按角色限定工具与权限、
`send_to_agent` 追加指令/纠正、`get_agent_feed` 读增量、暂停/恢复/终止、worktree 并行写隔离、
统一并发上限（`max_concurrency=2` / `max_subagents=8` / `max_orchestration_concurrency`
推导为 `max_concurrency+2`）。

**缺口**：

1. 主代理是唯一汇总点：子任务间依赖要靠主代理轮询/转发，多几轮事件与 token。
2. 没有动态任务板：不能"先到先认领"或中途重分配；`PlanControl` 是需要预先写好的静态图。
3. 兄弟之间不可见：A 的产出无法直接交给 B，只能经父级上下文/文件系统间接交接。

## 4. 方案选项

### 方案 A：维持现状 + 父级转发（推荐，短期）

- **机制**：不改架构；改善指引与可观测——主代理用 `wait_agent`/`get_agent_feed` 聚合结果，
  用 `send_to_agent` 下发后续约束；多步骤依赖优先用 `PlanControl` + `LocalWorkflowRunner`
  （已有依赖策略 `all_success` / `all_terminal` / `any_success` 与检查点复用）。
- **代码面**：无新增模块。
- **成本**：多几轮父级上下文往返（token/延迟）；对"需要动态重分配"的场景表达力不足。
- **风险**：低。
- **不变量**：零改动，完全兼容。

### 方案 B：进程内共享任务板 + 兄弟消息（待证据）

- **机制**：
  - 新增受控端口（示例名）`SharedTaskBoardPort`：同一父级下的所有子代理可认领/更新任务项，
    任务项带状态、依赖、范围与 owner；写入走事件（可观测/可审计）。
  - 兄弟消息通过任务板或受控 mailbox 传递，仍经父级授权范围约束。
  - **继续禁止嵌套**：子代理不得获得 `spawn_agent`；任务板是"兄弟协作"，不是第二层派生。
  - 每个任务/消息都是可超时、可取消、可失败的等待（宪法原则 V）。
- **需要新增/改动的落点（概念级）**：
  - `contracts/`：任务板项、认领/释放、消息的纯 DTO 与端口协议（只放 DTO + 纯函数）。
  - `subagent/`：协作会话状态与工具（如 `board_claim` / `board_update` / `send_to_sibling`），
    受 `authority`/`tool_scope` 收窄。
  - `runtime/`：把任务板生命周期挂到 `RuntimeTask`/检查点，保证恢复语义可解释。
  - `bootstrap`：唯一装配根注入；默认关闭，通过配置/profile 显式开启。
- **成本**：中等偏大——新增 contracts、可恢复状态、审计与测试门禁；默认体验复杂度上升。
- **风险**：中高——需要避免：
  1. 权限放大（兄弟交换不能绕过 `AuthorityEnvelope`/tool allowlist）；
  2. 共享状态变成新的挂起点（必须全部有超时/取消/上游死亡传播）；
  3. 并发与预算失控（受同一 `OrchestrationLimiter` 与预算门约束）；
  4. 审批/沙箱继承被破坏（子代理审批与 Sandbox 继承父级）。
- **不变量检查**：需过分层依赖白名单、契约纯度、阶段归属（`architecture/turn_phases.toml` 不新增跨阶段边）、
  单一组装根、基线棘轮（新文件 ≤800 行）。

### 方案 C：经 A2A gateway 做协作（已有能力，不新增进程内模型）

- **机制**：把兄弟代理当远程 agent，通过 A2A Agent Card/Task/Artifact 通信
  （`src/krelcode/scheduling/gateway/a2a.py`）。
- **优点**：不引入进程内共享状态；可跨进程。
- **代价**：序列化/持久化开销，通信模型偏任务协议而非低延迟交互；对同进程兄弟是过度设计。
- **不变量**：不触碰嵌套/分层边界，但会提升协议复杂度。

### 方案 D（否决）：放开嵌套

直接放开子代理再派生，最省事但会导致并发爆炸与权限/预算/审批语义层层继承失控，
且违反 `assert_no_nesting` 的护栏意图——**明确不做**。

## 5. 不变量检查表（任何方案都必须满足）

| 检查项 | 要求 |
|---|---|
| 嵌套 | 任何方案都不得让子代理获得 `spawn_agent` |
| 分层依赖 | 只经 `contracts` 端口；`agent ⇏ runtime`、`runtime ⇏ agent`；`tools`/`safety` 白名单 |
| 契约纯度 | 新增 contracts 仅 DTO + 纯函数（无 IO/时钟/随机） |
| 单一组装根 | 共享状态/端口只在 `bootstrap` 注入；默认关闭 |
| 权限收窄 | 子代理权限/工具/MCP 相对父级只收窄；审批与 Sandbox 继承父级 |
| 并发/预算 | 受 `OrchestrationLimiter`（事件唤醒）与任务预算门约束 |
| 失败可见 | 板/消息的等待必须有超时、取消与上游死亡传播；观测失败要告警而非静默 |
| 可恢复 | 共享板状态与 `RuntimeTask`/检查点可对应；未知副作用进入对账 |
| 观测 | `/agents` 与 Web live status 能显示协作状态（复用编排占用快照的既有模式） |

## 6. 推荐与升级判据

**推荐**：

1. **现在做 A**：把"跨子任务依赖请用 `PlanControl`/workflow 或父级 `wait_agent` 转发"
   写进 `docs/user-mechanisms.md` 与 `spawn_agent` 的 `when_not_to_use` 指引（如有需要）。
2. **B 的准入证据（满足任两条才立项）**：
   - 实际任务日志中，父级因等待子代理而空转的 turn 比例 > 20%；
   - 出现必须"先到先认领"或"中途重分配"的重复失败案例；
   - 子代理间传递的数据量/轮次导致 token 成本显著高于预期；
   - 用户/企业场景明确要求同层协作（如多 agent 并行重构同一模块）。
3. 若立项，按方案 B 设计并单独开规格，先写 `contracts` 端口与失败/恢复语义，再写实现；
   默认关闭，用 profile 显式开启，复用现有观测与并发上限。
4. C 只在跨进程/远程协作需求出现时考虑；D 始终否决。

## 7. 非目标

- 不改变主循环阶段划分与 turn 语义。
- 不改变子代理"不参与任务恢复（best_effort，sidechain 可回看）"的既有约定；
  若 B 需要可恢复协作，必须显式设计并更新该约定与文档。
- 不在本轮新增任何代码或默认开启行为。
