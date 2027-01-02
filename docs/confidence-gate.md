# 置信度门控（Confidence Gate）

Krelcode 的置信度门控把“低置信度语义步骤”转换为**确定性的暂停、人工审核或有界
回退**。它只作用于语义判断节点；审批、权限、沙箱、egress、凭据、副作用、Acceptance
与 RepairValidation 仍由确定性控制层负责，概率置信度不能放行或绕过这些控制。

## 配置

```toml
[confidence_gate]
enabled = true                     # 默认启用
require_calibrated = false         # true 时未校准置信度按保守路径处理
fail_closed_unknown = true         # 缺失/未知 score 默认阻断
max_fallbacks = 1                  # 单 turn 有界回退次数（0..5）
irreversible_threshold = 0.95      # 不可逆操作阈值覆盖（取 max(节点阈值, 0.95)）

[confidence_gate.thresholds]
task_classification = 0.70         # 只允许语义节点；控制节点配置会被拒绝
context_selection = 0.65
model_response = 0.75
plan = 0.75
tool_selection = 0.80
tool_arguments = 0.85
memory_candidate = 0.70
```

`ConfidenceGateSettings` 的唯一来源是 `core/settings.py::Settings.from_config`。
配置控制节点或未知节点阈值会产生 `SettingsIssue` 并被忽略；超范围 `max_fallbacks`
会被截断到 0..5。

## 置信度信封

`core/confidence.py::ConfidenceAssessment`：

- `node`：仅允许语义节点白名单；控制节点构造直接报错；
- `score`：0..1 或 `None`（unknown）；非法 score 报错；
- `calibrated`：是否经过校准；
- `method`：`calibrated / heuristic / model_self_report / ...`；
- `evidence_refs`、`subject_id`、`side_effect_state`、`metadata`；
- 输出标记 `provenance.authoritative=false / derived=true / lossy=true`。

`assess_task_classification()` 将现有 workflow 的 high/medium/low 映射为启发式
assessment（`calibrated=false`，high=0.90/medium=0.65/low=0.30）。

生产组合根还会注入 `core/confidence.py::assess_semantic_node`：覆盖 `model_response`
（并消费 `fact.grounding` 的 missing/opposed/high-risk 计数：证据缺失/反对将分数封顶在
0.68 触发 review/fallback；不可逆操作声明缺证据由 fact grounding 直接 fail-closed）、
（空响应/不确定措辞降分）、`plan`（blocked 节点降分，不存在计划时返回 None 跳过）、
`tool_selection`（未知/未加载工具降分）与 `tool_arguments`（JSON/Schema 校验错误降分），
输出 `method=deterministic-calibrated-v1`、`calibrated=true`；不适用的节点返回 None，
避免正常 turn 被误判为 unknown。

## 确定性 gate 判定

`core/confidence.py::evaluate_confidence_gate` 是纯函数：

- 节点不在配置阈值中 → `continue`；
- 控制节点 → `continue`，并说明 deterministic 控制不概率化；
- `assessment` 缺失或 `score=None`：`fail_closed_unknown=true` 时 `wait_human`，否则放行；
- `require_calibrated=true` 且未校准 → `wait_human`；
- `score < threshold` → `wait_human`；score 等于阈值通过；
- `side_effect_state` 为 `committed/unknown` → `action=reconcile`、禁止 fallback，
  必须人工对账/审批/中止；
- **不可逆操作**（`reversibility=irreversible`）使用
  `max(node_threshold, irreversible_threshold)`；默认
  `irreversible_threshold=0.95`。工具执行前根据 `ToolSideEffectContract` 推导：
  - `NONE` 或 `replay_safe && idempotent`（如 `write_file`）→ reversible；
  - `FILE_MUTATION` 且有补偿（如 `edit_file`）→ compensable；
  - `PROCESS/EXTERNAL_STATE/NETWORK`（如 `run_command` / `job_kill`）或显式
    `metadata.irreversible=true` / 无补偿的变更 → irreversible（阈值 0.95）。
  `ConfidenceAssessment` 也可显式携带 `reversibility`/`irreversible`；评估器不能把
  描述符判定为不可逆的操作降级为可逆。

## Turn 管道接入

`decision/agent/turn/replay/confidence_gate.py::enforce_confidence_gates` 已接入：

1. **任务分类**：每个 step 准备后、调用模型前评估 `task_classification`；
2. **模型回答/计划**：无工具调用时，在验收前评估 `model_response` / `plan`；
3. **工具调用前**：`StreamingToolExecutor` 在调度任何工具前执行 async preflight，
   对 `model_response / plan / tool_selection / tool_arguments` 做门控；被阻断的
   批次不会执行任何工具（`diagnostics.error_kind=confidence_gate_blocked`）；
4. **可注入评估器**：`AgentLoop.confidence_assessor(node, context)` 可返回单个
   mapping 或列表；`AgentLoop.confidence_gate_config` 由组合根从
   `[confidence_gate]` 注入。

### L1 事实接地与 L2 按需验证

每个 step 在模型输出后会运行确定性 `fact.grounding`（`replay/verification.py`）：
从回答中提取 `file_path / symbol / command / test / exit_code / memory_freshness` 等
`FactClaim`，对照工作区文件/符号、历史工具结果（命令、exit code、测试证据）与 Memory
freshness/TTL 生成 `ClaimEvidence`（support/oppose/missing + 证据 ID），并以内容无关
`Observation(kind="fact.grounding")` 记录。非不可逆声明证据不足只降低 `model_response`
置信度并触发 review/fallback；显式 `metadata.irreversible=true` 的高风险声明缺证据时
直接以 `REVIEW_REQUIRED` 阻断。

L2 独立校验通过 `replay/verification_chain.py::maybe_run_l2_verification` 按需触发：
仅在高风险/不可逆、声明冲突（opposed）、低置信度或长链检查点（每 8 步）运行，单 turn
硬预算最多 2 次；结果写 `Observation(kind="verification.l2")` 且始终
`advisory_only=true / authoritative=false / blocking=false`，不能覆盖确定性控制或 L3
完成阶段 acceptance/verifier 的最终裁决。

### 阻断后的处理

- 立即进入 `WaitCondition(kind=review, resume_token=confidence-...)` 并发出
  `TaskStateChanged(waiting, wait_kind=review)`；后续步骤不执行；
- 记录 `Observation(kind="confidence.gate")`，包含 node/score/threshold/reason/
  allowed_resolutions；
- 人工可选择：
  - `approve_once`：单次批准当前 gate（`gate_id` 记录在已消费集合，不可重放），继续一次；
  - `fallback`：有界回退（受 `max_fallbacks` 约束），把低置信度说明注入历史，回到下一轮
    模型重新澄清/规划；
  - `rollback`：调用 `AgentLoop.confidence_gate_rollback(decision, context)` 钩子；成功后
    以 `REVIEW_REQUIRED` 停止当前 turn（fail-closed），不会自动重试副作用；
  - `abort` / 无人工输入且无可用 fallback：以
    `LoopTerminationReason.REVIEW_REQUIRED` 终止，并清理未执行的 assistant tool_call，
    不留悬挂工具调用。
- 评估器异常、非法 assessment 或缺失 score 都按 `unknown` 保守处理并可见记录。

## 设计边界

- 置信度不是安全权威：控制节点没有阈值，也不会被置信度门控放行；
- 未校准模型自报置信度不等于校准概率；严格场景建议设 `require_calibrated=true`，默认允许启发式 score 参与阈值比较；
- 低置信度门控不自动重试已产生副作用的操作；`committed/unknown` 只走人工对账；
- 回退必须有界（`max_fallbacks` + turn max steps/budget）；
- 门控事件/observation 进入现有事件与观测投影，便于 Trace、Failure Context 和回放
  harness 审计。
