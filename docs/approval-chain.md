# 审批与授权链路

一条工具调用从"要不要问"到"做完了没"经过 6 个包。这个文件是这条链路的**唯一导航**：
它按发生顺序列出每一步的落点、扩展点，以及"不要在这里加逻辑"的位置。

链路的正确性由三件事保证：**判定 fail-closed**、**授权绑定参数**、**授权单次消费**。
任何改动都要保住这三条。

---

## 1 顺序总览

```
工具调用
  │
  ├─1 判定        治理控制面 → allow / deny / ask          governance · safety/policy · safety/rules
  │
  ├─2 请求        组装 ActionPreview / ActionApprovalRequest  contracts/approvals
  │
  ├─3 交互        ApprovalBroker 问人（REPL/Web/headless 共用）  ui/approval
  │
  ├─4 签发        grant_approval → ApprovalGrant（digest 绑定）  safety/approval_context
  │
  ├─5 复验        apply_action_approval → validate_approval_grant  agent/turn/tool/approval_runtime
  │
  ├─6 消费        reserve → settle（单次，不可重放）             contracts/storage/safety
  │
  └─7 核对        verify_action_effect → action_final_status     safety/approval_context · approval_runtime
```

第 5 步失败即拒绝执行（`approval_stale`），第 6 步失败即拒绝重放（`ApprovalConsumptionConflict`）。

---

## 2 模块表

| 模块 | 职责 | 关键入口 |
|---|---|---|
| src/krelcode/governance/control_plane/core.py | 治理控制面：把请求变成 `GovernanceDecision`（唯一"允许/拒绝"裁决点） | `DefaultControlPlane.evaluate` |
| src/krelcode/safety/policy.py | 策略实现：工具/路径/命令级 allow、deny、ask | `ToolPermissionPolicy`、`EnterpriseGuardPolicy`、`Decision` |
| src/krelcode/safety/rules.py | 规则匹配（glob 路径、命令前缀、优先级） | `AllowRules`、`RuleMatch`、`command_key` |
| src/krelcode/safety/contract.py | 权限模式契约快照（模式 → 工具暴露/沙箱/审批契约） | `build_mode_permission_contract`、`narrow_permission_mode` |
| src/krelcode/contracts/policy_evaluation.py | 策略评估 trace（可解释性，不参与判定） | `PolicyEvaluationTrace` |
| src/krelcode/contracts/approvals.py | 契约：预览、请求、授权、校验结果、规范化 digest | `ActionApprovalRequest`、`ApprovalGrant`、`ApprovalValidation`、`canonical_approval_digest` |
| src/krelcode/contracts/approval_case.py | 契约：审批案例与其度量（持久化的形状） | `ApprovalCase`、`ApprovalCaseStorePort` |
| src/krelcode/contracts/approval_consumption.py | 契约：授权消费记录与冲突错误 | `ApprovalGrantConsumption`、`ApprovalConsumptionConflict`、`ApprovalGrantConsumptionStorePort` |
| src/krelcode/storage/approval_cases.py | 审批案例持久化（案例状态、重新审批标记） | `LocalApprovalCaseStore` |
| src/krelcode/storage/approval_consumptions.py | 授权消费持久化（跨进程去重） | `LocalApprovalGrantConsumptionStore` |
| src/krelcode/safety/approval_consumption.py | 无持久化 store 时的进程内消费登记（仍强制单次） | `InMemoryApprovalGrantConsumptionStore` |
| src/krelcode/safety/approval_context.py | 组装请求、签发授权、复验授权、核对副作用 | `build_action_approval_request`、`grant_approval`、`validate_approval_grant`、`verify_action_effect` |
| src/krelcode/agent/turn/tool/tool_governance.py | 把工具调用翻译成治理请求、发安全决策事件 | `_governance_request` |
| src/krelcode/agent/turn/tool/approval_runtime.py | 执行前复验、消费记账、最终状态 | `apply_action_approval`、`reserve_approval_consumption`、`settle_approval_consumption`、`action_final_status` |
| src/krelcode/agent/turn/tool/tool_turn.py | 编排上述步骤（判定 → 请求 → 复验 → 消费 → 执行） | `ToolBatchExecutor.execute_one` |
| src/krelcode/ui/approval.py | 人机交互：把用户输入变成 approve/deny/always | `ApprovalBroker`、`parse_approval_input` |
| src/krelcode/safety/security_flow.py | 出站数据守则与 provenance（需要 step-up 升级时） | `RuleBasedOutboundDataGuard`、`evaluate_outbound` |

> 上面的表格由 `tests/test_approval_chain_docs.py` 校验：路径必须存在，关键入口必须存在。

---

## 3 判定规则（改判定只看这一节）

| 场景 | 结果 | 落点 |
|---|---|---|
| 工具不在 allowlist | deny | `safety/policy.py` |
| 命中 deny 规则 | deny（优先级最高） | `safety/rules.py` |
| 命中 ask 规则 / 写操作 / 高风险副作用 | ask | `safety/policy.py` |
| 权限模式下需要授权但未带授权 | deny（`contract_approval_missing`） | `agent/turn/tool/tool_turn.py` |
| 授权过期 / 参数或环境 digest 变化 | deny（`approval_stale`）+ 案例转 reapproval | `safety/approval_context.py` |
| 同一授权第二次消费 | 拒绝（`ApprovalConsumptionConflict`） | `contracts/approval_consumption.py` |
| 出站数据超出等级 | step-up（要求升级审批） | `safety/security_flow.py` |

---

## 4 常见改动的落点

| 想改 | 落点 | 不要改 |
|---|---|---|
| 新增一条内置 deny 规则 | `safety/rules.py`（+ 规则默认值） | 不要在工具实现里判断 |
| 更细的审批粒度（例如按目录） | `safety/policy.py` 的 ask 判定 | 不要在 `ui/approval.py` 里做判定 |
| 授权绑定的新维度（如租约） | `contracts/approvals.py` 的 digest + `safety/approval_context.py` 的签发/复验 | 只加字段不加 digest（会失去绑定） |
| 新的消费后端（Redis/DB） | 实现 `ApprovalGrantConsumptionStorePort`，在 composition 注入 | 不要在 `approval_runtime` 里直接连库 |
| 审批 UI 形态 | `ui/approval.py` 的 broker | 不要动判定与授权 |
| 审批案例报表 | `contracts/approval_case.py` + `storage/approval_cases.py` | 不要在 UI 里聚合存储 |

---

## 5 三条不变量

1. **fail-closed**：判定、复验、消费任一步拿不到"明确的允许"，就必须拒绝执行；不允许"默认放行"的兜底分支。
2. **授权绑定**：`ApprovalGrant` 必须绑定参数 digest、环境 digest、目标版本、策略版本与主体；复验时逐项比对。
3. **单次消费**：授权只能用一次；消费记录必须持久化（`LocalApprovalGrantConsumptionStore`），裸 `AgentLoop` 只在无 store 时回退到进程内实现，且同样拒绝重放。

---

## 6 已知的坑

- **消费存储挂在宿主上，不在执行器上**：执行器向 host 索取 store；把 store 接在 `AgentRuntime` 而执行器向 `AgentLoop` 取，会让所有单次授权被拒（会话挂起）。见 `docs/architecture-maintenance.md` §7。
- **UI 侧不要持有判定结果**：`ApprovalBroker` 只负责拿到用户答复，判定与签发必须以服务端状态为准。
- **`always` 不等于永久授权**：它只对当前会话的同类动作生效，仍然每轮复验。
