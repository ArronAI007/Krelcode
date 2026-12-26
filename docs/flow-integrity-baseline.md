# 流程完整性基线（Flow Integrity Baseline）

本文件是"主链在异常 / 并发 / 崩溃边界上是否有守卫"的**机器可读登记表的配套说明**。
登记表本体在 [`architecture/harness_baseline.toml`](../architecture/harness_baseline.toml)
的 `[[flow_requirement]]` 与 `[[flow_gap]]`；校验在
[`tests/test_flow_integrity_baseline.py`](../tests/test_flow_integrity_baseline.py)。

为什么不放进 `specs/001`：Spec Kit 的设计产物（`specs/*`）不入库，`[[requirement]]`
又必须能在 `specs/001-harness-baseline/spec.md` 里找到同名条目。所以流程完整性用**独立表**
登记，校验条件改为"每条需求都能在本文件找到同名小节 + 模块/测试/断言都真实存在"。

约定：

1. 每条需求在本文有一个 `### FR-0NN` 小节（标题必须含 id，供测试按 id 定位）。
2. `[[flow_requirement]]` 的 `spec` 字段写成 `docs/flow-integrity-baseline.md#fr-0nn`。
3. `modules` / `tests` 是仓库相对路径，必须存在；`assertions` 必须在对应测试文件里
   有同名 `def`。
4. 做不到的需求**不许**标 `satisfied`：写进 `[[flow_gap]]` 并给出 `exit_criteria`。

---

## 缺陷来源

这 8 条需求来自一次全链路审计（用户问题："Krelcode 整体流程有没有 bug"），
按一次请求的七个阶段逐段读实现，只登记"能写出可执行断言"的缺陷。原始发现的
逐条定位留在本地设计产物中（不入库），本文件保留结论与守卫。

| # | 缺陷 | 表现 | 归属需求 |
|---|---|---|---|
| F1 | 事件分发无出口 | 一个挂死订阅者冻结整轮，取消也解不开 | FR-056 |
| F2 | 背压穿透到 turn | 慢 UI/SDK 消费者让 provider 停在同一处 | FR-057 |
| F3 | 热路径同步落盘 | 每事件写状态 + fsync，磁盘抖动折进首 token 时延 | FR-063 |
| F4 | 异步路径中的同步 IO | 工具大输出仍在事件循环里同步写 | `FLOW-001`（open） |
| F5 | 载入不修复协议尾部 | 崩溃后 `--resume` 首个请求被 provider 400 拒绝 | FR-058 |
| F6 | 授权可重放 | 登记表按容量淘汰终态记录 | FR-060 |
| F7 | 环境 sink 发射后不管 | 异步投递失败被 GC 吞掉 | FR-062 |
| F8 | MCP server 请求悬挂 | 裸 `create_task`，无超时、异常无人观察 | FR-062 |
| F9 | 中断目标歧义 | 并行只读时"当前 action"只记得最后开始的 | FR-061 |
| F10 | 批内取消扩大化 | 一个只读工具被取消 → 独立写工具也整批取消 | FR-061 |
| F11 | 取消收尾无上限 | 收尾卡住时取消永不返回 | FR-059 |
| F12 | 两套持久化不同步 | 任务可续跑但会话快照落后一轮 | FR-063 + `FLOW-002`（partial） |

---

### FR-056 每个订阅者的投递等待必须有上界

- 每条订阅者的单次投递都有 `timeout`；超时/异常被分类记录并产生
  `ErrorClassified(subscriber_timeout|subscriber_failed)`，其余订阅者照常收到。
- 订阅者**永不因连续失败被退订**：退订在生产里不可恢复（没有任何 reset 调用者），
  等于让它永久闭嘴。同类失败只告警一次，`DeliveryHealth.failure_count` 持续计数。
- `critical` 订阅者（recorder / audit）失败让本轮 fail-closed；同步 handler 无法被
  Python 抢占，只计量 `subscriber_slow`，需要上界时用 `executor="thread"`。
- 实现：`core/event_dispatch.py`、`core/events.py`、`core/settings.py`；
  断言：`tests/test_event_dispatch_bounds.py`。

### FR-057 查询事件流按可重建/不可重建分类投递

- 可重建（流式增量 / 进度）队列满时丢弃并计数，并补 `EventStreamDegraded`；
- 不可重建（终态 / 审批 / 动作 / 工具结果）永不丢：等不到消费者进待补发队列，
  超过 `stream_degrade_after_seconds` 切 `detached` 解除背压；
- 流内序号单调，`_QueryEnd` 前把待补发事件按序补完。
- 实现：`agent/turn/entry/query_stream.py`、`core/stream_events.py`；
  断言：`tests/test_query_stream_degradation.py`、`tests/test_query_engine.py`。

### FR-058 载入会话历史必须修复协议尾部并报告

- 每个含 tool call 的 assistant 消息都必须有配对结果；
- 修复只截尾部（不改中间正文），报告丢弃条数与损坏记录数，用户可见；
- `doctor --check-session` 只读报告（修复前状态），`--repair-session --apply` 写回前备份。
- 实现：`core/messages.py`、`session/session_files.py`、`session/restore.py`、`doctor.py`；
  断言：`tests/test_session_history_repair.py`、`tests/test_doctor_session_repair.py`。

### FR-059 取消收尾必须有时间预算

- 状态写入 / 终态事件投递 / 任务回收三段共享 `cancel_finish_budget_seconds`；
- 超预算停在 `CANCELLING` 并写 `pending_reconcile` 证据，由 reconciler 收口，
  绝不写 `CANCELLED`；超预算产生 `ErrorClassified(cancel_finish_timeout)`；
- 收尾期间 `is_running` 仍为真（防同一 Runtime 并发第二轮）。
- 实现：`agent/turn/replay/cancel_budget.py`、`runtime/execution/task_cancel_budget.py`、
  `runtime/execution/task_runtime_recovery.py`、`agent/turn/entry/cancel_state.py`；
  断言：`tests/test_cancel_budget.py`、`tests/test_pending_cancel_reconcile.py`。

### FR-060 单次授权的终态记录不可淘汰

- 只有超龄且未结算的 `RESERVED` 预留可回收；终态（`CONSUMED`/`RELEASED`/`UNKNOWN_HOLD`）永不淘汰；
- 退不回容量时 fail-closed 抛 `ApprovalConsumptionStoreError`，并累计 `capacity_failures`。
- 实现：`agent/turn/tool/approval_runtime.py`；断言：`tests/test_approval_consumption.py`。

### FR-061 批内取消只影响该工具的边界

- 屏障聚合不把依赖失败当成败条件；单工具取消记 `not_executed`（`status=UNKNOWN`、
  `retryable=True`），与"执行失败"可区分；
- 整轮被用户中止时取消继续向上传播（`turn_aborted` 探针），不能被降级成"某个工具没跑"；
- 多个 action 在飞时"中断当前动作"拒绝歧义。
- 实现：`agent/turn/tool/streaming_tools.py`、`agent/turn/entry/steering_control.py`；
  断言：`tests/test_batch_cancel_boundaries.py`。

### FR-062 外部事件通道的失败必须可见且有超时

- MCP server request/notification 一律登记并观察，异常成可见事实，超时补出
  "label 超时 Ns"（`asyncio.TimeoutError` 的 str 为空）；
- 环境 sink 的异步投递同样登记，失败回调可见，其余 sink 继续收到事件。
- 实现：`mcp/background.py`、`runtime/environment/events.py`；
  断言：`tests/test_external_event_visibility.py`。

### FR-063 事件落盘必须串行且可栅栏

- 单写者按提交顺序落盘，序号单调；`flush()` 之后可读；
- 写失败 fail-closed（`JournalWriteError`），不允许"日志失败但继续跑"；
- 关键事件（checkpoint / side_effect / 状态迁移 / 结果）仍当场落盘。
- 实现：`runtime/execution/task_event_commit.py`、`runtime/execution/task_state_control.py`；
  断言：`tests/test_event_commit_queue.py`、`tests/test_journal_commit_wiring.py`。

---

## 差额（`[[flow_gap]]`）

未落地的部分登记在清单里，带退出条件；不允许用放宽断言"消除"。

| ID | 归属 | 现状 | 退出条件 |
|---|---|---|---|
| FLOW-001 | FR-063 | 工具大输出（`persist_large_output`）仍在事件循环里同步写文件 | 改走 `task_event_commit` 单写者；`flush` 之后结果才对模型可见 |
| FLOW-002 | FR-063 | 崩溃点仍可能"任务可续跑但会话快照落后一轮" | 载入时用 journal 重建快照，或由 `doctor` 报告该不一致 |

## 维护约定

1. 新增守卫 = 新增/修订本文件小节 + `[[flow_requirement]]` 条目 + 至少一个断言。
2. 删除守卫 = 先证明该需求已被更强机制覆盖，再删条目（同一提交里解释原因）。
3. 断言改名时必须同步清单，否则 `tests/test_flow_integrity_baseline.py` 会红。
