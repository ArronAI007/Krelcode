# 一次请求的生命周期

从"用户敲一行字"到"任务完成"的完整链路。目的是回答两类问题：

- **发生了什么**：某个行为（审批、预算、工具、验收）在链路的哪一段产生；
- **该改哪里**：想改某个能力时，正确的最小落点在哪。

> 适用范围：REPL / headless / SDK / Web 控制台共用同一条主链，差异只在第一段（前端）和最后一段（渲染）。

---

## 1 总览

```
前端            REPL/TUI · headless · SDK(stream-json) · IDE · 飞书/AG-UI · Web 控制台
                 │   只消费事件流，不直接持有 AgentLoop
会话/查询        SessionController → AgentRuntime.start_query → QueryEngine → RuntimeTask
                 │   提交任务，换回 QuerySession（有界事件流）
Harness turn     LoopRunner 五阶段事件：prepare → model → act → observe → verify
                 （目录四阶段；映射见 §3）
                 │   纯语义，只依赖端口：LLMProvider / ToolPool / ApprovalPolicy / EventBus
Runtime          LocalTaskRuntime（排队/租约/fencing/检查点/恢复）· EnvironmentPool · Sandbox
                 │
旁路             EventBus → Recorder · Observability · Telemetry · Audit · AutoCommit
```

硬约束（架构闸门守护，`tests/test_architecture.py`）：

| 约束 | 含义 |
|---|---|
| `agent` ⇏ `runtime` | harness 不 import 执行器；只能经 `contracts` 端口说话 |
| `runtime` ⇏ `agent` | 执行器不知道 harness 内部结构 |
| `contracts` 纯 | 无 IO / 进程 / 网络 / asyncio（`tests/test_contracts_purity.py`） |
| `bootstrap` 唯一装配者 | 只有它同时认识两侧并注入端口 |

---

## 2 七个阶段

| # | 阶段 | 关键代码 | 做什么 |
|---|---|---|---|
| 1 | 启动装配 | `bootstrap/application_builder.py`（6 个 stage） | 分层配置 → 审批/输入 broker → sandbox/策略/MCP/任务运行时/环境池/观测 → 上下文 → 扩展/Skills/MCP 工具 → session 服务 |
| 2 | 输入 | `ui/conversation_host.py`、`ui/command_dispatch.py` | 三队列（raw input / action / job 通知）；斜杠命令**不进模型** |
| 3 | 会话 | `session/controller.py::start_query` | 组装 `SessionPrompt`，做单飞与归属校验后交给 harness |
| 4 | 提交任务 | `agent/turn/entry/runtime.py::start_query` → `agent/turn/entry/query.py::QueryEngine` | 先订阅事件再提交 `RuntimeTask`，返回 `QuerySession` |
| 5 | 执行单元 | `runtime/execution/task_runtime.py` | 排队、并发上限、租约与 fencing、超时、取消、检查点、恢复 |
| 6 | Turn 循环 | `agent/turn/replay/loop_runner.py`（`TurnLoopRunner`） | prepare/model/act/observe/verify，含预算门与扩展生命周期点 |
| 7 | 收尾 | 验收端口 + `session/recorder.py` + 旁路订阅者 | 最终状态提交、事件落盘、观测结束、memory 候选、auto-commit |

启动期还有一条安全提示：`--sandbox-backend auto` 找不到 OS 级后端时会回退
`static`，此时打印 `[sandbox] 已降级: requested=auto effective=static ...` 并发出
`SandboxDegraded` 事件；显式指定 `seatbelt` / `bubblewrap` 但不可用则 fail-closed。
判据在 `safety/sandbox_degradation.py`，由 `tests/test_sandbox_degradation.py` 守护。

启动期有两条硬校验，早于任何模型调用：`AgentContract` 预检，以及**持久化任务状态可恢复性**（`bootstrap/application_stages/task_state_guard.py`）。后者给出可执行提示而不是 traceback，见 `krelcode doctor --migrate-task-state`。

---

## 3 Turn 的五阶段

`LoopPhase`（`contracts/loop.py`）：`prepare → model → act → observe → verify`，另有 `waiting / completed / failed`。

**两套阶段名不是矛盾，而是粒度不同**：目录按"数据边界"切四段，`LoopPhase` 按"可观测步骤"切五段。
两者用下面这张表固定衔接，新增代码只能按此映射归属，不得再引入第三套命名。
单一来源：目录 = [`architecture/turn_phases.toml`](../architecture/turn_phases.toml)，
枚举 = [`contracts/loop.py`](../src/krelcode/contracts/loop.py)，本表是两者之间唯一的转换说明。

| 目录阶段（数据边界） | LoopPhase（事件/指标） | 说明 |
|---|---|---|
| `assemble` | `prepare` | 装配上下文、工具边界与预算 |
| `model` | `model` | 一次模型调用 |
| `tool` | `act` + `observe` | 执行与结果应用共享同一份执行上下文，不拆目录 |
| `replay` | `verify` | 结果回填后判定是否继续/验收 |
| `entry` | —— | 进程级编排，不属于任何单一阶段 |

| 阶段 | 关键模块 | 只做这些 |
|---|---|---|
| prepare | `context_turn.py`、`agent/prompt/`、`tool_pool.py`、`budget_control.py`、`reminders.py`、`steering` | 装配本轮上下文与提示词、确定工具边界、预算门 |
| model | `model_turn.py`、`gateway_route_turn.py`、`routing/` | 一次模型调用 + 流式事件 + 路由证据 |
| act | `tool_turn.py`、`approval_runtime.py`、`side_effect_runtime.py` | 校验 → 审批 → 执行；只读并发、写串行 |
| observe | `tool_result_application.py`、`tool_result_redaction.py`、`tool_result_metadata.py` | 脱敏、大输出落盘、回填历史、microcompact |
| verify | `acceptance*.py`、`verification*.py`、`verification_chain.py` | 每个 step 先做确定性 L1 `fact.grounding`；高风险声明/冲突/低置信度/长链检查点按需 L2 非权威校验；完成阶段 L3 acceptance/verifier 做最终权威裁决 |

每个阶段前后都有 `ExtensionLifecyclePoint`（`MODEL_BEFORE/AFTER`、`ACTION_BEFORE`、`STATE_COMMIT`、`VERIFY_BEFORE` …），扩展可以短路并给出终止原因。`ProgressMonitor` 在停滞/重复失败时给出恢复决策。

`AgentLoop`（`agent/turn/entry/loop.py`）只做编排，机制在具体执行器里：

```
_llm_turn()            → ModelTurnExecutor（提示词装配 + provider 流式协议）
_apply_tool_results()  → ToolBatchExecutor（审批 + ExecutionRuntimeRouter）
_evaluate_acceptance() → AcceptanceEvaluatorPort
```

工具执行路由：`ExecutionRuntimeRouter`（`tools/runtime/router.py`）按 `ToolIntent.runtime` 分到 `Local / MCP / Sandbox / Remote` 四个 runtime。

---

## 4 一条请求的时序

```
 1  用户输入            ConversationHost 判定为 PROMPT（命令走 handler，不进模型）
 2  会话层              SessionController.start_query → AgentRuntime.start_query（单飞）
 3  前置校验            task/session 归属、sandbox binding、环境契约 → 不满足即 fail-closed
 4  提交                QueryEngine 订阅 EventBus 后 submit(RuntimeTask, LoopTurnExecutor)
 5  调度                LocalTaskRuntime：排队 → 租约 → 绑定环境/工作区（fencing token）
 6  prepare            规则+记忆+工作区文件 → ContextAssembler → PromptAssembler → 工具池边界 → 预算门
 7  model              ModelTurnExecutor → LLMGateway（路由/降级/重试/计费）→ provider 流式响应
 8  act                有 tool_calls → TurnToolPool → 审批（grant 单次消费）→ Router → 工具
 9  observe            结果脱敏/落盘 → 回填历史 → microcompact → 回到 6
10  verify             模型不再要工具 → 验收证据 + 验证链 → completed / 继续 / partial
11  收尾               最终状态提交；recorder / 观测 / 审计 / telemetry / auto-commit 各自落盘
```

运行时约束：同一 `AgentRuntime` 不允许并发两轮（`is_running` 时直接 `RuntimeError`，
**含收尾超预算停在 `CANCELLING` 的窗口**）；事件流有界，慢消费者不会拖住 turn——
可重建事件（流式增量/进度）丢弃并计数，不可重建事件转入待补发队列或靠
`read_events(after_sequence)` 补齐。

子代理执行路径（与主任务同一条闸门）：`spawn` 构造 `RuntimeTask`（`task_id = agent_id`、
`parent_task_id` 指向父任务）→ `LocalTaskRuntime.submit` 排队/准入 → 运行 → 终态。
因此级联取消（`cancel()` 按 `parent_task_id` 收集未终态子任务）与持久任务状态**自动复用**；
`children_pending` 由 `parent_task_id` **派生**（不落盘），父任务终态后仍可读，子代理全部
终态后归零。没有注入运行时端口时（SDK/单测）回落旧路径，并标注 `orchestrated=false`。
编排总上限默认 `max_concurrency + 2`（`0` 表示显式不设上限，启动提示会说明）；
准入按类分档：用户任务 ≤ `max_concurrency`、子代理 ≤ `max_subagents`（`[runtime]` 可配）、
合计 ≤ 总上限；总上限显式设为 0（不设）时，实际上限取"两类之和"。
子代理**不得再派生**（最多一层）：定义里声明 `spawn_agent` 会在派生期报错且不占槽。

输入队列：`steering`（本轮内、安全点合并）与 `follow_up`（本轮后、仅 `completed` 自动发送）
是两个显式意图，`failed`/`cancelled` 时都不自动重放；未送达的会在收尾时**归还**到输入队列
（插回队首保持顺序），`follow_up` 等 `/send-pending` 确认。

会话历史 = entry 投影：会话 `.jsonl` 里 `type:"entry"` 记录是**唯一事实来源**，
追加后不可修改。压缩、打断修复、回退都是"再追加一条"（`compaction` / `repair` / `rewind`），
不再就地改写历史。两种视图：`model`（发给 provider，应用压缩/修复/回退）与
`raw`（全部原文，`/history --raw` 可看，导出默认用它）。载入优先用 entry 投影，
`history` 快照只作兼容；`loop.history` 是模型视图缓存，不是真相。

可观测：`/status`（REPL）、`daemon status` 的 `runtime` 键、`krelcode doctor --runtime`
输出**同一份**运行时快照（字段与单位一致）：任务/排队、租约、公平性、子代理槽、
事件投递失败、事件流降级、容量压力、待对账。没有 live 运行时（doctor）时报
`source=persisted`，内存段显式 `unavailable`，不伪造 0。

收尾与恢复：取消收尾有 `cancel_finish_budget_seconds` 预算，超预算时任务停在
`CANCELLING` 并写 `pending_reconcile` 证据由 reconciler 收口；载入会话时先做历史协议修复
（缺配对 tool 结果 → 只截尾部并报告丢弃条数），再发首个请求。

终止原因（`LoopTerminationReason`）：`completed`、`budget_exhausted`、`max_steps`、`loop_detected`、`no_progress`、`acceptance_failed`、`policy_denied`、`cancelled`、`timed_out`、`failed`。

其中 `partial_delivery` 不是终止原因而是预算耗尽时的交付决策（`_budget_partial`）。

---

## 5 想改 X → 动哪里

| 想改的东西 | 落点 | 不要碰 |
|---|---|---|
| 提示词内容/顺序 | `agent/prompt/`、`agent/context/` | 不要在 `LoopRunner` 里拼字符串 |
| 多一步工具调用策略 | `agent/turn/tool/tool_pool.py`、`agent/turn/tool/tool_governance.py` | 不要在 `model_turn` 里过滤 tool_calls |
| 新增一个内置工具 | `tools/builtin/`（实现）+ `tools/registry.py`（注册）+ `contracts/tool.py`（schema） | 不要在 `agent/turn` 里直接执行工具 |
| 审批策略 | `safety/policy.py`、`safety/rules.py`（链路见 [approval-chain.md](approval-chain.md)） | 不要在工具实现里判断要不要审批 |
| 一个新的扩展生命周期点 | `contracts/extensions.py` + `loop_runner._extension` 调用点 | 不要给 `AgentLoop` 加返回值传递链 |
| 一个新的 UI/观测消费者 | 订阅 `EventBus`（参考 `session/recorder.py`） | 不要在 turn 里回调 UI |
| 任务排队/并发/恢复 | `runtime/execution/task_runtime*.py` | 不要在 harness 里做重试/排队 |
| 环境/沙箱生命周期 | `runtime/environment/`、`safety/sandbox*` | 不要在 `tools/` 里自己起进程 |
| 新增配置项 | `core/settings.py` 分区 dataclass + `CONFIG.md` | 不要散落 `os.environ.get` |
| 新增 `.krelcode` 路径 | `core/layout.py`（`WorkspaceLayout`/`UserLayout`） | 不要手拼 `.krelcode/...` |
| 新增跨层类型 | `contracts/`（纯 DTO + 纯函数） | 不要在 `contracts` 里做 IO |

---

## 6 失败与恢复路径（fail-closed 点清单）

按发生顺序，任一处触发都会在"真正动作之前"停下并给出可执行提示：

1. `AgentContract` 预检不一致 → 启动即拒绝；
2. 持久化任务状态不可读 → 启动期 `task_state_guard` 提示 `--migrate-task-state` / `--quarantine-stale-state`；
3. `task/session/runtime_execution` 归属不一致 → 提交前拒绝；
4. sandbox binding 缺失 → 模型调用前拒绝；
5. 审批被拒/超时 → 该 tool_call 记为拒绝，不执行；
6. 单次授权已消费 → 重放被拒（`agent/turn/tool/approval_runtime.py`）；
7. 预算耗尽 → `budget_exhausted` 或 `partial_delivery`，不再继续；
8. 验收不通过 → 继续下一步，达到 `max_recovery_attempts` 后 `failed`；
9. 文件在会话内读取后被外部修改 → `write_file` / `edit_file` 拒绝写入并提示重新读取
   （会话级版本记录在 `core/fsutils.py`，由工具层注入，不进入模型上下文）。

恢复手段：`/undo`（检查点）、`--resume`（任务状态）、`doctor`（环境与状态诊断）。
审批链路的完整顺序与不变量见 [approval-chain.md](approval-chain.md)。

### 6.1 恢复与对账

```
append-only 事件日志 + state checkpoint(event_sequence)
        │ 进程中断 / 重启
        v
latest_for_session → 只恢复到 event_sequence 指向的最后一条已确认事件
        │
        ├── 已确认副作用（consumed）：不重放
        └── unknown_hold / pending_side_effects：进入待对账清单
                → 人工确认后 settle，或显式放弃
```

实现落点：

| 概念 | 代码 |
|---|---|
| 事件序号与哈希链 | `storage/event_log.py::LocalEventLog` |
| 状态检查点（含 `event_sequence`） | `storage/state_store.py::LocalTransactionalStateStore` |
| 单次授权消费状态 | `agent/turn/tool/approval_runtime.py`（`reserved/consumed/released/unknown_hold`） |
| 未确认副作用清单 | `contracts/runtime_state.py::RuntimeCheckpointRef.pending_side_effects` |
| 恢复动作投影 | `session/task_recovery.py` |
| 旧格式迁移提示 | `bootstrap/application_stages/task_state_guard.py` |

**不可自动重放**：超时或中断时无法确定副作用是否已发生，重放可能造成二次写入。
只有人工确认（或显式放弃）后才能把 `unknown_hold` 结算为终态。

---

## 7 改动后怎么验证

按改动范围选强度（`AGENTS.md` §1）：

```bash
# 任何改动
python -m mypy

# 触及 turn / 契约 / 工具链
python -m pytest -q tests/test_architecture.py tests/test_contracts_purity.py \
    tests/test_turn_phases.py
python scripts/check_architecture_ratchet.py --base-ref HEAD

# 交付/发版
python -m pytest -q && python -m build
```

细节与常见坑见 `docs/architecture-maintenance.md`。
