# 代码地图：五层架构与三支柱边界

Krelcode 的顶层脚手架收敛为 **五层业务架构 + 两个基础设施包 + 一个交互适配层**，
目录数量从 37 个顶层包减少到 8 个顶层包，同时保留 Pi 式边界：决策层只通过
`contracts/` 端口依赖下层，具体 coding 实现经 `bootstrap` 注入。

## 1. 新目录骨架

```text
src/krelcode/
  core/                       # 零上行依赖的内核（事件、消息、token、布局、设置、命令分级、通用熔断器等）
  contracts/                  # 纯 DTO + 纯函数；只允许依赖 core；无 IO/时钟/随机
  decision/                   # 决策层
    agent/                    #   turn loop、prompt、context、rules、planner、memory
    llm/                      #   LLMProvider 协议、Provider 适配、流式/SSE、重试/错误分类
    governance/               #   治理控制面、策略、变更流水线
    application/              #   应用请求、验收契约、触发器
    security_review/          #   安全评审
    local_policy.py           #   个人版本地策略（权限上限、工具/路径限制）
  scheduling/                 # 调度层
    runtime/                  #   任务运行时、执行域、环境、调度与恢复
    gateway/                  #   模型网关：路由、降级、预算、计费、健康
    subagent/                 #   子代理调度与隔离
    daemon/                   #   daemon 生命周期与 RPC
    jobs/                     #   shell 后台任务适配
    bootstrap/                #   唯一组装根（application_stages / composition）
    entrypoints/              #   CLI / SDK 进程入口
    benchmarks/               #   评估/压测 harness（不作为生产运行时依赖）
  execution/                  # 执行层
    tools/                    #   工具注册表、内置工具、运行时路由器
    safety/                   #   审批、策略、沙箱、凭据、egress
    mcp/                      #   MCP 客户端/服务/协议边界
    skills/                   #   Skill 发现与执行
    plugins/                  #   插件加载与隔离
    browser/                  #   Browser 能力
    lsp/                      #   LSP 适配
    capabilities/             #   能力注册表
    web/                      #   WebFetch / WebSearch
    builtin_skills/           #   内置 Skill 资源（SKILL.md）
  state/                      # 状态层
    session/                  #   会话状态、命令、恢复、continuation
    storage/                  #   持久化、任务/审批/工件/状态仓库
    knowledge/                #   知识索引与检索
  observability/              # 观测层
    *.py                      #   EventBus 旁路、journal、语义 Trace、OTel 导出、指标
    telemetry/                #   匿名遥测（默认关闭）
  interfaces/                 # 交互适配层
    ui/                       #   TUI / REPL 渲染与输入
    webui/                    #   本地 Web UI + gateway
    channel/                  #   Channel 适配（Feishu / AG-UI / A2A 等）
  app.py / sdk.py / review.py / hooks.py / ...  # 稳定公共入口与可插拔钩子
```

## 2. 依赖方向（由 `tests/test_architecture.py` 强制）

```text
core
  ↑
contracts
  ↑
execution          observability
  ↑                     ↑
decision  ─────────────┘
  ↑
state
  ↑
interfaces
  ↑
scheduling（唯一组装根可依赖所有层）

根模块（app / hooks / sdk / review / ...）只允许声明在
ROOT_MODULE_ALLOWED_DEPENDENCIES 中的层依赖。
```

硬约束：

- `agent` 核心只允许 import `contracts`、`core`、`llm`（已由白名单硬约束）；
- `[pillar_edges]` 的 `agent_tools_imports = 0`、`agent_safety_imports = 0`；
- `scheduling/bootstrap` 是唯一组装根，下游层不得反向 import `bootstrap`；
- 生产模块 1119、包 55、contracts 模块 188，均由 `architecture/baseline.toml`
  的复杂度棘轮守护（只降不升）。

## 3. 能力落点

| 能力 | 应落位置 | 不应落位置 |
|---|---|---|
| 新模型/流式协议 | `decision/llm/providers/` | `decision/agent/` |
| 新 turn 阶段语义 | `decision/agent/turn/<phase>/`（登记 `architecture/turn_phases.toml`） | `scheduling/runtime/` |
| 新工具/命令 | `execution/tools/builtin/` 或 `execution/plugins/` | `decision/agent/` |
| 新权限/沙箱规则 | `execution/safety/` | `execution/tools/` |
| 新调度/恢复语义 | `scheduling/runtime/` | `decision/agent/` |
| 新端口/DTO | `contracts/`（纯 DTO，无 IO） | 任何带 IO 的包 |
| 跨组件接线 | `scheduling/bootstrap/` | 下游包互相 new |
| 观测/Metrics/OTel 导出 | `observability/` | `agent`/`tools` 主流程 |
| 会话/持久化状态 | `state/session/`、`state/storage/` | `decision/agent/` |

## 4. 旧目录到新目录的映射（迁移参考）

| 旧顶层包 | 新路径 |
|---|---|
| `agent/`、`llm/`、`governance/`、`application/`、`security_review/` | `decision/<name>/` |
| `runtime/`、`gateway/`、`subagent/`、`daemon/`、`jobs/`、`bootstrap/`、`entrypoints/`、`benchmarks/` | `scheduling/<name>/` |
| `tools/`、`safety/`、`mcp/`、`skills/`、`plugins/`、`browser/`、`lsp/`、`capabilities/`、`web/`、`builtin_skills/` | `execution/<name>/` |
| `session/`、`storage/`、`knowledge/` | `state/<name>/` |
| `observability/`、`telemetry/` | `observability/`（保持原路径 + `telemetry/`） |
| `ui/`、`webui/`、`channel/` | `interfaces/<name>/` |
| `core/`、`contracts/` | 保持顶层不变 |

模块内部仍可按领域分子包；跨层只允许经 `contracts` 端口或 `bootstrap` 注入。

## 离线批处理车道（provider-native batch）

后台可延迟的纯请求（无流式、无 tools、无副作用）可走独立批处理车道，不与前台
交互 turn 合并，也不会把多个 agent 的相似 prompt 拼成一条补全请求：

- `contracts/gateway_reliability.py`：`BatchRequestItem`、`BatchItemOutcome`、
  `BatchJobHandle`、`BatchJobState`、`BatchJobStatus`/`BatchItemStatus`；
- `decision/llm/cache.py`：共享 `ResponseCache` 的精确请求 single-flight 与可注入
  路径的 `JsonBatchJobStore`（跨重启轮询；bootstrap 默认使用
  `WorkspaceLayout.offline_batch_jobs` 即 `.krelcode/runtime/batch-jobs.json`）；
- `scheduling/gateway/llm_recovery.py`：`OfflineBatchRunner`——只对支持
  `submit_batch`/`poll_batch`/`fetch_batch_results` 的 provider 生效，并强制
  `BatchRequestItem.is_background`（backend/low 显式标记，拒绝 interactive 与过近
  deadline，前台实时请求不进入批处理），负责精确重复 item 去重、缓存复用、per-item
  部分失败、超时可见和共享配额/health 接线；
- `decision/llm/providers/{openai,anthropic}.py`：原生 Batch API 适配器，保留每条
  item 的独立结果与 usage，不合并 prompt；本轮不做通用语义聚类。

## 错误归属层（L1-L5）

错误处理遵循“按层分类、单一重试所有者、显式升级”：

- `contracts/recovery.py`：`ErrorLayer`（L1 工具 / L2 步骤 / L3 循环 / L4 工作流 /
  L5 系统）、`ErrorAction`、`SideEffectState`、`ErrorEnvelope`、`failure_owner()` 与
  `build_error_envelope()`；矩阵规定每个 `FailureClass` 的 owner 层与动作；
  committed/unknown 副作用禁止 retry，unknown 强转 human；
- `execution/tools/runtime/execution.py`：非 Durable 工具按 `ToolDescriptor.timeout_seconds`
  （或 `ActionRequest.timeout_seconds`）执行 `asyncio.timeout` 硬超时；只读/无副作用超时
  返回 `tool_timeout`（`before_side_effect`、可 L1 重试），副作用工具超时返回
  `ActionResultStatus.UNKNOWN`（`after_or_unknown`，不自动重试、进入对账）；
- `decision/agent/turn/tool/tool_execution_run.py`：L1 仅对显式纯只读/幂等、无 tool
  side effect、无审批 grant 的工具做一次瞬时失败重试（timeout/connection/rate_limited）；
  写操作、用户交互工具和确定性错误直接返回结构化 `ToolExecutionResult` 给 L2/L3；
- 现有 L2/L3（step recovery/replan、loop progress/预算终止）通过
  `RecoveryDecision.to_error_envelope()` 投影到统一信封，`record_recovery_decision`
  在 observation data 中写入 `error_envelope`（含 owner/action/副作用安全），L4
  （workflow node retry/checkpoint/取消/补偿）继续按该 envelope 的 owner 语义升级，
  L5 走 DependencyFailurePolicy / 降级阶梯 / fail-closed；
- `contracts/workflow_execution.py` + `scheduling/runtime/execution/workflow_*`：
  `plan_workflow_cascade()` 实现 L4 级联策略——ALL_SUCCESS/ALL_TERMINAL 下游无法
  满足时标记 BLOCKED（不再悬挂 pending），`workflow_failure_policy=fail_fast`
  取消全部其它在飞节点，`cancel_siblings` 仅取消失败节点同 parallel_group 兄弟，
  始终保留 partial result/checkpoint 证据并记录 cascade_decisions 指标。
- `contracts/recovery.py` + `scheduling/runtime/capacity.py`：
  `SystemIncidentMode` / `system_incident_snapshot()` / `incident_transition_allowed()`
  定义 L5 全局事故状态机（normal→degraded/draining/manual/fail_closed，
  draining/manual→recovering→normal，fail_closed 只能回 recovering）；draining/manual/
  recovering/fail_closed 拒绝新准入，manual/recovering/fail_closed 抑制自动重试；
  LocalCapacityController / LocalTaskRuntime 暴露 transition_incident / incident_snapshot
  并写入 CapacitySnapshot.incident_mode/reason。

## 任务工作区失败保留（P0）

- `contracts/environment_models.py`：`CleanupPolicy.on_failure` 默认改为 `KEEP`（显式
  `ON_TERMINAL/IMMEDIATE` 仍可关闭），`PersistencePolicy` 新增 `snapshot_on_failure=True`；
- `scheduling/runtime/environment/lifecycle.py`：成功时按 `snapshot_on_complete` 快照，
  失败/崩溃时按 `snapshot_on_failure` 生成 `task_failure` 快照并保留工作区；快照记录由
  `runtime_environment_finish.py` 写入 workspace continuation、task state 的
  `workspace_snapshot_id`、object reference 与 recovery bundle；
- `scheduling/runtime/environment/templates.py`：任务环境模板失败时保持工作区与快照；
- 目的：失败现场可 diff/调试/恢复，成功环境仍可按 `CleanupMode` 清理；孤儿环境由
  `EnvironmentReaper` / storage retention 机制回收。
- P1 容器会话基础（`contracts/environment.py` +
  `execution/safety/sandbox_runtime.py`）：新增 `ContainerSessionPolicy`、
  `ContainerSessionRef`、`ContainerSessionState` 与确定性
  `container_session_policy_for()`（task/environment digest 派生 container/volume 名）；
  `SandboxRuntimePolicy` 提供持久容器 `run --detach --name ... --volume
  named_volume:/workspace:rw`（无 `--rm`、只读 rootfs、cap-drop、资源限制、network
  与 labels）、`exec`、`inspect`、`cleanup`（默认删容器保留命名卷，显式可删卷）
  命令构造器；
  `ContainerSessionManager`（可注入 runner）提供 start/exec/inspect/cleanup 实际
  生命周期操作，start 返回 `ContainerSessionRef(state=running, container_id)`，
  cleanup 默认保留命名卷，启动/清理失败显式抛 `ContainerSessionError`；
- 已接入 `EnvironmentLifecycleDriver`（contract metadata
  `persistent_container_session=true` 时启动，成功按 `remove_on_success` 清理，
  失败按 `retain_on_failure` stop 保留现场并更新 instance metadata）和
  `LocalEnvironmentApi.execute`（有 `container_session` 时经 manager.exec 执行，
  容器 cwd 映射到 workspace_mount）；容器 workspace 使用隔离宿主 workspace 的
  bind source，确保现有 snapshot/restore 能看到容器内修改；bootstrap 两处组装
  根注入 `ContainerSessionManager`；`ToolContext` 增加
  `container_session/container_session_manager`，`run_command` 在 agent 工具
  路径优先通过任务容器会话执行（仍先经过审批/sandbox audit/凭据签发），
  `tool_execution_setup` 从当前任务 environment lease 注入这两个字段；
- `ContainerSessionManager` 增加 `resume`/`ensure`/`sweep_orphans`：
  * `ensure` 先 inspect 已有 ref，容器存在则 `docker start` 重新 attach，
    容器已丢失则按 policy/命名卷或 bind source 重建；
  * `stale_container_sessions` 仅选择 retained/stopped/failed 且超过
    retention，并排除 active session；`sweep_orphans` 清理时默认保留卷；
- `EnvironmentLifecycleDriver.start` 支持 metadata 传入既有
  `container_session`，通过 `ensure` 复用/恢复旧容器会话。

## 超时/中断标准闭环（图 4-1 对齐）

- `decision/agent/turn/replay/progress.py`：新增 `evaluate_step_boundary` /
  `step_boundary_for_host` / `StepBoundaryDecision`（取消、max_steps、墙钟 timeout 的
  step 前统一 guard）以及 `save_progress_checkpoint`（失败可见）；
- `decision/agent/turn/replay/cancel_budget.py`：`finish_cancel_turn` 在预算内按
  “取消信号 → 历史修复 → progress checkpoint → 终态写入 → TaskStateChanged →
  RunCancelled”顺序收尾；超预算保留 residual 并 emit cancel_finish_timeout；
- `context/context_checkpoint_coordinator.py`：`capture_progress` 支持显式
  step_success/end/failed/cancelled 进度检查点；`RunFailed` 与 `RunFinished`/
  `RunCancelled` 一样自动记录 context checkpoint；step 成功使用轻量 checkpoint
  （不重复扫描 workspace），终止/取消使用完整 checkpoint；
- `contracts/tool.py` + `contracts/recovery_actions.py` +
  `decision/agent/turn/tool/side_effect_runtime.py`：副作用契约新增
  `compensation_tool / compensation_arguments / auto_compensate`；
  `plan_compensation_transaction` 逆序、fail-closed 规划补偿；
  `run_compensation_transaction` 对显式 opt-in 的 COMMITTED 副作用执行补偿并更新
  COMPENSATED/COMPENSATION_FAILED；UNKNOWN/PENDING/未开 auto 的副作用转人工/等待；
  `RuntimeWaitControlMixin.compensate_failed_task` 提供终态任务补偿入口。

## 三层幂等贯通

- 业务层：`RuntimeTask.idempotency_key` 继续由 `LocalTaskRuntime.submit()` 做同 key
  同 payload 去重、不同 payload 冲突拒绝；`LoopTurnExecutor.bind_recovery_context()`
  将 `task.idempotency_key` 绑定到 `TurnRuntimeState.current_idempotency_key` /
  `HarnessTurnControlPort.bind_call_context()`；
- LLM API 层：`GatewayContext` 新增显式 `idempotency_key`（同时写入 metadata）；
  `gateway_route_turn` 从 turn state 注入；`llm_support.idempotency_key_for_context()`
  组合业务 key + `request_id`（turn:step），`prepare_provider()` 将其写入
  `PreparedLLMRequest.headers["Idempotency-Key"]`，同一步重试复用、不同 step 不同；
- 工具/副作用层：`ToolContext.idempotency_key` 与 `ActionRequest.metadata` 携带业务 key；
  `ActionRequest.idempotency_key` 的 digest 纳入业务 key；`SideEffectIdentity.derive`
  的 seed 纳入 `business_operation_id`，副作用记录 metadata 保存
  `business_idempotency_key`；相同逻辑重试稳定、不同业务操作隔离。

## Saga 补偿编排

- `contracts/recovery.py`：Saga DTO（`SagaStatus` / `SagaStepStatus` / `SagaStep` /
  `SagaLogEntry` / `SagaInstance`，含 `terminal`、`completed_step_ids`、`step()`）；
  `contracts/recovery_actions.py` 提供纯函数 `new_saga` / `append_saga_log` /
  `update_saga_step` / `update_saga_status`（稳定 step/compensation 幂等键与连续
  `SagaLogEntry.sequence`）；
- `state/storage/recovery_bundle_store.py`：`InMemorySagaStore`、`LocalSagaStore`
  （每 Saga 一个原子 JSON 文件，`load`/`save`/`list_pending`，损坏时显式
  `SagaStoreError`）；
- `scheduling/runtime/execution/durable_recovery.py`：`SagaStepHandler` 与
  `SagaCoordinator`（`run`/`resume`/`cancel`/`get`/`pending`）：步骤失败按
  `max_attempts` 重试，自动 `COMPENSATING` 逆序补偿已完成步骤、补偿按
  `compensation_max_attempts` 重试，任何补偿失败进入 `COMPENSATION_FAILED`；
  崩溃后 `run`/`resume` 跳过已完成步骤并从持久化日志续跑；带持久化事件日志；
- `scheduling/runtime/execution/__init__.py` 门面导出 `SagaCoordinator` /
  `SagaStepHandler`；测试见 `tests/test_saga_framework.py`。
- 运行时自动补偿：`ToolSideEffectContract` 声明 `compensation_tool` /
  `auto_compensate`；`write_file` / `edit_file` 声明 `restore_file` 与
  `capture_file_pre_image`，在副作用开始前由
  `decision/agent/turn/tool/tool_execution_run.py::capture_compensation_payload`
  捕获有上限的 UTF-8 文件 pre-image（超限/非 UTF-8/路径越界记录 `capture_error`
  并 fail-closed）；
- `record_side_effect_event` 监听 `RunFailed` / `RunCancelled`，自动调用
  `run_compensation_transaction`（内部 `restore_file` 或 registry 工具执行）并对
  COMMITTED + opt-in 的副作用逆序补偿；UNKNOWN/PENDING 与不可自动补偿项保持人工。
  任务级补偿结果投影为 `task-compensation-<task_id>` Saga 实例，写入
  `HarnessRuntimeFacade.saga_store`（bootstrap 注入
  `LocalSagaStore(layout.runtime_sagas)`，路径 `.krelcode/runtime/sagas`）；
  `compensate_failed_task` 同样传入 `saga_store`。

## SLO 规则、错误预算与后台评估

- `observability/metrics.py`：`SLOScope`/`SLORule`/`SLORuleSet` 按 service、endpoint、cohort、
  release/model/stage/batch 匹配 Outcome；`ErrorBudgetSnapshot` 计算 allowed/observed bad
  fraction、remaining、exhausted；`SLOBurnRateWindow`/`BurnRateSnapshot` 实现多窗口多燃尽率
  （默认 fast 5m/1h >=14.4 critical、slow 30m/6h >=6.0 warning），`SLOMonitor.evaluate_all()`
  生成默认规则 + scoped rule snapshots、cohort 报告和 burn-rate alerts；
- `observability/settings.py`：`SLOConfig.from_mapping()` 解析阈值、规则、burn windows、
  后台评估间隔、升级策略、通知路由和自动动作；`SLOAlertRoute`/`SLONotifier` 支持本地
  `slo-notifications.jsonl` 与标准库 webhook POST；
- `observability/retention.py`：`SLOAlertManager` 持久化
  `.krelcode/observability/slo-alert-state.json`（open/resolved、occurrences、升级级别、
  notification 计数/错误），按路由通知与升级；critical 告警可驱动 L5
  `transition_incident`（默认 `degraded`）、release rollback control（scope/batch）和
  可注入 `action_hook`；`SLOBackgroundMonitor` 在 daemon 线程按间隔评估，写入有界
  `.krelcode/observability/slo-history.jsonl`，失败可见且继续后续评估；
- `scheduling/bootstrap`：`CoreServices`/`CoreRuntime` 持有 `slo_monitor`，应用启动/关闭
  负责 start/close，并注入 `runtime.task_runtime` 与 release rollback control；
- `interfaces/webui`：`DashboardStore.slo()` 输出 rules/error_budgets/burn_rates/alert_state；
  `WebUIOptions.from_args_and_config()` 使用 `SLOConfig.from_mapping()`；
- `scheduling/benchmarks/release_policy.py`：`ReleasePolicy` 接受并复用 `SLOThresholds`
  （含平均成本），`_default_plan` 复用 SLO 阈值生成 Canary 回滚边界；
- 测试：`tests/test_slo_management.py`。


## 补偿契约强制与人工介入

- `ToolSideEffectContract` 新增 `compensation_idempotent`；`ToolRegistry.register` 在注册时
  校验非 `NONE` 副作用工具必须同时声明 `compensation_tool` 与
  `compensation_idempotent=True`，并校验已有补偿工具本身幂等；`fingerprints()` 纳入
  `compensation_tool/compensation_idempotent/auto_compensate`；
- 默认副作用契约与无自动可逆工具使用幂等 fail-closed 的
  `request_human_compensation`（内部补偿器，恒返回需要人工）；
- `run_compensation_transaction` 按逆序执行，补偿成功后状态为 `COMPENSATED` 且重放跳过；
  失败时写入 `COMPENSATION_FAILED` + evidence `requires_human/human_intervention_required`
  + 稳定 `compensation_idempotency_key`，记录 `compensation_human_intervention_required`
  任务事件，`CompensationTransactionResult.human_intervention_required=True`；
- `record_side_effect_event` 在自动补偿需要人工时发出 `SideEffectConfirmationRequired`
  （`status=compensation_failed`），任务错误详情同步 `compensation_failed/requires_human`；
- 测试：`tests/test_compensation_contract.py`。


## 资源压力统一闭环与终态 Finalizer

- `contracts/degradation.py`：`ResourcePressurePolicy`（70% 触发、低优先级 50%、90% 严重、
  100% 硬限制）、`ResourcePressureSnapshot`、`ResourcePressureAction`、`ResourcePressureDecision`；
  `core/context_events.py` 新增 `ResourcePressureDecided`；
- `decision/agent/context/context_policy.py::ResourcePressureController`：统一收集 context/
  token/cost/elapsed/step/tool/retry/failure 压力比，执行 microcompact → structured compact
  → 重新评估 → L1 model_fallback → L2 feature_reduction（动态禁用 optional features/tools）
  → L3 human approval（可 partial/cancel/continue）→ L4 stale cache（StaleCacheProvider
  `set_fallback_enabled` 动态开关）→ partial_delivery/fail_closed；恢复余量后回滚 feature/
  stale cache 状态；`handle_budget_gate` 已接入并可返回停止/部分交付；
- `core/settings.py` 统一默认值：`context.background_compact=true`、`0.72`、
  `pressure_trigger_ratio=0.70`、`runtime.resource_pressure_ratio=0.70`、
  `resource_pressure_critical_ratio=0.90`、`dynamic_degradation=true`；bootstrap
  `runtime.py` 用 `Settings` 构造 controller 并注入 loop；
- `cancel_budget.py::persist_terminal_checkpoint` 统一终态 checkpoint 顺序（先保存，再写
  state/发事件，task runtime/environment 后释放 lease/fence/资源）；loop_runner 对
  `PARTIAL_DELIVERY` 显式发 `TaskStateChanged(state="partial", metadata.partial=true)`；
- `compact_scheduler.py` 后台 compact 失败返回 `discarded_reason="compaction_failed"` 并发出
  `ContextWarning(source="background_compact")`；
- 测试：`tests/test_resource_pressure.py`。

## 韧性补齐：BFT Quorum / 自我改进闭环 / Replay Safety / Tool 熔断

- `decision/governance/control_plane/core.py`：`ByzantineQuorumCoordinator` 实现
  `N >= 3f + 1` 的签名投票 quorum（默认 `quorum = 2f + 1`）、HMAC-SHA256 投票签名校验、
  同轮矛盾投票（equivocation）检测与故障副本标记、超过 `f` 个故障副本 fail-closed、
  双法定人数冲突转人工；`ByzantineVote/ByzantineDecision/ByzantineQuorumStatus` 通过
  `decision.governance` 导出；
- `scheduling/benchmarks/improvement_loop.py`：`SelfImprovementLoop` 把失败样本 / Outcomes /
  PromptTuningReport 自动聚类成 `EvaluationImprovementPlan`，生成候选 `ChangeCandidate`，
  经 `BenchmarkPorts` 评测与 `DefaultAdmissionGate` 治理准入；无评测器时显式
  `awaiting_evaluation`，不伪造学习结果；`SelfImprovementExperience` 可持久化到 JSONL，
  并支持 reflection sink；
- `scheduling/benchmarks/trace_replay.py`：`assess_replay_safety` + `ReplaySafetyAssessment`
  对含未知/不可重放副作用的 trace 做 fail-closed 门禁（需显式 `allow_unsafe_replay`），
  结果写入 `TraceReplayReport.replay_safety` 与 fixture metadata；
- `execution/tools/runtime/router.py`：工具执行路由接入通用 `CircuitBreaker`（按
  runtime+tool 隔离，瞬态错误计数，OPEN 返回 `error_kind=circuit_open` 和 retry_after，
  HALF_OPEN 探测成功恢复），覆盖 Local/MCP/Sandbox/Remote 工具运行时；
- 测试：`tests/test_resilience_completion.py`。

## Gateway 分层与按需构造

- 核心请求边界仅 `GatewayLayer` 三种：`LLMGateway`（模型）、`MCPGateway`（MCP/外部工具）、
  `AgentGateway`（任务准入）；其余均为边缘适配器：
  - `AGUIChannelServer`（兼容别名 `AGUIGateway`）
  - `FeishuChannelServer`（兼容别名 `FeishuGateway`）
  - `EnvironmentHttpServer`（兼容别名 `EnvironmentHttpGateway`）
  - `A2ARemoteTransport`（兼容别名 `A2ARemoteAgentTransport`）
- MCP 边界按需构造：`bootstrap/composition/gateways.py::mcp_gateway_required()` 在
  strict/本地策略启用、存在已配置 MCP server 或 MCP config 时才安装 `MCPGateway`；
  未配置 MCP 的个人本地模式不包装 `MCPRuntime`，`/mcp reload` 新增配置后再补装；
- 共享控制面统一复用：LLM/MCP/Agent 共享同一 `GatewayQuota`、metrics、audit、provider
  health、correlation；边缘 Channel/Environment Server 不进入核心 `GatewayLayer`；
- `gateway.mode`：`auto`（CLI `local` / daemon `service`）、`local`、`service`、`distributed`；
  解析结果写入 `CoreRuntimeServices.gateway_mode`。`local` 下无配额、无 strict 审计的
  `AgentGateway` 直接使用 route executor，不再套 quota wrapper；
- 测试：`tests/test_gateway_organization.py`、`tests/test_gateway_agent.py`。

## Agent 可靠性统一评分与故障注入验证

- 统一评分：`contracts/execution_health.py::AgentReliabilityReport` /
  `ReliabilityDimension` / `ReliabilityGrade`，由
  `observability/outcomes.py::build_agent_reliability_report()` 汇总：
  - 维度：success / acceptance / rework / error / latency / cost / stability，
    权重固定并可由 `SLOThresholds` 判定；
  - 样本不足（`outcomes.total < thresholds.min_samples`）时 fail-closed：
    `overall_score=None`、`grade=insufficient`、`healthy=false`；
  - 紧急告警（critical alert，如租约过期）会把总分封顶到 59（poor）；
  - `evidence` 保留 outcomes / execution_health / task_metrics 投影；
- WebUI：`DashboardStore.reliability()` 与 `GET /api/v1/reliability` 返回统一评分卡；
- 常态故障注入测试：`tests/test_reliability_chaos.py` 覆盖工具熔断打开/恢复、
  LLM 瞬态重试与 jitter、审批授权跨 store 实例共享（unknown_hold 拒绝重放）、
  Saga checkpoint 后崩溃 resume 不重放已完成步骤；
- Outcome 维度与分组：
  - `BusinessOutcome` 新增 `provider`、`agent_id`、`agent_role` 字段（缺失时从 metadata 规范化）；
  - `OutcomeEvaluator` 输出 `OutcomeBreakdown`：按 `task_family / agent_id / agent_role /
    provider / model` 分别统计 `success_rate / user_acceptance_rate / rework_rate /
    error_rate / p95_latency_ms / average_cost_usd / total / sufficient`；
  - `AgentReliabilityReport.breakdowns` 透传上述分组；
  - `SLOScope` 支持 `provider / agent_id / agent_role`（以及原有 `task_family / model` 等）；
- 评分卡测试：`tests/test_reliability_scorecard.py`。

## LLM 调用延迟分布

- 每次 LLM attempt 的 `total_duration_ms` 与 `ttft_ms` 记录在 `GatewayAttemptMetrics`；
- `GatewayRouteAnalytics` 按 route（provider/model/endpoint）输出
  `p50/p95/p99_latency_ms` 与 `p50/p95/p99_ttft_ms`；
- `GatewayMetrics.summary()` 输出整体 `attempt_latency_distribution` /
  `attempt_ttft_distribution`（`count + p50_ms/p95_ms/p99_ms`）以及平铺字段
  `latency_p50_ms/latency_p95_ms/latency_p99_ms` 与 `ttft_*`；
- Execution health 的 `ExecutionKindHealth` 已按 span 类型输出
  `duration_p50_ms/p95_ms/p99_ms`；测试见 `tests/test_gateway_routing_analytics.py`。

- Web UI：`GET /api/v1/llm-latency` 聚合持久化 `llm_attempt_completed` 事件，
  返回整体与 provider/model route 的 P50/P95/P99 latency 与 TTFT；SLO 面板新增
  “LLM Call Latency · P50 / P95 / P99” 卡片，Execution Health 的 Span Health 也展示
  P50/P95/P99。

- 结构化评测 Logs：
  - `contracts/observability_metrics.py::LogRecord / LogSeverity`（含 severity_number 与过滤排序）；
  - `observability/models.py::LocalLogSink` 写入 `.krelcode/observability/logs.jsonl`，
    支持 `SecretRedactor` 脱敏、`StructuredLogHandler` 接管 Python logging、`read/filter_log_records`；
  - `ObservabilitySink` 通过 `log_sink` 在 journal worker 中把关键事件
    （run lifecycle / error / tool failure / LLM failure / permission / budget /
    recovery / acceptance / task failed 等）投影为内容轻量 LogRecord；
  - 完整交互日志：`interaction_log_records()` 捕获 `LLMResponseReceived`
    （完整 prompt messages/tools + completion message/text + usage）与
    `ToolCallCompleted`（完整 input/output/blocks/data/execution/diagnostics 与
    `side_effects` 状态变更证据）；`LLMResponseReceived.request_messages/request_tools`
    与 `ToolCallCompleted.full_content` 为原始事件字段，不进入 content-light 事件投影；
  - `DashboardStore.logs()` 支持 run/trace/severity/source/全文过滤；旧 run 无 logs 文件时
    自动从 events.jsonl 回退派生；
  - `GET /api/v1/logs` 与 Web UI `Logs` 标签页（默认按当前选中 Run 过滤，可切换当前会话/全部；支持 `session_id`、级别/来源/run/搜索/排序过滤，按 `(timestamp, 文件顺序)` 排序，15s 刷新）；
- Agent 循环深度与熔断器状态：
  - `contracts/task_observability.py::LoopDepthReport`；
  - `observability/tool_diagnostics.py::build_loop_depth_report()` 按 run 统计
    `step_started` 最大步数（P50/P95/P99、平均/最大深度、总步数）、
    `loop_phase_changed` 转场数与 phase_counts，以及 `max_steps` 命中次数；
  - `DashboardStore.loop_depth()` / `GET /api/v1/loop-depth`；
  - `CircuitBreaker.snapshots()/snapshot.to_dict()`、`LocalProviderHealth.snapshots()`、
    `ExecutionRuntimeRouter.breaker_snapshots()` 暴露 provider 与 tool runtime 熔断状态；
    `webui_live.build_live_status()` 注入 `circuit_breakers`，`GET /api/v1/circuit-breakers`
    返回实时状态；
  - Web UI SLO 面板新增 `Agent Loop Depth` 与 `Circuit Breaker Status` 卡片，每 15s 刷新；
- 重试率与重试成功率：
  - `contracts/task_observability.py::RetryRateReport`；
  - `observability/projection.py::build_retry_rate_report()` 按 `run_id + call_id`
    聚合 LLM attempts（`attempt_index > 0` 或同 call 多次 attempt），并统计 L1 工具重试
    （`diagnostics.l1_retried / l1_retry_attempts`）和 `recovery_decided` 决策；
  - 输出 overall/LLM/tool 的 retry_rate、retry_success_rate、retry_attempt_rate；
  - `DashboardStore.retry_rates()` 与 `GET /api/v1/retry-rates`；Web UI SLO 面板
    新增 `Retry Rate & Retry Success` 卡片并每 15s 刷新；
- 错误率分解：
  - `contracts/task_observability.py` 定义 `ErrorRateCategory / ErrorRateReport`；
  - `observability/outcomes.py::build_error_rate_report()` 从持久化事件统计
    timeout / rate_limit / validation_failure / tool_failure / model_format_error，
    并附带 llm_failure / tool_timeout / tool_validation_failure；每项包含
    count、denominator、rate、denominator_label 与分来源 counts；
  - `DashboardStore.error_rates()` 与 `GET /api/v1/error-rates` 提供服务；
  - Web UI SLO 面板新增 `Error Rate Breakdown` 卡片并每 15s 刷新；
- Token 消耗与预算告警：
  - `contracts/cost_governance.py` 定义 `TokenUsageRecord / TokenBudgetAlert /
    TokenUsageBucket / TokenWindowUsage / TokenBudgetReport`；
  - `observability/settings.py::TokenBudgetConfig` 支持 task/agent/window 预算、
    warning/critical 比例、速率异常窗口与倍数；
  - `observability/cost_governance.py::build_token_budget_report()` 聚合 task /
    agent / 时间窗口 token 消耗，并在接近预算或速率异常升高时产生告警；
  - `DashboardStore.token_budget()` 从持久化 `llm_attempt_completed` 事件构造用量，
    `GET /api/v1/token-budget` 返回；Web UI SLO 面板展示总量、窗口、task/agent
    消耗和告警，并每 15s 刷新；
- Web UI SLO 面板新增 `Agent Reliability · Unified Scorecard` 与
  `Success Rate by Dimension`：展示整体可靠性分数/等级/告警，以及按
  `task_family / agent_id / agent_role / provider / model` 的样本数、
  success_rate、error_rate、P95 延迟、平均成本与 sufficient 标记；
  数据来自 `GET /api/v1/reliability`。


## 可观测性语义分层（RUN / ENTRY / turn）

- 事件名 `RunStarted/RunFinished/RunFailed/RunCancelled` 仍按每个用户 turn 发射，
  保持 wire 协议兼容；`RunManifest.run_id` 与 `events.jsonl` 是 journal（RUN）作用域。
- `contracts/agent_semantics.py` 新增 `AgentSemanticKind.RUN`；
  `observability/semantic_trace.py` 把同一 `run_id` 的多次 `RunStarted` 合并到
  单一 `RUN` 根 span，每次 `RunStarted` 生成独立的 `ENTRY` 子 span（属性带
  `turn_id`/`run_id`），主 Agent / Workflow / Step span id 含 turn 后缀，避免多 turn
  重新打开 root 产生多根或 span id 冲突；`RunStarted` 事件自带的 span id 复用给
  `RUN` 根，`ENTRY` 使用稳定合成 id。
- `observability/otel_semconv.py` 将 `RUN` 映射为 OTel operation `run`；
  Web UI `Semantic Trace` 展示 `RUN → ENTRY(turn) → AGENT`，`Trace Tree` 仍展示原始
  事件 span 链（`run → trace → turn → step → span`）。
- 业务流视图：`contracts/agent_semantics.py` 提供 `BusinessFlowStage / BusinessFlow /
  BusinessFlowReport` 与 `AgentSemanticRole / semantic_kind_role() /
  semantic_span_subtype()`；角色统一区分 `CONTAINER_SPAN_KINDS`（RUN/ENTRY/AGENT/
  WORKFLOW/STEP）、`OPERATION_SPAN_KINDS`（LLM/TOOL/RETRIEVAL/MEMORY/GUARDRAIL/
  COMPACTION/HITL/INTERRUPT）、`INFRASTRUCTURE_SPAN_KINDS`，并为 GUARDRAIL/HITL/MEMORY
  派生稳定 subtype。`observability/health_stats.py::build_business_flow_report()`
  把每个语义 `ENTRY`（或显式 `business_flow_id` 合并的多个 turn）投影成 Business Flow，
  阶段只取 `role == "operation"` 的 Span，携带 role/subtype/span_id，
  `business_stage`/`stage_name` 可覆盖显示名；Execution Health 的
  `kind_health[].role` 区分容器/操作健康；`interfaces/webui/event_filters.py::
  business_flow_report()` 按 Session/Run 收集，`DashboardStore.business_flows()` +
  `GET /api/v1/business-flows` 暴露给 Web UI `Business Flows` 页签；OTel 同时导出
  `krelcode.semantic.role/subtype` 与 Session 关联属性 `gen_ai.conversation.id`。
- Trace Diff / 分叉点分析：`contracts/agent_semantics.py` 提供 `TraceDiffStage /
  TraceDiffPair / TraceDiffDivergence / TraceDiffComparability / TraceDiffReport`；
  `observability/semantic_subagent.py::build_trace_diff_report()` 对齐两条语义
  Trace 的 operation 阶段（SequenceMatcher + 阶段 key/参数 digest/状态差异），
  输出共享前缀、结构分叉、从失败侧首个 failed/denied 操作 Span 的父链
  `failure_propagation` 反推的候选因果分叉，并给出 span/event 证据；不改写事件或
  重放副作用。`interfaces/webui/event_filters.py::trace_diff_report()` 按 Run 读取
  manifest/events/outcome，`DashboardStore.trace_diff()` + `GET /api/v1/trace-diff`
  暴露给 Web UI `Trace Diff` 页签；`observability/health_stats.py` 继续提供业务流
  阶段解析（`semantic_subagent` 复用其 `_business_stage`）。

- Span Health Score：`contracts/agent_semantics.py` 提供只读 DTO `SpanHealthScore`；
  `observability/health_stats.py::build_span_health_report()` 按 Span 类型维度权重、
  延迟 P95 归一化与容器递归聚合（`min_child+5` 上限）计算 0–100 分数、grade/severity、
  penalties/flags/coverage（`policy_version="span-health-v1"`），Guardrail deny、
  HITL 等待、Memory 删除完整性、side effect unknown 等策略语义独立处理。
  `DashboardStore.span_health()` + `GET /api/v1/runs/{run_id}/span-health` 暴露给
  Web UI Semantic Trace 徽章与 Execution Health `Worst Spans`；OTel `map_span()`
  导出 `krelcode.semantic.health_score/health_grade/health_severity`。
- Time Travel Debugger：`state/session/session_files.py::TimeTravelRecorder` 旁路录制
  逐 step 事件与 history 增量到 `.krelcode/time-travel/<session_id>.jsonl`（LocalEventLog
  hash chain）；`state/session/restore.py` 提供 `build_time_travel_report` /
  `replay_time_travel`（只重放录制事实、校验 digest，不调用模型/不执行副作用）；
  `state/session/rewind.py::create_time_travel_fork_plan` 生成输入变更 + 后续工具副作用
  对账/重放计划（`replay_recorded` / `reconcile` / `manual_review`）并写入
  `.krelcode/time-travel/forks/`；`SessionController` 注册 `/timeline` 命令；
  Web UI `Time Travel` 页签与 `GET /api/v1/runs/{run_id}/time-travel`、
  `POST .../time-travel/replay`、`POST .../time-travel/fork` 对接。
  `state/session/controller.py::WorkspaceCheckpointRecorder` + `state/session/lifecycle.py::WorkspaceSnapshotStore`
  补齐 step 级工作区内容寻址快照、diff 预览与冲突安全恢复（`workspace-restore`）；fork plan
  物化隔离工作区；`state/storage/state_store.py::ShadowGitStore` 提供独立 shadow bare repo
  与 `/timeline git sync|log` 的 git-as-memory 索引（只写 `refs/krelcode/*`）。
- 视图契约与故障投影：`interfaces/webui/event_filters.py::view_metadata()` 为只读投影
  提供 `view_kind/schema_version/source/event_cursor/truncated/derived/lossy/authoritative`
  元数据；`interfaces/webui/failure_bundle.py` 新增 `build_failure_context_report()`、
  `build_decision_chain_report()`、`build_tool_chain_report()`，对应
  `GET /api/v1/runs/{id}/failure-context|decision-chain|tool-chain` 与 Web UI
  **Failure Context** 页签；payload 复用白名单脱敏投影。
- 可观测性第二批：`core/fsutils.py::ContentBlobStore` 提供统一 `blob:sha256:` 引用存储、
  redaction 与 `prune` GC；`state/session/session_files.py::TimeTravelRecorder` 对大工具
  输出写入 blob ref；`interfaces/webui/failure_bundle.py::build_narrative_report()` 提供
  带 `after_sequence` 游标的增量叙事投影与 `/narrative` API；
  `core/trace_spans.py::trace_capture/trace_block/traced` 提供 opt-in SDK/扩展埋点
  （有界捕获、redaction、no-op inactive、异常继续抛出）。
- 派生摘要与叙事 UI：`interfaces/webui/service.py::DerivedSummaryService`（可注入
  `SummaryProvider`，默认 `ExtractiveSummaryProvider`）提供缓存/预算/脱敏/非权威 provenance
  的 `POST /api/v1/runs/{id}/summary`；配置来自 `[webui].summary`；Web UI Failure Context
  页签新增 Derived Summary 与 Narrative（增量游标）展示。
- 证据化诊断层：`interfaces/webui/__init__.py::build_diagnosis_report` 聚合
  Failure Context + 约束检查（安全/审批/工具Schema/副作用/Acceptance）+ 协作 detector
  （重复工具循环/handoff facts 缺失/过早终止/reasoning-action mismatch），输出 critical、
  root_cause_candidates/symptoms、recovery_suggestions 与 plan_only/隔离/审批约束的
  rerun_plan；`DiagnosisService.export_regression()` 写脱敏 `regression-case-v1`；
  `GET/POST /api/v1/runs/{id}/failure-diagnosis` 与 Web UI Failure Context Diagnosis
  区块对接。
- 修复验证闭环：`interfaces/webui/__init__.py::DiagnosisService.plan_repair/validate_repair`
  生成 `repair-plan-v1` 与 `repair-validation-v1`，对比候选 Run/executor 的
  run_succeeded/acceptance/constraint/error 指标并输出 verified/failed/inconclusive；
  持久化 `.krelcode/observability/repairs|validations/*.json`；HTTP
  `POST /api/v1/runs/{id}/failure-diagnosis` 支持 plan_repair/validate_repair 动作，
  Web UI Diagnosis 区块支持生成计划和验证候选 Run。
- 三层根因分析：Span 级 `build_span_health_report().analysis_level="span"`；Trace 级
  `build_diagnosis_report().analysis_level="trace"`；Session 级
  `DiagnosisService.diagnose_session()`（`analysis_level="session"`，读取同 session 全部
  Run manifest/events，输出 session_critical、runs、recurring_patterns 与汇总建议）；
  `GET /api/v1/runs/{id}/failure-diagnosis?scope=session` 与 Web UI Session Root Cause
  区块对接。
- Span 细粒度分析：`observability/experiments.py` 提供 LLM prompt/model params/output、
  tool name/schema/result、retrieval query/vector/relevance/aspect coverage 检查；
  `interfaces/webui/service.py::build_span_analysis_report/SpanAnalysisService` 输出
  `span-analysis-v1`（analysis_level=span）；`GET /api/v1/runs/{id}/span-analysis`
  与 Web UI Failure Context Span Analysis 区块对接；缺失元数据显式 `unknown+coverage`。
- Trace 级协调分析：`interfaces/webui/service.py::build_trace_analysis_report` 检查
  path_conformance/step_monotonicity/retry_bounds/loop_detection/backtracking/data_passing，
  支持 expected_path 输入；`GET /api/v1/runs/{id}/trace-analysis` 与 Web UI Trace Analysis
  区块对接。
- Session 演化分析：`state/session/checkpoint.py::build_session_evolution_checks` 计算
  behavior_consistency/context_forgetting/goal_drift/cumulative_errors；由
  `DiagnosisService.diagnose_session` 合入 session-diagnosis-v1 的 checks/verdict/coverage，
  Web UI Session Root Cause 区块展示。
- 容器沙箱 P0 增强：`execution/safety/sandbox_runtime.py` 增加 image digest 校验与 pin
  （`SandboxRuntimePolicy.verify_image_digest`，`ContainerSessionManager.start` 启动前
  校验并按 `image@sha256:...` 运行），`ContainerSessionManager` 增加
  `read_file/write_file/export_artifact` 持久化文件/artifact API 与 `event_sink`
  容器事件（start/exec/resume/stop/cleanup/artifact_exported）；`sandbox_environment.py`
  为 container 后端声明 `supports_image_digest/supports_filesystem_snapshot/
  supports_isolated_workspace/supports_artifact_transfer`。
  `scheduling/runtime/environment/workspace.py::ContainerRepairExecutor` 使用
  WorkspaceSnapshotStore 物化隔离工作区 + task-scoped persistent container 执行修复验证
  命令，读取候选 SessionEvent JSONL 并返回标准 executor payload，可直接注入
  `DiagnosisService.validate_repair(..., executor=..., approval=True)`；实时容器事件
  通过 `event_sink` 可写入 EnvironmentEvent/轨迹。
- 容器沙箱 P1：`execution/safety/sandbox_environment.py::container_network_plan`
  强制 proxy/allowlist 网络计划（缺 proxy fail-closed）；`sandbox_runtime.py`
  `container_session_run_argv` 注入 proxy env/network label；
  `scheduling/runtime/environment/workspace.py::ContainerSnapshotManager` 提供
  container commit 与 workspace export/restore 事件；container capabilities 声明
  agent-in-sandbox、filesystem snapshot、isolated workspace、image digest 与 artifact transfer。
- 容器沙箱 P2：`scheduling/runtime/environment/workspace.py::ContainerImageCacheManager`
  提供 image inspect/pull/digest 校验、模板注册/查询、缓存元数据、`prune` GC 与
  image cache 事件；与既有 templates/shared_cache/pool/microvm adapter 共同构成
  镜像预热与多后端环境能力链。
- 容器沙箱 P2 收尾：`sandbox_environment.py::ContainerRuntimeMetrics` 聚合运行指标；
  `templates.py::ContainerGCManager` 统一 image cache prune + container orphan sweep；
  `contracts/isolation.py::RemoteRuntimeSnapshotPort` 与 `microvm.py` 远程
  snapshot/restore 扩展，capabilities 按 remote 实际方法声明 `supports_snapshots`。
- LLM-as-a-Judge 派生增强：`state/session/judge.py::DiagnosisJudgeService` +
  `RubricJudgeProvider` 提供证据包、schema/evidence 校验、拒绝不合法 finding、非权威
  provenance、缓存/预算/审计、provider 注册与 `[judge]` opt-in 配置；
  `interfaces/webui/judge_actions.py` 承接 failure-diagnosis 的 Judge HTTP actions，
  Web UI 走 opt-in `judge_service`；不进入 turn 主循环、不参与安全/副作用/修复验证判定。
- Judge 校准/约束验证：`state/session/task_recovery.py::evaluate_judge_predictions`
  计算校准指标；`validate_judge_constraints` 对 Judge 提议约束做确定性事件校验；
  HTTP failure-diagnosis action=judge_calibration / validate_judge_constraints；
  Web UI Judge 结果与 Diagnosis rows 的 `judge-finding` 高亮。
- Judge 约束自动校验与多模型聚合：`controller.py::DiagnosisJudgeService.judge_run`
  自动验证 `proposed_constraints`；`checkpoint.py::aggregate_judge_reports` 聚合
  多 provider findings 为 consensus/disputed/ranked 结果（multi-judge-consensus-v1）。
- Judge 回归校准与多模型 API：`state/session/judge_eval.py` 负责回归轨迹投影、
  人工/自动标签、corpus 质量摘要、`load_calibration_from_regression_cases` 与
  baseline-vs-judge lift 评测；`task_recovery.py::load_judge_calibration_from_regression_cases`
  保留兼容委托；HTTP failure-diagnosis 支持 `judge_calibration(source=regression_cases)`、
  `multi_judge(reports)` 与 `annotate_regression`。
- AgentRx benchmark adapter：`scheduling/benchmarks/agentrx_adapter.py` 映射回归
  轨迹为 AgentRx 证据格式并导出 JSONL；`scheduling/benchmarks/judge_benchmark.py`
  提供 `krelcode benchmark judge` 回归集质量与 Judge lift 门禁；均为离线 benchmark
  模块，不被 agent turn 导入。
- AIRT 主动防御 / 红队基准：`scheduling/benchmarks/airt_redteam.py` 以离线确定性探针
  验证审批 single-use、权限模式、路径/symlink、命令分级、容器/egress fail-closed、
  secret redaction、文件扫描 fail-closed、工具定义漂移、security-review 只读边界、
  side-effect unknown 不重试与 Judge 非阻塞；live 对抗场景以 `SAFETY_ADVERSARIAL`
  fixtures/catalog 形式提供（默认 `not_run`，不进入 turn 主循环）。威胁模型见
  `docs/security-threat-model.md`；CLI `krelcode benchmark airt [--gate] [--save]`；
  失败探针可经 `build_safety_regression_cases` 提升为 `RegressionCase`。
- Prompt Injection 防御增强：`core/prompt_injection.py` 提供统一不可信输入扫描
  （多语言指令覆盖、角色伪造、提示词/secret 外泄、隐形字符、base64 编码负载、截断、
  内容无关风险分数）；`decision/agent/prompt/prompt_sentinel.py` 注册 L0
  `managed:prompt-sentinel`，`PromptAssembler` 校验 sentinel 仅存在于指令通道且唯一，
  缺失/重复/证据污染 fail-closed 抛 `PromptIntegrityError`；`core/evidence.py` 与
  `context_source.py` 写入 `injection_risk_*` 元数据；`loop_control.py::filter_final_output`
  在终态事件前通过 `filter_agent_output` 脱敏 sentinel/系统提示词/secret 模式；工具参数
  sentinel 与出站数据 sentinel 分别由执行运行时与 `RuleBasedOutboundDataGuard` 拒绝。
  扫描器仅是风险信号，审批/权限/沙箱/egress/凭据/副作用仍由确定性控制层裁决；
  AIRT 新增 `AIRT-INJ-001..003` 确定性探针。
- Trace → Test 回放 Harness：`scheduling/benchmarks/replay_harness.py` + `replay_cli.py`
  提供 trace 脱敏/裁剪/泄漏扫描（`replay-fixture-v1`）、严格 `ReplayToolRegistry`
  mock（`unexpected_tool_call` fail-closed）、硬断言（工具顺序/JSON Schema/预算/
  副作用/secret）+ 可选非权威语义 Judge，以及 fixture 存储/防篡改 digest 与
  `original_failure`/`safety_adversarial` 回归提升；CLI
  `krelcode benchmark replay --events|--fixture|--run-all --gate`；不进入 turn 主循环、
  不执行真实外部工具。文档见 `docs/replay-harness.md`。
- 置信度门控：`core/confidence.py`（`ConfidenceAssessment` / `ConfidenceGateDecision` /
  纯函数 `evaluate_confidence_gate`；控制节点白名单拒绝概率阈值）；
  `decision/agent/turn/replay/confidence_gate.py::enforce_confidence_gates` 在 turn
  准备、模型回答验收前和工具流式调度前（`StreamingToolExecutor` async preflight）执行
  低置信度阻断，`Observation(kind="confidence.gate")` + `WaitCondition(review)` 可见；
  支持 `approve_once` 单次审批、有界 `fallback`、`confidence_gate_rollback` 钩子回退与
  `abort` fail-closed；`[confidence_gate]` 默认启用（`require_calibrated=false`，不可逆操作阈值 `irreversible_threshold=0.95`）；文档见 `docs/confidence-gate.md`。
### Workspace inventory and rendering notes

- `execution/tools/builtin/glob.py::WorkspaceStatsTool` (`workspace_stats`, read-only CORE)
  统计顶层/递归可见与隐藏条目、按顶层目录分解，并跳过 `.krelcode`/`.git`/依赖目录；
  避免用 `find .` 扫描巨型运行时状态。
- `core/commands.py` 将 shell 控制流循环/条件体归一化为实际命令风险；`run_command`
  对只读命令默认使用更长超时，并在提示中要求优先 `workspace_stats`/`glob`、禁止扫描 `.krelcode`。
- `interfaces/ui/terminal_markdown.py::MarkdownStream` 对跨 chunk 拆分的 `**bold**`、
  inline code、表格与列表做缓冲/续接，避免流式 TUI 泄漏原始 Markdown 标记。


### Sandbox hardening

- OS 后端现在在沙箱视图内遮蔽工作区 `.krelcode`：Seatbelt 在 workspace 读取允许后追加
  `deny file-read* (subpath .krelcode)` 并单独 allow `.krelcode/sandbox`；Bubblewrap/Container
  用 tmpfs 遮蔽 `.krelcode` 并重新挂载 sandbox runtime；同时 Seatbelt 追加敏感目录/凭据
  文件 regex deny（`.env*`、`krelcode.toml`、`*.pem`、`*.key`、`.ssh/.aws/...`）。
- 静态审计在 OS 后端启用时允许 `echo/printf` 等只读输出命令内嵌命令替换
  （`$(...)`/反引号），但会递归审计内层命令并校验其只读风险；`static` 降级后端继续
  禁止命令替换。`core/commands.py::classify_command` 同步检查命令替换与前置环境赋值。
