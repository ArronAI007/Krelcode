# Krelcode Agent 可观测性与消融实验

## 1. 定位

Web UI 不是 CLI 内部的一个渲染分支，而是与 CLI/TUI、SDK、IDE 并列的前端：

```text
                   ┌── CLI / TUI       krelcode
                   ├── Web UI          CLI 生命周期内的同步前端
AgentRuntime ──────┼── Python/TS SDK   stream-json
  EventBus         ├── VS Code
  Session API      └── JetBrains
        │
        ▼
ObservabilitySink（旁路）
        │
        ├─ SecretRedactor
        ├─ bounded queue
        └─ append-only JSONL
                 │
                 ▼
          localhost Web Gateway
             HTTP + SSE
```

`AgentLoop`、Provider、Tool、MCP 不导入 Web 代码。Web 进程退出、SSE 慢连接、日志写入失败
或事件投影失败，都不能向 Agent 主流程传播。

## 2. 启动

Agent 默认把脱敏后的观测事件写到当前 workspace：

```bash
krelcode
```

执行 `krelcode` 进入交互式 REPL 时，会在同一 CLI 进程内自动启动 Web 前端并打印一次性
token URL；不需要额外命令。服务随 CLI 启动，并在 CLI 退出时关闭。headless、pipe 与
stream-json 默认不监听端口：

```toml
[webui]
enabled = "auto"      # auto / true / false
host = "127.0.0.1"    # 只允许 loopback
port = 8765
port_scan = 10
open_browser = false
```

也可以按本轮覆盖：

```bash
krelcode --webui       # 强制启动
krelcode --no-webui    # 关闭
```

服务只允许绑定 loopback，启动时生成随机 token。浏览器第一次通过带 token 的 URL 打开后，
token 会兑换成 `HttpOnly + SameSite=Strict` cookie，并从地址栏移除。

关闭 Agent 侧记录：

```bash
krelcode --no-observability
```

或在配置中关闭：

```toml
[observability]
enabled = false
```

## 3. 存储布局

```text
.krelcode/observability/
  active-experiment.json        # 下一轮实验 profile，Web 写入
  runs/
    <run-id>/
      manifest.json             # 运行前冻结的 RunManifest
      events.jsonl              # 带 sequence 的 EventEnvelope
      visible-output.jsonl      # 浏览器实际渲染首个进度/实质输出的确认
  logs.jsonl                  # 结构化评测 Logs（run/trace/severity/attributes）
```

评测 Logs 与事件日志分离：`events.jsonl` 是事实源，`logs.jsonl` 是内容轻量的诊断日志，
记录关键失败/治理/生命周期事件以及 `StructuredLogHandler` 捕获的 Python logging；
Web UI 的 `Logs` 标签页默认只展示当前选中 Run 的日志；可在日志范围中切换为当前会话
（同 `session_id` 的所有 Run）或全部日志，并可按严重级别、run_id、全文查询；
默认排序按范围区分：单 Run/当前会话最早在前（按执行顺序阅读），全部日志最新在前，均可通过
排序选择器切换；后端按 `(timestamp, 文件顺序)` 严格排序，通过 `GET /api/v1/logs`
（支持 `run_id` / `session_id` / `severity` / `source` / `q` / `order=asc|desc`）读取。

其中交互日志包含完整内容（写入前统一经过 `SecretRedactor` 脱敏）：

- `source="llm_interaction"`：`prompt_messages`（完整 system/user/assistant/tool 消息）、
  `prompt_tools`（工具 schema）、`completion_text` 与 `completion_message`、`usage`；
- `source="tool_execution"`：`input/arguments`、完整 `output`（含 large-output 原文引用）、
  `output_blocks`、结构化 `data`、`execution`、`diagnostics`，以及 `side_effects`
  （`side_effect_observed`、`environment`、`artifact_refs`、`raw_result_ref/logs_ref`、
  `evidence_digest/evidence_keys`、data/诊断等状态变更证据）；
- Web UI Logs 行可展开查看完整 Prompt / 完成文本，或完整工具输入输出与副作用。

目录权限目标为 `0700`，文件为 `0600`。事件采用 append-only JSONL；队列满时发生丢事件，
消费者通过 `sequence` 缺口识别不完整 trace，而不是静默假设数据连续。

## 4. EventEnvelope

```json
{
  "schema_version": 1,
  "event_id": "…",
  "run_id": "…",
  "sequence": 12,
  "timestamp": 1795571453.99,
  "source_timestamp": 1795571453.80,
  "observed_at": 1795571453.99,
  "session_id": "…",
  "turn_id": "turn-1",
  "step": 2,
  "span_id": "call-abc",
  "parent_span_id": "run-id",
  "kind": "tool",
  "name": "tool_call_started",
  "payload": {
    "tool_call": {
      "id": "call-abc",
      "name": "read_file",
      "arguments": {"path": "src/app.py"}
    }
  }
}
```

`kind` 的稳定分类包括：`run / step / query / model / tool / permission / context /
memory / plan / interaction / hook / job / subagent / error`。

`source_timestamp` 表示事件生产者能够确认的原始时间；原生 EventBus 事件没有单独原始
时间时，它与 `observed_at` 相同。`observed_at` 是观测订阅者接收事件的时间。模型和工具
结果会额外保留真实执行起止时间，避免把投影/落盘时间误当成执行耗时。

工具完成事件包含内容轻量的 `execution` 事实：

```text
action_id / runtime / status / error_category / retryable
started_at / ended_at / duration_ms
side_effect_observed / environment / artifact_refs
evidence_digest / evidence_keys / cost
```

正文是否出现由字段级采集策略决定，但 runtime、状态、耗时和证据摘要不受正文关闭影响。

每次真实 Gateway 模型请求都会产生 `llm_attempt_completed` 模型事件。Trace 中的
`model_call_id`、`attempt_id` 与 Gateway Attempt 指标和成本账本使用同一组标识，
并携带 provider/model、route、TTFT、首 Token/正常完成时间、Token、usage source、
结算状态、价格版本和错误类别。

### 规范 Agent 执行语义

原始事件名是传输与兼容协议；跨应用查询和 Trace 展示使用独立的规范语义层：

| 语义 | Krelcode 映射 |
|---|---|
| `RUN` | 一次 Run journal（`RunManifest.run_id`）的容器根；一个 Run 可包含多个用户 turn，是语义 Trace 的唯一根节点 |
| `ENTRY` | 一次用户 turn 的入口：每个 `RunStarted` 对应一个 `ENTRY`，通过 `turn_id` 区分；父节点为 `RUN` |
| `AGENT` | 主 Agent，以及 `SubagentSpawned/Finished` 建立的独立子 Agent |
| `WORKFLOW` | `RunStarted.workflow` 中冻结的任务工作流 |
| `STEP` | 显式 `LoopPhase` 中的一轮 `StepStarted` 迭代 |
| `LLM` | 每个 `LLMAttemptCompleted`，包括正常调用、重试、回退和摘要调用 |
| `TOOL` | 每次实际工具执行；起止优先使用 `ToolExecutionResult.started_at/ended_at` |
| `RETRIEVAL` | Knowledge 检索与召回 |
| `MEMORY` | 明确的 Memory 查询、写入和治理操作 |
| `GUARDRAIL` | Security Decision、Hook、Middleware、Permission、Acceptance |
| `COMPACTION` | Microcompact/Structured Compact；摘要模型是它的 `LLM` 子节点 |
| `HITL` | 审批、补充信息和人工审核；等待状态可跨 Trace 通过 Link 关联 |
| `INTERRUPT` | 用户、模型、工具或 Action 的中断及已产生结果 |

每个规范 Span 由 `contracts/agent_semantics.py` 同时给出结构角色（`role`）与可选的
细分类型（`subtype`）：

- `role = container`：`RUN / ENTRY / AGENT / WORKFLOW / STEP`，只表达层级与上下文；
- `role = operation`：`LLM / TOOL / RETRIEVAL / MEMORY / GUARDRAIL / COMPACTION / HITL / INTERRUPT`，
  是实际执行/业务操作，Business Flow 的阶段只取这一类；
- `role = infrastructure`：`INFRASTRUCTURE`，只表达沙箱/MCP/运行时等执行边界，不进入业务阶段；
- `subtype`：为宽泛操作补充稳定细分，不改变枚举与 OTel operation：
  - `GUARDRAIL`：`security_decision / permission / hook / middleware / acceptance`
  - `HITL`：`approval / user_input`
  - `MEMORY`：`load / search / write / candidate / forget / governance`

角色与 subtype 由纯函数 `semantic_kind_role()` / `semantic_span_subtype()` 派生，
写入 `AgentSemanticSpan.to_dict()`、Execution Health 的 `kind_health[].role`、
Business Flow 阶段字段与 OTel 的 `krelcode.semantic.role/subtype` 属性；事件存储
和既有 `kind` 枚举值保持不变。

规范 Span 的父子关系来自真实调用关系：

```text
RUN（Run journal 容器，唯一根）
└── ENTRY（每 turn 一个；turn_id 区分）
    └── AGENT main
        ├── WORKFLOW
        │   └── STEP
        │       ├── GUARDRAIL
        │       ├── LLM
        │       ├── TOOL
        │       │   ├── HITL / GUARDRAIL
        │       │   ├── RETRIEVAL / MEMORY
        │       │   └── AGENT subagent
        │       │       ├── STEP
        │       │       │   ├── LLM
        │       │       │   └── TOOL
        │       │       └── COMPACTION
        │       └── COMPACTION
        │           └── LLM summary
        └── STEP
```

**事件命名与 turn 语义**：`RunStarted` / `RunFinished` / `RunFailed` / `RunCancelled`
是既有传输协议名（为兼容保留），在当前实现中**每个用户 turn 各发一次**；同一
`run_id` 的 `RUN` 容器会把多次 turn 的事件合并到同一个 `RUN` span 下，并把每次
`RunStarted` 投影成独立的 `ENTRY`。因此：

- `RUN` 对应 journal 作用域（`RunManifest` / `events.jsonl` 的一次进程运行）；
- `ENTRY` 对应用户交互的一轮 turn（`turn_id`）；
- 多 turn 的语义 Trace 仍是单 root（`RUN`），每个 `ENTRY` 有独立子 Agent /
  Workflow / Step，不会因为重复 `RunStarted` 产生多根或 span id 冲突。

事件本身已携带 `trace_id/span_id/parent_span_id`：`AgentLoop` 在发射时用
`core/trace_spans.py` 绑定 `run → turn（TaskStateChanged）→ step → model/tool`，
审批事件挂在对应 tool span 下。`semantic_trace` 优先复用事件里的 span id
作为 `RUN` 根（旧会话无 span 时合成），每次 turn 的 `ENTRY` 使用稳定的合成 id，
跨进程/跨语言消费者因此不必复刻投影算法：按事件自带 span 组事件链，按
`RUN → ENTRY(turn) → AGENT → WORKFLOW → STEP` 解读语义 Trace 即可。

工具 Span 不把审批等待算入实际执行窗口；Guardrail 和 HITL 保持独立节点，并通过
`target_span_id` 指向被保护的 LLM、TOOL 或 AGENT。子 Agent 的模型与工具节点来自
带父 `tool_call_id` 的子事件 Feed，并真实挂在派发 TOOL 下。

### 业务流视图（Business Flow）

语义 Trace 是技术调用树；业务流视图是在它之上增加的可读聚合层：

```text
Session（session_id 关联维度，不是 Span 根）
├── Business Flow #1（workflow / turn）
│   ├── 业务阶段：模型调用 · …
│   ├── 业务阶段：工具调用 · …
│   └── 业务阶段：安全决策 / 审批 / 检索 / 压缩 …
└── Business Flow #2
```

- 边界：每个语义 `ENTRY`（turn）生成一条 Business Flow；若 `RunStarted.workflow`
  （或 `RunStarted.payload`）携带显式 `business_flow_id`，同一 `run_id` 内相同 id 的
  turn 会合并成同一条流程；
- 阶段：取 `ENTRY` 子树下 `role == "operation"` 的语义 Span
  （`LLM/TOOL/RETRIEVAL/MEMORY/GUARDRAIL/COMPACTION/HITL/INTERRUPT`），保留
  `span_id`、`role`、`subtype` 用于下钻 Semantic Trace；阶段名默认按类型/子类型 +
  工具/模型推导，事件 payload 中的 `business_stage` / `stage_name` 可覆盖显示名；
- 归属：流程携带 `session_id/run_id/trace_id/turn_id/workflow_id/task_id/task_type`、
  状态、耗时和阶段列表；Session 只作为关联来源，因此同一 Session 可以有跨 Run 的
  多条业务流；
- 只读：`contracts/agent_semantics.py` 定义 `BusinessFlowStage/BusinessFlow/BusinessFlowReport`，
  `observability/health_stats.py::build_business_flow_report()` 从语义 Trace 投影，
  不修改事件、Span 或任务状态；Web UI `Business Flows` 页签和
  `GET /api/v1/business-flows?session_id=…&run_id=…` 消费同一结构。

### Trace Diff 与分叉点分析（Divergence Analysis）

业务流和 Semantic Trace 解决“单条执行怎么看”；Trace Diff 解决“为什么这条失败、
成功那条成功”。它是**只读对比投影**，不会重放模型、工具或副作用：

```text
成功 Run ──┐
           ├── 可比性检查（session / workflow / input / task_type / config）
失败 Run ──┘
           ↓
     阶段序列对齐（Business Flow / 语义 operation Span）
           ↓
  共享前缀 + 第一个结构分叉 + 失败传播链反推的因果分叉
```

- 输入：`success_run_id`、`failed_run_id`；
- 可比性：比较 `session_id`、`workflow_id`/`task_type`、输入指纹和
  `RunManifest` 的 provider/model/config/tool catalog；不一致写入 `warnings`
  并降低 `comparable` 与置信度，不阻塞只读报告；
- 对齐单位：语义 `ENTRY` 子树下的 `role=operation` 阶段（LLM/TOOL/GUARDRAIL/HITL/
  RETRIEVAL/MEMORY/COMPACTION/INTERRUPT），用业务阶段名和语义 Span 双重证据；
  重试的物理 `attempt_id` 会被折叠为逻辑阶段的差异，工具参数只比较 digest；
- 分叉点：
  - `structural divergence`：第一个非 `match` 的对齐阶段（`changed` /
    `only_success` / `only_failed`）；
  - `causal divergence`：从失败侧首个 `failed/denied` 操作 Span 沿父链得到
    `failure_propagation`，再选择位于失败传播链或失败之前的差异作为候选；
  - 类型包括 `tool_selection / tool_arguments / tool_failure / model_route /
    model_outcome / guardrail_decision / approval / retrieval / memory /
    compaction / interrupt / runtime_outcome / acceptance_outcome`；
- 输出包含 `comparability`、`alignments`、`shared_prefix`、`divergence`、
  `failure_propagation` 与 `diff.only_in_success/only_in_failed/changed`；
  证据保留两侧 `span_id` 与 `source_event_ids` 用于下钻；
- 边界：不自动重试/重放；如需验证候选修复，仍使用 `trace_replay` 的副作用安全门禁；
  报告只给带证据的候选分叉，不声明与原执行等价。

API：`GET /api/v1/trace-diff?success_run_id=…&failed_run_id=…`；
Web UI 的 **Trace Diff** 页签提供成功/失败 Run 选择、可比性摘要、分叉点高亮、
对齐阶段列表和失败传播链。

### Span 级健康分数（Span Health Score）

Execution Health 的 `kind_health` 是类型级统计；Span Health Score 则把分数下钻到每个
语义 Span，并作为**独立只读投影**输出（不写回 `AgentSemanticSpan` 事实字段）：

- 统一协议：`score` 0–100，按类型维度加权平均；`grade`：`healthy >= 85`、
  `warning >= 60`、`degraded >= 30`、`critical < 30`；
- 只有 `role=operation` 的 Span 计算自身分；`RUN / ENTRY / AGENT / WORKFLOW / STEP`
  容器 Span 由子节点递归聚合：`min_child*0.50 + avg_child*0.25 +
  (100-failure_ratio*100)*0.15 + (100-retry_ratio*100)*0.10`，且结果不超过
  `min_child + 5`；终态 failed 容器 ≤35、cancelled ≤55；
- 维度按类型区分：LLM（outcome/latency/retry/usage/response）、TOOL（outcome/safety/
  latency/retry/evidence）、RETRIEVAL（outcome/evidence/relevance/latency/index_health）、
  MEMORY（outcome/policy/metadata/latency/integrity）、GUARDRAIL（outcome/policy/
  evidence/latency）、HITL（outcome/wait_time/evidence/consumption）、COMPACTION
  （outcome/compression/preservation/latency）、INTERRUPT / INFRASTRUCTURE；
- 策略语义分离：Guardrail `denied` 代表策略生效（高分，带 `policy_denied` flag，不当作
  失败传播源）；审批拒绝/等待按 HITL 规则处理；空检索、压缩变差、上下文截断、
  side effect `unknown` 等以显式维度扣分与 flag 表达；HITL 等待不计入 TOOL/LLM 延迟；
- 延迟按同 Trace 同类型（TOOL 按工具名、LLM 按模型）P95 归一化，样本不足时回退静态
  基线；缺时间戳/usage/证据时标记 `coverage=partial`；
- 输出字段：`score/grade/severity/dimensions/penalties/flags/coverage/policy_version`；
  `first_failure` 强制 critical，`on_propagation_chain` 只标记传播链；
  `policy_version="span-health-v1"`；
- API：`GET /api/v1/runs/{run_id}/span-health` 返回 `spans/by_span_id/worst_spans/
  summary/metadata`；Web UI Semantic Trace 显示分数徽章，Execution Health 增加
  `Worst Spans` 列表；OTel Span 属性导出 `krelcode.semantic.health_score/health_grade/
  health_severity`。

### 时间旅行调试（Time Travel Debugger）

Web UI **Time Travel** 页签和 CLI `/timeline` 提供基于录制事实的可交互时间旅行：

- **逐 step 录制**：`TimeTravelRecorder` 旁路订阅事件总线，写入
  `.krelcode/time-travel/<session_id>.jsonl`（hash chain），记录 `run_started`、
  `step_started`、`llm_response`（完整 message/usage/model/request digest）、
  `llm_attempt`、`tool_call/tool_result`（参数、结果 digest、execution/side-effect 事实）、
  `approval_*`、`security_decision/guardrail`、`memory`、`compaction`、`context_checkpoint`、
  `plan_updated` 与 `run_finished/failed/cancelled`；每条记录带规范化 history 的增量
  `history_added` 或重置 `history_reset`，可用于校验确定性状态；
- **时间线播放器**：交互拖动/播放任意 step/sequence；检查点状态包含 run/turn/step、
  history tail/digest、active tool calls、待审批与决策、memory ops、compactions、
  files touched，以及关联的 file checkpoint groups、context checkpoints、
  StateCheckpointBundle 引用；
- **确定性回放（recorded facts only）**：`replay_time_travel` 重放并校验每一步
  history digest 与事件 hash chain，**不重新调用模型、不执行工具副作用**；返回
  deterministic/verified/mismatches 与副作用处置列表；
- **分叉与副作用对账**：修改历史某一步输入（文本或工具 JSON 参数）后生成 fork plan：
  后续模型 `rerun_model`，只读工具 `replay_recorded`，已提交副作用有 idempotency key
  时 `reconcile`（复用同一幂等键），否则 `manual_review`，unknown 一律 `manual_review`；
  plan 写入 `.krelcode/time-travel/forks/`，CLI `/timeline fork <n> --edit … [--force]`
  可切换新会话并立即重跑；
- **Workspace Checkpoint（P0）**：`state/session/controller.py` 的
  `WorkspaceCheckpointRecorder` 在 `RunStarted`、每个 `StepStarted`、工具调用前后和
  `RunFinished/Failed/Cancelled` 扫描工作区（排除 `.git/.krelcode/node_modules` 等，
  内容寻址 blob + manifest，限制文件数/大小并显式记录 skipped/coverage），覆盖
  `run_command`、脚本和插件造成的文件变化。`state/session/lifecycle.py` 的
  `WorkspaceSnapshotStore` 提供 `preview_restore`（逐文件 unified diff、missing/conflicts/
  extras 检测）与冲突安全 `restore`：`abort`、`keep_current`、`apply`（冲突需 `--force`）、
  `merge`（基于 parent snapshot 的文本三方合并，失败则显式跳过），应用前先自动创建
  safety snapshot；时间线检查点状态展示对应文件快照与差异摘要；
- **隔离工作区 Fork（P1）**：fork plan 会把目标检查点对应的 workspace snapshot 物化到
  `.krelcode/time-travel/workspaces/<fork_id>/`，记录在 `isolated_workspace`；CLI
  `/timeline fork <n> --edit … --isolated` 不直接在当前工作区重跑，而是输出隔离目录与
  `krelcode --workspace <dir> -m …` 命令；
- **Shadow Git 后端（P2）与 Git 记忆索引（P3）**：`state/storage/state_store.py`
  `ShadowGitStore` 在 `.krelcode/time-travel/shadow.git` 建立独立 bare repo，只写
  `refs/krelcode/*`（不触碰用户 HEAD/index/branches），commit message 带结构化 trailer
  （`Krelcode-Checkpoint/Session/Turn/Step/Event/Phase/Tool/Workspace-Digest`）；
  `memory_index()` 从 shadow commits 生成只读 episodic memory 索引；CLI
  `/timeline git sync|log` 可手动同步/查看；
- **API**：`GET /api/v1/runs/{run_id}/time-travel?sequence=N`、
  `GET /api/v1/runs/{run_id}/time-travel?workspace_snapshot=<id>&preview=1`、
  `POST .../time-travel/replay`、`POST .../time-travel/fork`、
  `POST .../time-travel/workspace-restore`；只读报告不修改历史或运行中任务，文件恢复必须
  显式 mode/force 且先生成 safety snapshot。

### 只读视图契约与故障/决策/工具链投影

WebUI 的所有只读投影都携带显式 `view` 元数据，避免把有损视图误当事实源：
- `view_kind`: `canonical` / `derived` / `lossy`
- `schema_version`、`source`、`canonical_source`、`authoritative`
- `event_cursor`、`event_count`、`truncated`、`derived`、`lossy`、`filters`

已覆盖 Semantic Trace、Execution Health、Span Health、Business Flow、Trace Diff、
Memory Ops、Failure Bundle、Time Travel/Fork/Workspace Restore 和新投影。

新增三个确定性只读投影：
- **Failure Context**（`GET /api/v1/runs/{id}/failure-context?before=40&after=20`）：
  定位首个失败事件，按 `span_id/parent_span_id` 重建因果祖先链，截取失败前后窗口，
  对 payload 应用字段白名单/脱敏，返回 window/truncated 事实；Web UI **Failure Context**
  页签展示摘要、因果链、窗口事件；
- **Decision Chain**（`GET /api/v1/runs/{id}/decision-chain`）：把模型路由、
  安全/审批/HITL、验收、Plan、恢复、压缩、错误分类等决策事件归一为
  `kind/candidates/chosen/reason/policy/sequence/span_id`；
- **Tool Chain**（`GET /api/v1/runs/{id}/tool-chain`）：按工具调用聚合参数摘要、
  审批/安全决策、状态、错误、延迟、side-effect 事实，用于与 Failure Context 交叉定位。

### 容器化修复验证（Container Repair Validation P0）

- `SandboxRuntimePolicy.verify_image_digest()` 校验 `sha256:<64hex>` 并通过
  `image inspect` 验证镜像 digest；`ContainerSessionManager.start()` 对带
  `image_digest` 的 `ContainerSessionPolicy` 强制先校验，`run` argv 使用
  `image@sha256:...` pin；
- `ContainerSessionManager` 新增 `read_file()` / `write_file()` /
  `export_artifact()`，并支持 `event_sink` 输出 container.started/exec/resumed/
  stopped/cleaned_up/artifact_exported 事件（含 container_id、session_id、image_digest、
  exit_code、duration_ms、artifact path 等）；`sandbox_environment.py` 对外声明
  container 后端支持 image digest、filesystem snapshot、isolated workspace 和 artifact transfer；
- `scheduling/runtime/environment/workspace.py::ContainerRepairExecutor`：
  `WorkspaceSnapshotStore.snapshot/materialize` 生成隔离工作区 → 创建 task-scoped
  persistent container（workspace bind + named volume）→ 执行修复验证命令 → 读取
  `/workspace/.krelcode-validation-events.jsonl` 候选事件 → cleanup；注入
  `DiagnosisService.validate_repair(..., executor=..., approval=True)` 后完成
  before/after 验证，默认仍要求审批与隔离，不绕过副作用规则。

### 容器沙箱 P1：Egress Proxy、Snapshot 与 Agent-in-Sandbox 能力

- **Egress/网络策略**：`execution/safety/sandbox_environment.py::container_network_plan`
  从 `ContainerSessionPolicy.metadata` 读取 `network_proxy_url`/`network_allowlist`/
  `network_name`/`require_egress_proxy`：无网络强制 `--network none`；开启网络且配置
  proxy 时注入 `HTTP_PROXY/HTTPS_PROXY/ALL_PROXY/NO_PROXY` 与
  `krelcode.network_mode=proxy` 标签；声明 allowlist 但未配置 proxy 时 fail-closed
  拒绝直接 bridge 出网；返回 `enforced` 计划供审计/事件使用；
- **容器/工作区快照**：`scheduling/runtime/environment/workspace.py::ContainerSnapshotManager`
  提供 `commit()`（docker/podman/nerdctl commit 容器为镜像）、
  `export_workspace()` / `restore_workspace()`（`cp` 导出/恢复 workspace），支持
  `event_sink` 发出 `container.snapshot_committed/workspace_exported/workspace_restored`；
- **Agent-in-Sandbox 能力**：`sandbox_environment.py` 对 container 后端声明
  `supports_agent_in_sandbox=True`、`supports_filesystem_snapshot=True`、
  `supports_isolated_workspace=True`、`domain_egress_control=True`、
  `supports_image_digest=True`、`supports_artifact_transfer=True`，并列出
  `persistent_exec/file_api/artifact_export/egress_proxy/agent_in_sandbox` 能力。

### 容器沙箱 P2：镜像模板/预构建缓存与 GC

- 新增 `scheduling/runtime/environment/workspace.py::ContainerImageCacheManager`：
  - `ensure_image(image_reference, digest="", allow_pull=True, template="")`：
    先用 `image inspect` 验证本地镜像与 digest；缺失时按策略 `pull`，pull 后重新 inspect
    校验 digest；缓存元数据到 `<cache_dir>/<image>.json`（0600），命中缓存不重复 pull；
  - `register_template()` / `list_templates()`：把 project/repo 模板名绑定到已验证
    image reference + digest + metadata（dependency/pytest 等）；
  - `prune(keep=..., max_age_seconds=..., remove_from_engine=..., dry_run=...)`：
    按 keep/年龄清理缓存条目，可选执行 `image rm`，失败显式记录；
  - `stats()` 汇总缓存条目与模板数量；`event_sink` 发出
    `container.image_cache_hit / image_pulled / image_pruned`；
- 与既有环境模板（local/shell/code/aio）、`LocalWorkspaceSharedCache`、Environment Pool/
  remote MicroVM adapter 组合，形成模板→镜像预热→容器会话→artifact/快照→GC 的链；
- 多后端能力仍由 Environment RuntimePort / Isolation Backend Manifest 声明，容器后端
  可作为本地执行/修复验证后端，远程 MicroVM 保留远程隔离扩展端口。

### 容器沙箱 P2 收尾：指标、统一 GC 与 Remote Runtime Snapshot

- `execution/safety/sandbox_environment.py::ContainerRuntimeMetrics` 可作为
  `event_sink` 消费容器事件，聚合 containers_started/active、exec_count/failures、
  total/avg duration、artifact_exports、image_pulls/cache_hits/pruned、
  snapshots_committed、workspace_exports/restores、by_container；
  `build_container_runtime_metrics(events)` 支持离线事件汇总；
- `scheduling/runtime/environment/templates.py::ContainerGCManager` 统一编排
  `ContainerImageCacheManager.prune`（支持 `max_images` 保留最近使用镜像）与
  `ContainerSessionManager.sweep_orphans`，支持 dry-run、remove_volumes、
  remove_from_engine，并发出 `container.gc_completed` 事件；
- **Remote multi-backend snapshot/restore**：`contracts/isolation.py` 新增
  `RemoteRuntimeSnapshotPort`（可选 snapshot/restore 协议）；
  `scheduling/runtime/environment/microvm.py::RemoteMicroVMEnvironmentProvisioner`
  支持远程 snapshot/restore（返回 `EnvironmentSnapshotRef`、更新实例 workspace/metadata），
  `supports_snapshots` 根据 remote 能力真实声明，不支持时显式拒绝；
- 至此容器沙箱链完整覆盖：image template/cache → session start/exec/file/artifact →
  egress proxy → workspace/container snapshot → metrics → unified GC。

### 可选派生摘要（Derived Summary）

`interfaces/webui/service.py::DerivedSummaryService` 提供 opt-in 的非权威摘要派生视图：
- 默认关闭（`[webui].summary.enabled = false`），启用时需配置 `max_chars`（默认 1200）、
  `max_calls_per_run`（默认 5）、`cache_ttl_seconds`（默认 3600）；
- 从 Failure Context / Decision Chain / Tool Chain / Narrative 构造内容受限的输入上下文，
  以 context digest + provider + prompt version + max_chars 为缓存 key，写入
  `.krelcode/observability/summaries/<run_id>/<digest>.json`（0600）；命中缓存不消耗调用预算；
- 每 run 有调用预算记录（`.krelcode/observability/summaries/budget/<run_id>.json`），
  超限显式返回 `summary_budget_exhausted`，provider 异常显式返回 `summary_provider_error`；
- 默认 provider 为确定性离线 `ExtractiveSummaryProvider`，可通过 `SummaryProvider` 协议注入模型
  provider；输出经过 redactor 与长度截断；
- 响应显式带 `provenance: {authoritative: false, derived: true, synthesized: true, ...}`
  与 `view: {view_kind: "derived", lossy: true}`，不覆盖事实事件；
- API：`POST /api/v1/runs/{id}/summary`（body 可选 `{"force": true}`）；Web UI
  Failure Context 页签提供“生成摘要”按钮并展示 provider/缓存/预算/非权威标记。
  未启用时端点返回 403 `summary_disabled`，不静默生成。

### 证据化诊断层（MAST / AgentRx / AgentDebug 借鉴）

`interfaces/webui/__init__.py` 提供只读派生诊断投影：
- **约束检查日志**（AgentRx 思路）：从安全决策、审批、工具 Schema/执行、副作用状态、
  Acceptance、Run 终态等确定性事实生成 `constraint_checks`，每条带
  `constraint_id/source/verdict/method/sequence/span_id/evidence/detail`；
- **协作失败 detector**（MAST 思路）：检测重复同参同结果工具循环、handoff 缺少
  required facts、reasoning-action mismatch 启发式、过早终止/验收失败；
- **诊断报告** `build_diagnosis_report()`：输出 `critical` 关键步骤、
  `root_cause_candidates`（按最早非症状排序）、`symptoms`（带 `caused_by`）、
  `failure_families`（technical/coordination/verification/constraint）、
  `recovery_suggestions`、`rerun_plan`（默认 `plan_only`，要求隔离工作区和审批，
  side-effect 风险显式标记）；全部带 derived/lossy/non-authoritative `view`；
- **Rerun 安全边界**：`rerun_plan.modes = [plan_only, replay_recorded, simulated, live]`，
  默认 `plan_only`；live 必须使用隔离工作区并经过副作用对账，不自动执行；
- **Error Hub 回归包**（AgentDebugX 思路）：`DiagnosisService.export_regression()`
  写出脱敏 `regression-case-v1` 到 `.krelcode/observability/regression-cases/`（含
  diagnosis + 白名单 failure bundle，0600）；
- API：`GET /api/v1/runs/{id}/failure-diagnosis`（诊断报告）、
  `POST /api/v1/runs/{id}/failure-diagnosis`（导出回归包）；Web UI Failure Context
  页签新增 Diagnosis 区块、约束/根因候选/rerun plan 展示与“导出回归包”按钮。

### Session 级动态演化分析（Behavior / Context / Goal / Errors）

Session 级诊断在跨 Run 聚合之外增加四项确定性演化检查
（`state/session/checkpoint.py::build_session_evolution_checks`，由
`DiagnosisService.diagnose_session()` 聚合，API `GET /api/v1/runs/{id}/failure-diagnosis?scope=session`）：
- **behavior_consistency**：跨 Run 比较 model/provider、工具集合（Jaccard）和同工具成败结果；
  模型/工具切换、结果不一致显式 warn；缺元数据 unknown/missing；
- **context_forgetting**：检查 context dropped/warning、之前有 memory/knowledge/context 注入
  而后续 Run 缺失注入、重复目标但无上下文注入；重复目标无上下文 fail，其余缺失/压缩 warn；
- **goal_drift**：提取 `run_started` goal 做 token Jaccard 与 task_type 比较；严重偏离或
  task_type 变化 fail/warn，阈值显式输出 goal_similarities/task_type_changes；
- **cumulative_errors**：跨 Run 聚合 failed_run/error/constraint/finding 和 failure class
  重复次数，连续失败/重复类别累积 warn/fail；
- 返回每个 check 的 `verdict/coverage/evidence/detail/metrics`，以及 session 整体
  `verdict/coverage`；Web UI Session Root Cause 区块展示四项演化检查。

### Trace 级执行协调分析（Path / Retry / Loop / Data Passing）

`interfaces/webui/service.py::build_trace_analysis_report()`（`SpanAnalysisService.analyze_trace()`，
`GET /api/v1/runs/{id}/trace-analysis?expected_path=a,b,c`）分析一次完整执行的步骤协调：
- **path_conformance**：检查 `run_started`/终态事件边界、终态后事件、执行前活动；支持
  调用方传入 `expected_path`（token：`run_started/model/tool/approval/retrieval/memory/context/finish`）
  校验缺失步骤与顺序违反；无期望路径时做结构规范校验并标记 `coverage=partial`；
- **step_monotonicity**：检测 `step_started` 编号回退/backtracking；
- **retry_bounds**：统计 `llm_attempt_completed.attempt_index`，超过 10 次 fail，高重试 warn；
- **loop_detection**：按 tool name + arguments digest 识别重复工具调用签名，>=3 fail、=2 warn；
- **backtracking**：统计 `recovery_decided` 的 `replan` 次数，过多显式 warn/fail；
- **data_passing**：校验 LLM 请求的 `tool_calls` → `tool_call_started/completed` 的 id/name/参数
  一致性、缺失工具结果、工具结果未被后续模型消费、approval/security 悬空引用、
  subagent handoff 缺失 required facts；输出 `verdict`、`coverage`、`flags` 与 derived view；
- Web UI Failure Context 页签新增 **Trace Analysis** 区块展示 path/retry/loop/data passing 检查。

### Span 级细粒度分析（LLM / Tool / Retrieval）

`interfaces/webui/service.py::build_span_analysis_report()`（由
`SpanAnalysisService` / `GET /api/v1/runs/{id}/span-analysis` 暴露，分析检查逻辑在
`observability/experiments.py`）对 operation span 做细粒度检查，并显式标注
`verdict`（pass/warn/fail/unknown）与 `coverage`（full/partial/missing）：

- **LLM 调用 span**：
  - `prompt_context`：检查 request message count/digest；缺失时 `unknown`，context
    dropped/incomplete 时 `warn`，空请求 `fail`；
  - `model_parameters`：检查 `temperature`（0–2，>1.5 warn）、`top_p`（0–1，
    >0.95 warn）、`max_tokens`（>0）；无参数元数据时 `unknown/missing`；
  - `output_consistency`：失败/空输出/截断、expected digest、expected JSON format、
    expected content 等一致性检查；无期望 oracle 时 `pass/partial` 并注明；
- **Tool 调用 span**：
  - `tool_name`：缺失、`tool_not_found`、started/completed 名称不一致时 fail；
  - `arguments_validation`：`invalid_arguments_json`/`schema_validation`/缺失参数、
    内置 object schema required/type 校验；无 schema 时 `pass/partial`；
  - `result_validation`：缺少完成事件、`is_error`、execution failed、`invalid_result`/
    `output_schema_validation`、可选 `expected_output_range` 越界检查；
- **Retrieval span**：
  - `query_quality`：空 query、向量范数/质量数值范围、cosine 质量阈值、stale index；
    缺向量元数据时 `unknown/partial` 或 `missing`；
  - `relevance`：空检索 fail、缺 relevance scores `unknown/missing`、低分/负分 warn/fail；
  - `aspect_coverage`：required_aspects vs covered_aspects 缺失 fail、数值覆盖率阈值、
    缺 coverage 元数据 `unknown/missing`。
- 响应包含 per-span checks/evidence/flags 与 LLM/TOOL/RETRIEVAL verdict 汇总；Web UI
  Failure Context 页签新增 **Span Analysis** 区块展示汇总与失败/缺失项。

### 三层根因分析：Span → Trace → Session

Krelcode 现在显式区分三个分析层级，并通过 `analysis_level` 标注：
- **Span 级**：`observability/health_stats.py::build_span_health_report()` /
  `GET /api/v1/runs/{id}/span-health`，按 span 类型评分、first_failure/propagation、
  flags/dimensions/penalties；
- **Trace/Run 级**：`build_diagnosis_report()` / `GET .../failure-diagnosis`，聚合
  Failure Context + 确定性约束日志 + 协作 detector + earliest root cause candidate/
  symptoms + recovery suggestions + rerun plan；
- **Session 级**：`DiagnosisService.diagnose_session()` /
  `GET /api/v1/runs/{id}/failure-diagnosis?scope=session`，聚合同一 session 下多个
  run 的 trace-level diagnosis，输出 `session_critical`（最早失败 Run/事件）、
  `runs` 摘要、`recurring_patterns`（跨 Run 重复模式）、`constraint_issue_counts`、
  session 级 root causes/recovery suggestions；Web UI Failure Context 新增
  **Session Root Cause** 区块展示 Session → Runs → Patterns。

### 修复验证闭环（Repair Validation）

`DiagnosisService` 在诊断之上补齐修复验证闭环：
- `plan_repair()` 生成 `repair-plan-v1`：绑定 `fix_id`、diagnosis、target critical、
  mutation、`default_mode=plan_only`、`approval_required`、`requires_isolated_workspace`、
  `side_effect_review_required` 与执行前置条件；持久化到
  `.krelcode/observability/repairs/<fix_id>.json`；
- `validate_repair()` 支持三种证据路径：
  1. `candidate_events` / `candidate_run_id`：对外部隔离 rerun 产出的候选 Run 做
     before/after 对比；
  2. 注入 `executor(plan)`：必须先 `approval=True`，否则返回 `awaiting_approval`；
     executor 异常显式返回 `failed` + `errors`；
  3. 无候选证据时返回 `not_run`（plan only），不伪造验证成功；
- 对比指标：`run_succeeded / acceptance_passed / constraint_violations /
  collaboration_findings / error_events / tool_errors / llm_errors`，输出 `deltas`；
- verdict：`verified`（修复后成功且基线未成功）、`failed`（候选失败/回归）、
  `inconclusive`（有改善但未证明完成、或基线本来也成功、或无变化）；`fix_validated`
  只在 verified=True / failed=False / 其余=None；
- 报告持久化到 `.krelcode/observability/validations/<fix_id>.json`（0600），带
  derived/lossy view 与 evidence；
- API：`POST /api/v1/runs/{id}/failure-diagnosis` 支持
  `{"action":"plan_repair","edit":...}` 与
  `{"action":"validate_repair","candidate_run_id":...}`（也接受 `candidate_events`）；
- Web UI Failure Context Diagnosis 区块提供“生成修复计划”、候选 Run 选择和
  “验证候选 Run”，展示 validation_status / fix_validated / before-after deltas。

### Judge 多模型一致性与自动约束验证

- `DiagnosisJudgeService` 现在会解析 provider 返回的 `proposed_constraints`，并自动调用
  `validate_judge_constraints` 对当前事件做确定性校验，结果写入 judge 报告的
  `proposed_constraints` / `rejected_constraints`；默认 Rubric provider 在发现 critical
  时提议 `event_absent:run_failed` 作为示例约束，verdict 仍由确定性 validator 决定；
- 多 Judge 一致性：`state/session/checkpoint.py::aggregate_judge_reports(run_id, reports)`
  聚合多 provider 结果，按 `(mode, sequence, span_id)` 投票，输出
  `multi-judge-consensus-v1`：`provider_count/providers`、majority threshold、
  `consensus_findings`（agreement/avg_confidence/evidence 合并）、
  `disputed_findings`、`ranked_root_causes`、`unanimous`；所有结果仍为
  derived/non-authoritative，不修改确定性诊断与安全判定。

### Judge 回归样本校准与多模型聚合 API

- `state/session/task_recovery.py::load_judge_calibration_from_regression_cases()`
  从 `.krelcode/observability/regression-cases/*.json` 读取回归样本（diagnosis.critical
  作为 expected mode/sequence，内置 `judge_report.findings` 或外部 predictions 作为预测），
  直接产出 `judge-calibration-v1`，把 Judge 校准接入已保存回归样本；
- HTTP `POST /api/v1/runs/{id}/failure-diagnosis` 新增：
  - `{"action":"judge_calibration","source":"regression_cases","predictions":[...]}`
  - `{"action":"multi_judge","reports":[...]}` 返回 `multi-judge-consensus-v1`；
- 多 Judge consensus/disputed/unanimous 聚合与回归校准均保持 derived/non-authoritative 语义。

### Judge 校准评测与提议约束的确定性验证

- **Judge 校准**：`state/session/task_recovery.py::evaluate_judge_predictions(cases, predictions)`
  输出 `judge-calibration-v1`：case exact/mode/step accuracy、precision/recall/f1、
  TP/FP/FN、evidence_grounding_rate、confidence_bins、per_mode 与逐 case 明细；
  API `POST /api/v1/runs/{id}/failure-diagnosis` action=`judge_calibration`（body
  `{cases, predictions}`）；
- **Judge 提议约束验证闭环**：`validate_judge_constraints(proposals, events)` 对
  Judge 提出的约束做确定性校验，支持 `event_present / event_absent /
  tool_name_absent / field_equals / field_not_contains / numeric_bound`，返回
  `judge-constraint-validation-v1` 的 passed/violated/unknown、evidence、rejected_constraints
  （不支持/缺字段 proposal 显式拒绝）；API action=`validate_judge_constraints`；
- **UI 高亮**：运行 Judge 后，Diagnosis detail 中与 finding `sequence` 匹配的条目会加上
  `judge-finding` 高亮样式，Judge 结果仍独立展示为非权威派生视图。

### 可选 LLM-as-a-Judge（证据接地、非权威）

借鉴 AgentRx 的“约束日志 + evidence-grounded Judge”模式，新增
`state/session/judge.py::DiagnosisJudgeService`（由 controller 拆分以保持职责清晰）：
- **证据包**：只喂入 diagnosis 摘要（critical/root candidates/非通过约束/协作 findings/
  rerun plan）+ 最近事件的白名单投影（is_error/error_kind/outcome/decision/reason/
  tool_name 等），不传原始大文本或 secret；记录 `source_digest`；
- **Provider 协议**：`provider.judge(packet) -> {findings, ranked_root_causes}`；默认
  `RubricJudgeProvider`（确定性离线，不调用模型/网络），可注入 LLM provider；
- **输出校验**：finding 必须 mode 在允许集合、sequence 存在、`evidence_refs` 至少包含
  一个真实存在的 `seq:/span:/event:` 引用；不合法/无证据 finding 进入
  `rejected_findings` 可见而非静默丢弃；confidence 截断 0..1，rationale 截断/可 redact；
- **非权威边界**：报告标记 `provenance.authoritative=false / derived=true / lossy=true /
  synthesized=true` 与 `view`（derived/lossy）；不修改任何确定性 verdict、FailureClass、
  approval/sandbox/side-effect 或 RepairValidation 结果；
- **缓存/预算/失败可见**：cache key 绑定 source_digest+provider+prompt_version，
  按 run 限制 `max_calls_per_run`（默认 5），provider 失败/预算耗尽/禁用分别抛
  `judge_provider_error / judge_budget_exhausted / judge_disabled`；
- **API/UI**：`POST /api/v1/runs/{id}/failure-diagnosis` 支持
  `{"action":"judge","force":false}`；Web UI Diagnosis 区块新增
  “运行 LLM Judge（非权威）”按钮，展示 findings/ranked_root_causes/rejected_findings、
  缓存与预算状态。

### Judge opt-in、审计、回归集与 AgentRx benchmark adapter

- **默认关闭（opt-in）**：`[judge].enabled=false` 为默认值；`DiagnosisJudgeService`
  构造参数 `enabled=False`，未启用时抛 `judge_disabled`；Web UI/HTTP 只有在
  `[judge].enabled=true` 且构造了 `judge_service` 后才暴露 `judge` /
  `parallel_judge`，否则返回 403；Judge 不进入 `decision/agent/turn` 同步主循环。
- **可替换且可审计的 provider**：`resolve_judge_provider` 支持 `rubric` /
  `strict-rubric`，也可以代码注入实现 `JudgeProvider` 协议的自定义 LLM provider；
  缓存键严格绑定 `source_digest + provider + prompt_version`；报告输出
  `provider_version`、`cache_binding`、`cache_key`、`budget.hard_cap/clamped` 与
  `advisory` 字段；每次请求写入 `.krelcode/observability/judgements/audit.jsonl`
  （仅元数据，不含事件原文/secret），预算硬上限固定 100，配置超限截断并标记
  `clamped=true`。
- **高质量回归集**：`state/session/judge_eval.py::build_regression_case_record`
  为真实失败轨迹生成 `trajectory`（白名单载荷、secret redaction、有界截断）和
  `labels`（自动取诊断 critical，可用 `annotate_regression_case` 人工覆盖）；
  `build_regression_corpus` 输出 `label_coverage` / `trajectory_coverage` /
  `human_labeled_count` / `modes` 质量摘要；HTTP action `annotate_regression`
  支持人工标注；`load_judge_calibration_from_regression_cases` 优先读取人工标签。
- **Judge lift 评测**：`evaluate_judge_on_regression_cases` 对比确定性诊断基线
  （`diagnosis.critical`）与 Judge 的 root cause 命中，输出
  `judge-regression-eval-v1` 的 baseline/judge metrics、`lift`、
  `improved_cases`、`regressed_cases`、`verdict` 与 `quality_gate`；CLI
  `krelcode benchmark judge --workspace . [--provider rubric|strict-rubric]
  [--json] [--gate] [--require-lift]` 可接入回归门禁（失败不阻塞修复）。
- **AgentRx benchmark adapter**：`scheduling/benchmarks/agentrx_adapter.py` 将
  Krelcode 回归轨迹映射为 `agentrx-case-v1`（`trajectory` 步骤、`constraints`、
  `expected_root_cause`、非权威 provenance/view），通过
  `krelcode benchmark agentrx --workspace . [--output path]` 导出 JSONL；
  仅作为离线 benchmark adapter，不复制 AgentRx 运行时框架、不被 turn/agent 导入。
- **非阻塞保证**：Judge 报告（单 Judge 与多 Judge 共识）显式携带
  `blocking=false`、`can_block_repair=false`、`authority_scope=advisory_only`、
  `deterministic_verdicts_unchanged=true`；即使 Judge 失败/拒绝/给出负面结论，
  `plan_repair` 与 `validate_repair` 的确定性 verdict 与修复验证结果保持不变。

### 显式 DecisionRecorded 事件

`core/context_events.py::DecisionRecorded` 是显式、内容无关的决策事实事件
（`decision_id/kind/candidates/chosen/reason/policy/evidence_digest/actor`），
映射 Session 事件族 `decision`，由 `observability/projection.py` 投影为
`kind="decision", name="decision_recorded"`，并进入 TimeTravelRecorder（`type="decision"`）
与 Decision Chain 投影。当前在合约治理预检（`contract_security`）和验收
（`acceptance`）路径发射；模型路由/安全/审批既有事件继续由 Decision Chain 归一化，
后续核心决策点可按同一契约增量接入，不需要改变存储或前端协议。

### Blob 引用、叙事增量投影与 SDK 轻量埋点

- **统一内容寻址 Blob（`core/fsutils.py::ContentBlobStore`）**：支持
  `blob:sha256:<hex>` 引用、文本/JSON 写入、可选 redactor、去重、`stats()` 与
  `prune(referenced)` GC；TimeTravelRecorder 对超过 2,000 字符的 tool result 内容
  改为 `content_ref` + 有界 preview，避免大输出重复进入事件时间线；CLI
  `/timeline blob get <ref>`、`/timeline blob gc [--dry-run]` 可读取/回收；
- **Narrative 增量投影**：`build_narrative_report(..., after_sequence, limit)` 将事件
  投影为可增量拉取的阶段/模型/工具/决策/上下文叙事节点，返回
  `incremental.cursor / next_after_sequence / has_more / total_available`，供前端
  长任务增量刷新；API `GET /api/v1/runs/{id}/narrative?after_sequence=&limit=`；
- **SDK/扩展轻量埋点**：`core/trace_spans.py::trace_capture / trace_block / traced`
  提供 opt-in 同步/异步装饰器与上下文块，不在 trace_capture 中时接近 no-op；捕获
  参数/返回值有深度、items、repr 上限及敏感 key redaction；异常记录后继续抛出；
  sink 异常只写入 `trace_last_error()`，不破坏被包装函数。

### Memory 操作可观测性（第一类公民）

Memory 的读、写、删除不依赖普通日志，而是进入独立的
`<workspace>/.krelcode/memory/lineage.jsonl` 结构化流（`record_type="memory_operation"`，
权限 0600，最多 20,000 条），同时保留总线事件作为 Trace 投影来源：

- 每条记录有 `operation`：`read / write / delete / candidate / governance`，并携带
  `trace_id/span_id/parent_span_id/turn_id/step/session_id/run_id/task_id/agent_id`；
- OTel 指标导出 Memory operation counters：`krelcode.memory.operations.read/write/
  delete` 与 `krelcode.memory.operations.failures`（label `outcome`；由
  `ObservabilitySink.record_memory_operation` 记录）；后台健康审计同时导出
  `krelcode.memory.health.freshness_age`（scope/status）、
  `krelcode.memory.health.retrieval_relevance`（outcome）、
  `krelcode.memory.health.consistency_conflicts`（scope）与
  `krelcode.memory.health.audit_snapshots`（outcome）；由
  同时记录内容无关的 `fact.grounding` / `verification.l2` Observation：前者带
  claim/evidence/stance ID 与计数，后者只记录触发原因、预算和非权威状态；
  `ObservabilitySink.record_memory_operation` 经 ledger recorder callback 发射）；
- OTel 导出在 `MEMORY` span 上附加 `krelcode.memory.source/confidence/ttl_seconds/
  valid_to/expires_at/read_kind/result_count/deletion.*` 等内容无关属性；
- 写入/治理记录携带 `source/confidence/ttl_seconds/valid_to/expires_at/
  memory_type/origin/stability_layer/sensitivity/revision`，以及 `memory_id/scope/kind`；
- 读记录携带 `read_kind`（如 `context_index`、`tool_search`、`command_list`）与
  `query_digest/query_chars/result_count/related_ids`；不记录记忆正文；
- 失败/拒绝/阻断路径记录 `write_failed / write_blocked / delete_failed /
  delete_blocked` 等 action，metadata 带 `status/error_type/error/retryable`；
- lineage append 使用进程内锁 + `InterProcessFileLock`，跨进程写入不会交错覆盖；
- 上下文召回由 `MemoryLoaded` 事件投影；`memory_search` 工具、`/memory` 读命令、
  TUI `#` 写入、AutoDream 和 Lifecycle Reaper 通过 `MemoryStore` 的 operation recorder
  直接写入独立流；
- Trace/步骤上下文由 `core/trace_spans.py::ExecutionTraceContext` 跨 AgentLoop 与命令层
  传播；没有活动 turn 时生成独立 trace id，保证每条 Memory 操作都可关联到具体 Trace；
- 普通日志 `logs.jsonl` 不承载 Memory 操作记录；`/memory trace` 读取独立流。

### 事件到渲染的最小字段表

任一前端（TUI / Web / SDK / 审计）只订阅事件即可重建一次任务。最小字段集与
本地 `specs/001-harness-baseline/contracts/events.md`（不入库）对齐：

| 要渲染的东西 | 依赖事件 | 字段 |
|---|---|---|
| 用户说了什么 | `RunStarted` | `user_input` |
| 模型流式文本 | `LLMStreamDelta` | `text` |
| 最终答复 | `RunFinished` | `final_text` |
| 工具调用与结果 | `ToolCallStarted` / `ToolCallCompleted` | `tool_call`、`is_error`、`execution.status`、`execution.duration_ms` |
| 工具输出是否落盘 | `ToolCallCompleted` | `content` 中的"全文已存盘"引用或 `metadata.full_output_path` |
| 审批请求与决策 | `ApprovalRequested` / `ApprovalResolved` | `reason`、`decision`、`scope`、`rule_id` |
| 只读/规则放行 | `SecurityDecisionRecorded` | `security.decision`、`security.resource`、`matched_rule_ids` |
| 终止原因 | `RunFinished` / `RunFailed` / `RunCancelled` | `final_text`、`reason`、`termination` |
| 订阅者故障 | `ErrorClassified(code="subscriber_failed")` | `source`、`message`、`details` |

订阅者隔离语义：`EventBus` 默认隔离订阅者异常，失败计数与最近失败可在
`bus.failure_count` / `bus.failures` 读取，并向其余订阅者补发
`ErrorClassified(code="subscriber_failed")`。需要"失败即中断"的宿主使用
`EventBus(strict=True)`。

## 5. RunManifest

每次运行在首个事件前冻结以下信息：

- code version；
- provider / model；
- REPL / print / JSON / SDK / subagent 运行模式；
- 权限模式；
- layered config hash；
- tool catalog hash 与工具名快照；
- experiment id / name / hash / knobs；
- 实验依赖警告。
- W3C `traceparent/tracestate` 和可选 Trace Links。

这使 Baseline 和 Variant 的比较不会把配置变化、模型变化或工具池变化误当成 Prompt 效果。

## 6. Web 页面

- **控制台头部**：工作目录（末两段，完整路径在 `title` 提示）+ 权限模式 +
  `provider/model`（任一侧缺失时自动退化，不会出现 `/model`），与 TUI 状态栏
  的信息口径一致；侧边栏 run 列表显示同样的 `provider/model`；
- **Live Timeline**：模型、工具、Context、Memory、MCP、Subagent、错误事件。
  它的数据只来自磁盘 journal（`run` 的 `events.jsonl`），所以空态必须说清原因：
  没有 run（并显示 Web Gateway 当前观察的 workspace，侧栏底部可见）、会话空闲
  （`live_status=idle`）、会话正在运行但还没有事件、run 已超出空闲宽限期且无事件、
  run 有事件但读不回来，或请求失败（错误同时留在面板里，不只弹 toast）。
  状态词来自 `webui/store.py` 的 `metrics.status`，由
  `tests/test_webui_live_empty_state.py` 钉住两端一致；
- **Trace Tree**：独立标签页（也可从 Semantic Trace 点 span 跳入），展示
  事件 span 链（Run journal → trace → turn → step → span）；支持导出 JSON 与只含错误的失败快照；
- **Business Flows**：独立标签页，按当前 Session 或当前 Run 展示
  `Session → Business Flow → 业务阶段` 视图，可下钻到语义 Trace；阶段保留原始
  `span_id`，默认取 LLM/TOOL/Guardrail/审批/检索/压缩等业务操作；
- **Memory Ops**：独立标签页，只读查询独立 Memory operation ledger，按会话/Run/
  operation/memory id/trace 过滤，展示 source、confidence、TTL、Trace/步骤上下文、
  失败状态与 deletion manifest；顶部 summary 聚合 by_operation/by_status/failures/
  lifecycle_events/lifecycle_failures/lifecycle_by_action/trace_linked/step_linked/
  last_lifecycle_at；`include_user=1`
  会合并 `~/.krelcode/memory/lineage.jsonl` 的用户全局操作（按 event_id 去重），
  Web UI 范围提供“全部（含用户全局）”；响应附带 `reaper` 最近一次生命周期清理
  结果（`.krelcode/memory/lifecycle-state.json`），Memory Ops 顶部展示 processed/
  archived/quarantined/deleted/errors 及最多 8 个条目 ID（其余折叠计数）；
  不展示记忆正文；
- **Time Travel**：独立标签页，逐 step 时间线播放器/滑动条、检查点状态检查、
  确定性事实回放校验与修改输入后的分叉重跑计划（副作用对账矩阵）；
- **Trace Diff**：独立标签页，选择成功 Run 与失败 Run，展示可比性检查、共享前缀、
  结构/因果分叉点、阶段对齐和失败传播链；只读分析，不自动重放；
- **Execution Health**：Span 健康分布、Span Health Score 与 Worst Spans、首次失败与传播路径、最终运行/业务结果、
  用户可见首输出、TPOT/吞吐、Run/Agent/Session Token 与成本、重复工具和失败等
  可行动效率信号；
- **Context Inspector**：token 分布、stable/dynamic、cache hash、cache breakpoint、
  ContextSource、compact 与 memory 事件；
- **Experiments**：安全白名单开关，生成下一轮 profile；
- 工具输入输出与 event payload 默认折叠，可展开查看已脱敏 JSON。

## 7. 实验开关

当前白名单：

| Knob | 作用 |
|---|---|
| `context.enabled` | Context v3 装配 |
| `context.compression` | microcompact / structured compact |
| `context.directory_rules` | 按目录加载规则 |
| `memory.mode` | `off / suggest / auto` |
| `prompt.authoring` | Prompt Authoring Contract 与 Prompt Lab |
| `mcp.enabled` | MCP 工具与 Prompt |
| `tools.disabled` | 从动态工具池移除工具 |
| `features.enabled` | Runtime feature flags |

安全底线不是可消融变量：Sandbox、PermissionMode、网络、auto-approve、managed policy、
凭据路径等不能由实验 profile 修改。

profile 在进程启动时校验并应用，turn 中途不热改。Web 保存成功后只影响下一轮 Run。
CLI 也可以显式指定：

```bash
krelcode --experiment-profile .krelcode/observability/my-profile.json
```

## 8. HTTP / SSE API

```text
GET /api/v1/status
GET /api/v1/runs
GET /api/v1/runs/{run_id}
GET /api/v1/runs/{run_id}/events?after=N
GET /api/v1/runs/{run_id}/stream?after=N
GET /api/v1/runs/{run_id}/trace
GET /api/v1/runs/{run_id}/health
GET /api/v1/business-flows?session_id=…&run_id=…
GET /api/v1/memory-operations?run_id=…&session_id=…&trace_id=…&turn_id=…&operation=…&memory_id=…&status=…&include_user=1
GET /api/v1/trace-diff?success_run_id=…&failed_run_id=…
PUT /api/v1/runs/{run_id}/visible-output
GET /api/v1/experiments/knobs
GET /api/v1/experiments/active
PUT /api/v1/experiments/active
```

实时事件使用 SSE。`after` 或 `Last-Event-ID` 对应 EventEnvelope sequence，浏览器断线重连后
从断点继续；缺口仍可从事件序列中检测。

`trace` 返回规范语义 Span 的扁平列表和嵌套 `tree`（根为 `RUN`，每 turn 一个 `ENTRY`），
Web 的 **Semantic Trace** 页签直接消费该结构。原始 `events` 仍保留，用于审计、重放和下钻。

`health` 是只读投影：它不复制或修改原始事件，也不建立第二套 Token/成本结算。首次
失败、运行时终态和业务 Outcome 分开表达；工具失败后 Agent 继续执行不会被重写成
“任务失败”，而任务被用户接受也不会抹去此前的执行错误。

模型 `TTFT` 只表示模型首 Token；`first_visible_progress_ms` 与
`first_substantive_output_ms` 来自浏览器确认的可见时间。没有浏览器确认时，报告可退回到
首个用户可见事件流并明确标记 `visibility_basis`。`TPOT` 使用首 Token 到正常完成之间
的时间与输出 Token 计算；时间戳或 Usage 缺失时保持 unknown。

## 9. 隐私边界

- 写入前统一执行 `SecretRedactor`；
- API key、Bearer token、Cookie、常见云厂商 token 与 private key 被替换为 `***`；
- image base64 不落盘，只记录类型和字节数；
- 字符串、集合和嵌套深度都有上限；
- 正文按 Prompt、模型输出、工具参数、工具结果、Memory 和路径分类；
- `local-debug / local-default / local / custom` profile 提供环境级默认值，
  且每个字段仍可显式覆盖；
- `include_text_previews = false` 作为兼容开关可一次关闭全部正文类别；
- Web 默认不开放公网，不允许配置非 loopback 地址。

## 10. Metrics、直方图与 OpenTelemetry 映射

指标名称和标签由 `contracts/observability_metrics.py` 集中注册。Task、Session、
Turn、Call、Attempt、Trace 和请求标识只保留在事件、审计与 Trace 中，不能作为指标标签。
当前允许的聚合维度包括 provider、逻辑模型、模型版本、受控 route、outcome、
错误类型、流终止类型、usage source 和结算状态。

Gateway 的 TTFT、Attempt 时长和流式空闲时间通过固定桶直方图聚合。缺失 usage 不计为零：
只有 usage source 可确认且预算结算有效时才导出 Token 与已结算成本；其他请求进入
`krelcode.scheduling.gateway.usage_unknown`。`unknown_hold` 单独计数。

模型 Gateway 还导出以下分段直方图：

```text
krelcode.scheduling.gateway.stage.gateway_pre_upstream
krelcode.scheduling.gateway.stage.upstream_headers_wait
krelcode.scheduling.gateway.stage.headers_to_first_byte
krelcode.scheduling.gateway.stage.first_byte_to_generation
krelcode.scheduling.gateway.stage.generation
krelcode.scheduling.gateway.stage.post_generation
```

重试或 Fallback Attempt 不把前一次 Attempt 的耗时重复计入
`gateway_pre_upstream`。失败请求进入 `krelcode.scheduling.gateway.failures`，并且
`failure_origin` 区分 admission、authentication、policy、routing、upstream
connect/HTTP/stream、client cancel、gateway adapter 和 unknown。

若 Provider 返回稳定请求标识，Attempt 和 Trace 会保留 `provider_request_id` 和
`upstream_http_status`；这些 ID 只用于日志和 Trace 下钻，不作为指标标签。

Gateway Auth、Policy、Quota、Dependency、Protocol 和 Route 决策进入
`krelcode.scheduling.gateway.decisions`。指标只使用 stage、result、action、reason code 和低基数
路由维度，Principal、Task、Trace 和 Request ID 不进入标签。

### MCP 协议观测

MCP 方法级观测使用独立流量分类，不把所有 MCP 流量都计入 TOOL：

```text
tools/call          -> tool
resources/read      -> retrieval
prompts/get         -> prompt
notifications/*     -> notification
initialize / list / 其他控制方法 -> control
```

`krelcode.execution.mcp.calls` 和 `krelcode.execution.mcp.call.duration` 使用 server、method、
traffic_class、transport、protocol_version、direction、outcome 和 error_class 聚合。
`tools/call` 的 Agent TOOL 语义仍由 Tool Span 表达；MCP 指标表达协议代理调用。

独立网络 Gateway 的实例和连接池指标仅在显式配置
`GatewayDeploymentProfile(mode="network")` 时导出；本地单进程 Gateway 默认丢弃这些
样本，不生成无意义的零值连接池数据。

观测流水线自身导出丢事件、写失败、投影失败和 sequence gap。任何这些计数非零都说明
当前 Trace 覆盖不完整。

OpenTelemetry 映射位于 `observability/otel_semconv.py`，使用固定映射版本。GenAI
语义约定仍按 Development 状态处理；核心契约不依赖 OTel SDK。需要导出时由外层适配器
消费映射结果。

`OTelSemanticMapper.map_span()` 将规范语义 Span 映射为 OpenTelemetry 风格的
operation 属性，保留 `RUN/ENTRY/AGENT/WORKFLOW/STEP/LLM/TOOL/...` 类型与原始
`trace_id/span_id/parent_span_id`；OTel SDK/OTLP 仍保持为外层可选依赖。Session
通过资源/属性 `krelcode.session_id` 与 `gen_ai.conversation.id` 关联多条 Trace，
而不是作为 Trace 根 Span。

### OpenTelemetry OTLP/HTTP 导出（可选）

外层适配器位于 `observability/otel_export.py`，默认关闭；只有显式配置
`[observability.otel] enabled = true` 才启用。SDK 是可选依赖，核心安装不引入任何
第三方运行库：

```bash
pip install "krelcode[otel]"
```

```toml
[observability.otel]
enabled = true
endpoint = "http://127.0.0.1:4318"   # 不应包含凭据；会解析为 /v1/traces 与 /v1/metrics
service_name = "krelcode"
export_traces = true
export_metrics = true
timeout_seconds = 10
# headers = { ... }                   # 认证头建议通过环境变量提供，避免写入配置文件
```

支持标准环境变量 `OTEL_EXPORTER_OTLP_ENDPOINT`、`OTEL_SERVICE_NAME`、
`OTEL_EXPORTER_OTLP_HEADERS`（`key=value,key2=value2`，自动 URL decode）。配置中的
`headers` 优先于环境变量；`endpoint` 只接受 http/https 且禁止内嵌用户名密码。

导出语义：

- Trace：`ObservabilitySink.close()` 在 journal 落盘后读取保留事件，经
  `build_semantic_trace()` 生成规范语义 Trace，再逐 Span 映射为 OTLP Span（保留父子
  关系、link、状态、属性，并把原始语义 `span_id` 放入 `krelcode.semantic.*`）；
  写入前已应用 `SecretRedactor`、`ContentCapturePolicy` 和 Trace Retention 采样；
- Metrics：`OTelMetricExporter` 实现 `MetricExporterPort`，通过
  `CompositeMetricExporter` 与本地 `InMemoryMetricExporter` 并行导出；指标名/单位/
  属性仍经过 `OTelSemanticMapper`，只使用已注册的 metric 与低基数标签；
- 失败隔离：缺失 SDK、初始化失败会在启动时通过 `context.note` 告警并继续仅本地观测；
  导出失败不会进入 Agent 主流程，记录在 `OTelExporter.last_error/failed_exports` 和
  `ObservabilitySink.last_error`，`shutdown()` 负责 flush 与释放 exporter。

LangFuse 等 LLM 后端可通过 OTLP 配置接入，不需要新增原生适配器。例如 LangFuse
Cloud（具体 endpoint/认证格式以部署版本文档为准）：

```toml
[observability.otel]
enabled = true
endpoint = "https://cloud.langfuse.com/api/public/otel"
```

```bash
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Basic $(printf '%s' ':sk-...' | base64)"
```

自托管部署时把 `endpoint` 改为自己的 OTLP 基地址。当前只实现 OpenTelemetry OTLP/HTTP
这一条导出路径；LangFuse 原生 SDK、实时流式 Span 导出与 OTel Collector 指标转发留待
后续迭代。

模型 Attempt Span 以 `attempt_id` 为 Span ID，以当前模型 Step 为父 Span；其
`model_call_id` 与 Gateway 指标、成本账本和最终 `llm_response_received` 事件一致。
工具 Span 继续以 `tool_call_id` 关联意图、审批、执行事实和结果。

Trace replay 的语义是受控重构实验，不是原生产任务的等价重演。外部服务、文件系统、
依赖版本、缺失事件和生产副作用都可能改变结果。

## 11. 当前阶段与后续

本阶段已完成旁路事件底座、RunManifest、实验 profile、独立 Web 前端、HTTP/SSE 和只读监控。

下一阶段可在不改变 UI/core 边界的前提下增加：

1. Web 创建并启动 baseline/variant Run；
2. 通过 daemon 或 Session Service 统一取消、审批和 steering；
3. Baseline vs Variant 指标差异和实验报告导出；
4. Trace waterfall、artifact 大输出、SQLite 索引；
5. 多 workspace 与企业审计视图。
