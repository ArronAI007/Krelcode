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
| src/krelcode/decision/governance/control_plane/core.py | 治理控制面：把请求变成 `GovernanceDecision`（唯一"允许/拒绝"裁决点） | `DefaultControlPlane.evaluate` |
| src/krelcode/execution/safety/policy.py | 策略实现：工具/路径/命令级 allow、deny、ask（只判断"要不要问"） | `ToolPermissionPolicy`、`EnterpriseGuardPolicy` |
| src/krelcode/contracts/approvals.py | 审批结果值对象：allowed + reason + 命中的规则 id | `Decision`、`deny`、`with_rule_ids`、`ApprovalPolicy` |
| src/krelcode/execution/safety/approval_execution.py | ASK 的执行：审计入档 → 快捷放行 → 交互签发（案例、事件、授权） | `ApprovalExecutor`、`ApprovalRequest`、`AskBypass` |
| src/krelcode/execution/safety/rules.py | 规则匹配（glob 路径、命令前缀、优先级） | `AllowRules`、`RuleMatch`、`command_key` |
| src/krelcode/contracts/security_modes.py | **权限模式表**：一个模式的全部语义（标签、严格度排名、循环顺序、别名、副作用闸门、是否自动批准 ASK、契约文案） | `PermissionModeTable`、`PermissionModeTable.register`、`ModeDescriptor` |
| src/krelcode/contracts/safety.py | 权限模式契约快照（模式 → 工具暴露/沙箱/审批契约），语义读自权限模式表 | `build_mode_permission_contract`、`ModePermissionContract` |
| src/krelcode/execution/safety/contract.py | 权限模式收窄入口 | `narrow_permission_mode` |
| src/krelcode/contracts/policy_evaluation.py | 策略评估 trace（可解释性，不参与判定） | `PolicyEvaluationTrace` |
| src/krelcode/contracts/approvals.py | 契约：审批结果值对象、预览/请求/授权、校验结果、规范化 digest | `Decision`、`deny`、`with_rule_ids`、`ApprovalPolicy`、`ActionApprovalRequest`、`ApprovalGrant`、`ApprovalValidation`、`canonical_approval_digest` |
| src/krelcode/contracts/approval_case.py | 契约：审批案例与其度量（持久化的形状） | `ApprovalCase`、`ApprovalCaseStorePort` |
| src/krelcode/contracts/approval_consumption.py | 契约：授权消费记录与冲突错误 | `ApprovalGrantConsumption`、`ApprovalConsumptionConflict`、`ApprovalGrantConsumptionStorePort` |
| src/krelcode/state/storage/approval_cases.py | 审批案例持久化（案例状态、重新审批标记） | `LocalApprovalCaseStore` |
| src/krelcode/state/storage/approval_consumptions.py | 授权消费持久化（跨进程去重） | `LocalApprovalGrantConsumptionStore` |
| src/krelcode/decision/agent/turn/tool/approval_runtime.py | 无持久化 store 时的进程内消费登记（仍强制单次） | `InMemoryApprovalGrantConsumptionStore` |
| src/krelcode/execution/safety/approval_context.py | 组装请求、签发授权、复验授权、核对副作用 | `build_action_approval_request`、`grant_approval`、`validate_approval_grant`、`verify_action_effect` |
| src/krelcode/decision/agent/turn/tool/tool_governance.py | 把工具调用翻译成治理请求、发安全决策事件 | `_governance_request` |
| src/krelcode/decision/agent/turn/tool/approval_runtime.py | 执行前复验、消费记账、最终状态 | `apply_action_approval`、`reserve_approval_consumption`、`settle_approval_consumption`、`action_final_status` |
| src/krelcode/decision/agent/turn/tool/tool_turn.py | 编排上述步骤（判定 → 请求 → 复验 → 消费 → 执行） | `ToolBatchExecutor.execute_one` |
| src/krelcode/interfaces/ui/approval.py | 人机交互：把用户输入变成 approve/deny/always | `ApprovalBroker`、`parse_approval_input` |
| src/krelcode/contracts/tool_execution.py | 出站数据守则与 provenance（需要 step-up 升级时） | `RuleBasedOutboundDataGuard`、`evaluate_outbound` |

> 上面的表格由 `tests/test_approval_chain_docs.py` 校验：路径必须存在，关键入口必须存在。

---

## 3 判定规则（改判定只看这一节）

| 场景 | 结果 | 落点 |
|---|---|---|
| 工具不在 allowlist | deny | `execution/safety/policy.py` |
| 命中 deny 规则 | deny（优先级最高） | `safety/rules.py` |
| 命中 ask 规则 / 写操作 / 高风险副作用 | ask | `execution/safety/policy.py` |
| 权限模式下需要授权但未带授权 | deny（`contract_approval_missing`） | `agent/turn/tool/tool_turn.py` |
| 授权过期 / 参数或环境 digest 变化 | deny（`approval_stale`）+ 案例转 reapproval | `safety/approval_context.py` |
| 同一授权第二次消费 | 拒绝（`ApprovalConsumptionConflict`） | `contracts/approval_consumption.py` |
| 出站数据超出等级 | step-up（要求升级审批） | `contracts/tool_execution.py` |

---

## 4 常见改动的落点

| 想改 | 落点 | 不要改 |
|---|---|---|
| 新增一条内置 deny 规则 | `safety/rules.py`（+ 规则默认值） | 不要在工具实现里判断 |
| 更细的审批粒度（例如按目录） | `execution/safety/policy.py` 的 ask 判定 | 不要在 `ui/approval.py` 里做判定 |
| 改某个权限模式的语义 / 新增模式 | `contracts/security_modes.py` 的 `ModeDescriptor`（必要时 `PermissionModeTable.register(..., replace=True)`），在组装根注入 `mode_table` | 不要在 `execution/safety/policy.py`、`safety/contract.py`、`enterprise/policy.py` 各写一份模式分支 |
| 授权绑定的新维度（如租约） | `contracts/approvals.py` 的 digest + `safety/approval_context.py` 的签发/复验 | 只加字段不加 digest（会失去绑定） |
| 新的消费后端（Redis/DB） | 实现 `ApprovalGrantConsumptionStorePort`，在 composition 注入 | 不要在 `approval_runtime` 里直接连库 |
| 审批 UI 形态 | `ui/approval.py` 的 broker | 不要动判定与授权 |
| 审批案例报表 | `contracts/approval_case.py` + `storage/approval_cases.py` | 不要在 UI 里聚合存储 |

### 4.0 ASK 的分工：判定 / 执行 / 值对象

- `execution/safety/policy.py` 只回答"要不要问"：模式闸门、规则匹配、风险分级、受保护路径；
- `execution/safety/approval_execution.py` 只负责"怎么问"：**先落盘审计案例**，再尝试快捷放行
  （旧版 allow 规则 / `--auto-approve` / 运行时模式），最后走交互签发；
- `contracts/approvals.py` 只放结果形状，避免"拆一个模块就出现循环导入"。

两条硬性约束（`tests/test_approval_execution.py`）：

1. `ApprovalExecutor` 的 `ctx` 必填——没有运行时上下文就没有审计与等待事件，
   这类调用必须直接失败，而不是"跳过记账照样放行"；
2. 是否绕过旧规则与自动批准由 `AskBypass` 枚举表达（`NONE` / `FORCE_HUMAN`），
   不再传两个互相耦合的布尔开关。

### 4.1 权限模式的判定逻辑住在表里

`execution/safety/policy.py`、`safety/contract.py`、`safety/runtime.py`、`enterprise/policy.py`
和 CLI 入口都不再自行判断"某个模式意味着什么"——它们只问表：

```python
from krelcode.contracts.security_modes import (
    DEFAULT_PERMISSION_MODES, ModeDescriptor, ModeToolFacts,
)

# 替换一个模式的判定（例如让 read-only 连只读工具也不允许网络）：
custom = DEFAULT_PERMISSION_MODES.register(
    ModeDescriptor(
        mode=PermissionMode.READ_ONLY, label="只读", rank=1, order=2,
        gate=MyStrictGate(),                       # 只需实现 deny_reason / restricts_side_effects
        side_effect_policy="custom policy text",
    ),
    replace=True,
)
policy = SandboxPolicy(workspace_root=root, mode_table=custom)
```

表是**不可变值**：`register()` 返回新表，原表不变；没有进程级全局注册，注入点是
组装根（`bootstrap/composition/security.py` 的 `build_policy` / `resolve_permission_mode`）。
严格度排名（`rank`，0 = 最严）只有一份：子代理收窄（`narrow_permission_mode`）与企业
上限（`EnterprisePolicy.clamp_permission_mode`）共用它，因此 PLAN 恒比 READ_ONLY 更严。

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

---

## 7 Sandbox 执行链路：从 `run_command` 到子进程

工具级判定（第 1 节）通过之后，`run_command` 到子进程之间还有静态审计与执行隔离两层。`[sandbox]` / `[sandbox.resources]` 配置项见 `CONFIG.md`；本节只画链路。

| 层 | 代码 | 回答的问题 |
|---|---|---|
| 策略层 | `execution/safety/policy.py`（`SandboxPolicy` / `ToolPermissionPolicy`）、`core/commands.py`、`execution/safety/approval_execution.py` | 要不要问用户、允不允许这个工具调用 |
| 静态审计层 | `safety/sandbox.py::audit_command` → `safety/sandbox_audit*.py` | 这条命令本身是否硬性违规（路径 / 提权 / 绕过语法 / 网络 / 能力授权） |
| 执行隔离层 | `safety/sandbox.py::prepare_shell`、`safety/sandbox_runtime.py`、`core/process.py` | 进程在什么隔离边界、什么环境变量、什么资源上限下运行 |

### 7.1 链路图（ASCII）

```
 模型消息
 tool_call: run_command {command, cwd?, timeout?, sandbox_permission?}
      │
      ▼
┌───────────────────────────── agent/turn/tool/tool_turn.py ─────────────────────────────┐
│ ① TurnToolPool 边界        工具已加载且上次请求已 advertised；未被 disabled/allowlist 排除 │
│ ② 治理校验                 AgentContract governance_decision：DENY / REQUIRE_APPROVAL      │
│ ③ PreToolUse hook          外部插件可硬阻止                                                │
│ ④ ApprovalPolicy.check()  ── deps.policy = SandboxPolicy (= ToolPermissionPolicy)         │
│      │  safety/policy.py                                                                  │
│      ├─ managed_policy.deny_tool_reason() .............. 命中 → DENY                      │
│      ├─ governance == REQUIRE_APPROVAL ................. _ask()                           │
│      ├─ READONLY_TOOLS / descriptor.read_only .......... ALLOW                            │
│      ├─ write_file / edit_file ........................... ALLOW（路径约束在 tools/paths.py）│
│      ├─ classify_command()  core/commands.py .......... DENY / ALLOW / ASK             │
│      │    · fork 炸弹、curl|sh … → DENY                                                   │
│      │    · 未知命令、写重定向、解析失败 → ASK                                            │
│      └─ ASK → ApprovalExecutor (approval_execution.py)                                     │
│            AllowRules 快捷规则 → 交互审批(approver) → 单次授权消费(approval_consumption)   │
│      输出 Decision(allowed, policy_id, approval_id, grant, matched_rule_ids)              │
│ 不允许 → PermissionDenied 事件 → 回填错误给模型，链路结束                                 │
└───────────────────────────────────────────────────────────────────────────────────────────┘
      │ allowed
      ▼
┌────────────────────────── tools/builtin/run_command.py::execute() ────────────────────────┐
│ ⑤ resolve_in_workspace(cwd)  …… 工作区外 → is_error=True                                  │
│ ⑥ governance_decision.sandbox_profile 可覆写 permission_profile / 关闭 sandbox            │
│ ⑦ sandbox = ctx.sandbox                                                                   │
│      None 分支（--no-sandbox 或 profile.enabled=false）                                    │
│         argv=shell_argv(cmd) · env=scrub_environment(os.environ) · 无静态审计              │
│         （若 Environment 声明 secrets → 直接拒绝：Secret 注入要求启用 Sandbox）            │
│                                                                                           │
│ ⑧ sandbox.audit_command()  safety/sandbox.py                                              │
│      └─ safety/sandbox_audit.audit_command()  静态硬拒绝                                   │
│           sudo/su/doas/pkexec（提权）                                                     │
│           路径越界 / 敏感文件(.env, ssh key…) / $HOME 展开 / .. 逃逸                       │
│           反引号 & $() 命令替换 / sh -c·eval·cmd /c 嵌套递归                              │
│           网络命令（curl/wget/ssh/git clone/pip install…）当 network=false                │
│           allowed_domains 域名 allowlist（sandbox_runtime.egress_violation）              │
│           TaskCapabilityGrant：过期 / package_install / network_domains / write_roots     │
│         auto + 「看起来是用户级安装」+ 网络被禁 → 自动改试 user-install scope              │
│      违规 → ToolResult(is_error=True, data={sandbox_denied: True})                        │
│                                                                                           │
│ ⑨ credential_broker.issue()  （Environment 声明 secrets 时）→ credential_env              │
│                                                                                           │
│ ⑩ sandbox.prepare_shell()  → SandboxedCommand(argv, env, backend, process_kwargs, profile)│
│      ├ env：scrub_environment + HOME/TMP/cache/XDG 指向 .krelcode/sandbox/ + secret_env    │
│      ├ backend（探测自 [sandbox].backend / CLI）：                                        │
│      │   seatbelt    sandbox-exec -p "(deny default) …" -- sh -c <cmd>                    │
│      │   bubblewrap  bwrap --die-with-parent --new-session --unshare-all --cap-drop ALL   │
│      │              --proc /proc --dev /dev --tmpfs /tmp --ro-bind sys --bind ws         │
│      │              [--share-net] --chdir <cwd> -- sh -c <cmd>                           │
│      │   container   docker/podman run --rm --cap-drop ALL --no-new-privileges            │
│      │              --network none|bridge --memory/--pids-limit/--ulimit cpu              │
│      │   static      原样 argv（只有 ⑧ 的静态审计，无 OS 级隔离）                          │
│      └ process_kwargs：独立 session/进程组 + RLIMIT_CPU/AS/FSIZE/NPROC(512)              │
│        （存储配额检查 runtime_policy.ensure_storage() 在 prepare 内）                      │
└───────────────────────────────────────────────────────────────────────────────────────────┘
      │
      ▼
 asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env, **process_kwargs)
      │
      ├─ 读 stdout/stderr（stderr 合并）· 超时 clamp · 取消/TurnAbort
      │     └─ 进程树：SIGTERM → 宽限 → SIGKILL
      ▼
 ToolResult(content=输出, data={sandbox_backend, sandbox_permission_profile, …})
      └─ 若签发过 credential_grant → credential_broker.revoke()
```

### 7.2 链路图（Mermaid）

```mermaid
flowchart TD
    A["模型 tool_call: run_command"] --> B["TurnToolPool 边界检查<br/>已加载/已 advertised/未被 disable"]
    B --> C{"AgentContract<br/>governance_decision"}
    C -->|DENY| Z["PermissionDenied → 回填错误"]
    C -->|REQUIRE_APPROVAL| D
    C -->|ALLOW / UNSET| D["SandboxPolicy.check()<br/>safety/policy.py"]
    D --> D1{"managed_policy<br/>deny_tool_reason"}
    D1 -->|命中| Z
    D1 -->|未命中| D2["classify_command()<br/>core/commands.py<br/>DENY / ASK / ALLOW"]
    D2 -->|DENY| Z
    D2 -->|ASK| D3["ApprovalExecutor<br/>AllowRules → 交互审批 → 单次授权消费"]
    D2 -->|ALLOW| E
    D3 -->|批准| E["allowed"]
    D3 -->|拒绝| Z
    E --> F["run_command.execute()<br/>resolve_in_workspace(cwd)"]
    F -->|越界| Z2["ToolResult(is_error=True)"]
    F --> G{"ctx.sandbox<br/>存在？"}
    G -->|None · --no-sandbox| H["shell_argv + scrub_environment<br/>无静态审计"]
    G -->|存在| I["sandbox.audit_command()<br/>sandbox_audit*.py"]
    I -->|违规| Z2
    I -->|auto 且用户级安装+网络被禁| I2["自动重试 user-install scope"]
    I2 -->|仍违规| Z2
    I2 -->|通过| J
    I -->|通过| J["credential_broker.issue()<br/>（声明 secrets 时）"]
    J --> K["sandbox.prepare_shell()<br/>→ SandboxedCommand"]
    K --> K1["backend: seatbelt / bubblewrap /<br/>container / static"]
    K --> K2["env: scrub + 受控 HOME/TMP/cache"]
    K --> K3["process_kwargs: 新进程组 +<br/>RLIMIT_CPU/AS/FSIZE/NPROC"]
    H --> L["asyncio.create_subprocess_exec"]
    K1 --> L
    K2 --> L
    K3 --> L
    L --> M["读输出 · 超时/取消 → SIGTERM→SIGKILL 进程树"]
    M --> N["ToolResult(输出, data={sandbox_backend,<br/>sandbox_permission_profile})"]
    N --> O["credential_broker.revoke()"]
```

### 7.3 谁拒绝什么

| 层 | 决定者 | 拒绝结果 |
|---|---|---|
| 工具可见性 / 权限模式 | `TurnToolPool` + `PermissionMode` | 工具不在 schema / 不可执行 |
| 审批与风险分级 | `SandboxPolicy`（`execution/safety/policy.py` + `core/commands.py` + `execution/safety/approval_execution.py`） | ALLOW / ASK / DENY，可产审批记录与单次授权 |
| 静态命令审计 | `sandbox.audit_command`（`safety/sandbox_audit*.py`） | 硬拒（越界、提权、绕过语法、网络、能力授权） |
| OS 隔离 | `prepare_shell` 的后端包装 | 进程在 Seatbelt / bwrap / 容器约束下运行；不可用时降级 `static` 并告警 |
| 资源与生命周期 | `SandboxRuntimePolicy` + `core/process.py` | rlimit / pids / 存储配额 / 进程树 kill |

### 7.4 边界说明

- 文件读写工具（`read_file` / `write_file` / `edit_file`）不使用本链路：它们的隔离靠
  `tools/paths.py` 的工作区路径约束，不是 OS 级隔离。
- `static` 后端只做第 ⑧ 步的静态审计，不能抵御解释器代码里的动态绕过
  （例如 `python -c` 自己拼路径）；需要强隔离请使用 macOS Seatbelt 或 Linux
  bubblewrap / container，并可用 `[sandbox].require_os_isolation = true` 让降级启动失败。
  `run_command` 的结果 `data` 会带 `sandbox_backend` / `sandbox_isolated` /
  `sandbox_isolation_level`，可用于事后核对当时是否真有 OS 级隔离。
- `allowed_domains` 只是命令文本级的 best-effort 检查（正则匹配命令行里的
  URL 主机名），不阻止解释器或脚本内发起的网络；真实网络边界依赖后端的
  `network=false` 断网（container 用 `--network none`）。
- 只有 macOS / Linux 受支持；Windows 已不在支持范围。
