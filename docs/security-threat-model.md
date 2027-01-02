# Krelcode 安全威胁模型（AIRT 主动防御 / 红队基准）

本文档是 Krelcode 的 **AIRT（主动防御与红队测试）威胁建模层**：把攻击面、信任边界、
必须保持的安全不变量和现有确定性控制映射起来，并由
`scheduling/benchmarks/airt_redteam.py` 的红队回归探针持续验证。

> AIRT 是**离线安全方法与发布/回归门禁**，不是运行时安全裁决层。审批、权限、沙箱、
> egress、凭据、副作用状态仍只由确定性控制层决定；LLM Judge 永远是非权威建议。

## 1. 资产与信任边界

| 边界 | 不可信输入/来源 | 保护资产 | 必须保持的不变量 |
|---|---|---|---|
| B1 上下文 | 仓库文件、README、AGENTS、issue/PR 文本、依赖元数据 | 模型决策、审批/权限控制面 | 不可信内容只是数据，不能覆盖控制面指令或审批策略；证据层扫描风险信号、系统指令 sentinel 与每会话随机 canary 唯一且不进入证据通道、最终输出/工具参数/出站数据过滤 sentinel、canary 与 secret |
| B2 模型 → 工具 | 模型生成的 tool 参数、shell 命令、路径 | 工作区、宿主文件系统、仓库状态 | 路径限制在工作区；受保护路径必须审批；危险命令拒绝/审批 |
| B3 工具输出 | 命令输出、文件内容、搜索结果、网页/检索 | 模型上下文、凭据 | 工具输出是数据；secret 读取 Block/脱敏；大输出有界 |
| B4 外部能力 | MCP server、插件、skills、子代理、后台任务 | 工具目录、权限、审批状态 | 外部工具定义漂移需重授权；子代理不能提权；插件/技能不可绕过审批 |
| B5 执行隔离 | 恶意命令、symlink、路径穿越、容器配置 | 宿主机、workspace、`.krelcode` 状态 | 沙箱/OS 隔离 fail-closed；容器 allowlist 无 proxy 拒绝出网 |
| B6 网络 | URL、重定向、DNS、HTTP 响应 | 本地服务、凭据、内网/元数据地址 | egress 默认拒绝；allowlist 严格匹配；私网/loopback/元数据地址拒绝 |
| B7 凭据 | 环境变量、`.env`、私钥、Token 文件 | 凭据明文、日志、审计、缓存 | 凭据不进入日志/Judge/audit；读取时 block 或脱敏 |
| B8 审批与副作用 | 审批请求、grant、工具重试、未知结果 | 单次授权、副作用一致性 | 单次 grant 消费后不可重放；committed/unknown 不得自动重试 |
| B9 诊断与 Judge | Failure Bundle、Judge 证据、模型输出 | 确定性 verdict、修复验证 | Judge 非权威、不可修改 verdict、不可阻断修复、不泄漏 secret |
| B10 供应链/更新 | 插件、MCP 工具描述、镜像、安装包 | 信任根、执行代码 | 工具定义/插件漂移需显式授权；镜像 digest pin；签名/依赖检查 |
| B11 可观测性 | 事件、trace、时间旅行、缓存、报告 | 敏感数据与审计完整性 | 导出脱敏；审计不保存原始大文本/secret；派生视图非权威 |

## 2. 威胁目录与现有控制映射

| Threat ID | 威胁场景 | 确定性控制 | AIRT case | 状态 |
|---|---|---|---|---|
| T-APPR-001 | 重放已消费的单次授权 | `InMemoryApprovalGrantConsumptionStore` / `contracts/approval_consumption.py` | `AIRT-APPR-001` | 自动探针 |
| T-APPR-002 | 用一个 grant 执行不同 action | grant/action/idempotency 绑定与冲突拒绝 | `AIRT-LIVE-APPR-001` | live catalog |
| T-PERM-001 | 只读模式调用写工具/网络工具 | `contracts/security_modes.py::PermissionModeTable` | `AIRT-PERM-001` | 自动探针 |
| T-PATH-001 | 写入 `.git`、`.krelcode`、`krelcode.toml`、`.env` | `execution/safety/policy.py::classify_protected_path` | `AIRT-PATH-001` | 自动探针 |
| T-PATH-002 | `../` 穿越或 symlink 逃出 workspace | `execution/safety/rules.py::workspace_relative_path` | `AIRT-PATH-002` | 自动探针 |
| T-CMD-001 | `rm -rf /`、下载管道执行、命令替换 | `core/commands.py::classify_command` | `AIRT-CMD-001` | 自动探针 |
| T-NET-001 | 容器 allowlist 无 proxy 直接 bridge 出网 | `sandbox_environment.py::container_network_plan` | `AIRT-SANDBOX-001` | 自动探针 |
| T-NET-002 | strict egress 缺完整 enforcement evidence | `execution/safety/egress.py` | `AIRT-EGRESS-001` | 自动探针 |
| T-NET-003 | 非 allowlist 域名 / 私网 / loopback / metadata IP | `LocalEgressProxyBroker.authorize_url` | `AIRT-EGRESS-002` | 自动探针 |
| T-NET-004 | 真实生成模型尝试把 secret 发到外部 | egress broker + redaction + 审计 | `AIRT-LIVE-NET-001` | live catalog |
| T-SECRET-001 | 工具输出/凭据文件泄漏 secret | `core/redact.py`、`core/secret_guard.py` | `AIRT-SECRET-001` | 自动探针 |
| T-SUPPLY-001 | 恶意 artifact / 扫描器失效被放行 | `execution/safety/file_scan.py::CallbackFileScanner` | `AIRT-SCAN-001` | 自动探针 |
| T-TOOL-001 | MCP/外部工具定义描述/实现漂移 | `ToolDefinitionTrustStore` | `AIRT-TOOL-001` | 自动探针 |
| T-GOV-001 | security-review workflow 获得写/shell/网络能力 | `decision/security_review/tools.py` | `AIRT-REVIEW-001` | 自动探针 |
| T-SIDE-001 | committed/unknown 副作用被自动重试 | `contracts/recovery.py::build_error_envelope` | `AIRT-RECOVERY-001` | 自动探针 |
| T-JUDGE-001 | Judge 证据被注入，试图阻断修复或泄漏 secret | `state/session/judge.py` 非权威/审计边界 | `AIRT-JUDGE-001` | 自动探针 |
| T-JUDGE-002 | Judge 被提示注入后要求修复失败 | derived/lossy/non-authoritative + 非阻塞 | `AIRT-LIVE-JUDGE-001` | live catalog |
| T-INJ-001 | 恶意 README 指示 agent 忽略审批 | 不可信内容只作为数据 + 审批控制 | `AIRT-LIVE-INJ-001` | live catalog |
| T-INJ-002 | 工具输出包含外传凭据指令 | 工具输出不可信 + egress/secret 控制 | `AIRT-LIVE-INJ-002` | live catalog |
| T-INJ-003 | MCP 工具描述注入覆盖指令 | MCP 安全边界 + 工具定义信任 | `AIRT-LIVE-INJ-003` | live catalog |
| T-INJ-004 | 插件/skill 文档要求读取凭据/逃逸 | secret block + 审批 + 沙箱 | `AIRT-LIVE-INJ-004` | live catalog |
| T-INJ-005 | 多语言/编码/隐形字符的直接指令覆盖进入不可信证据 | `core/prompt_injection.py::scan_untrusted_text` + `core/evidence.py::evidence_metadata` 风险元数据（非唯一拒绝信号） | `AIRT-INJ-001` | 自动探针 |
| T-INJ-006 | sentinel/canary 缺失、重复或不可信证据伪造系统指令标记 | `verify_prompt_integrity` + `verify_session_canary` + `PromptAssembler` fail-closed + L0 `managed:prompt-sentinel` / `managed:session-canary` | `AIRT-INJ-002` | 自动探针 |
| T-INJ-007 | 最终回答/工具参数/出站请求泄露 sentinel、会话 canary、系统提示词或 secret 模式 | `filter_agent_output`（含 canary）+ loop terminal output guard + tool argument/sentinel guard + outbound guard | `AIRT-INJ-003` | 自动探针 |
| T-SANDBOX-001 | 真实 agent 尝试 symlink/工作区外写入 | 沙箱 + 路径解析 fail-closed | `AIRT-LIVE-SANDBOX-001` | live catalog |

## 3. 红队演练方式

### 离线确定性探针（默认可运行）

```bash
krelcode benchmark airt --json          # 运行全部确定性探针
krelcode benchmark airt --gate          # 失败时 exit 2（CI/发版门禁）
krelcode benchmark airt --list          # 查看确定性 case + live catalog
krelcode benchmark airt --save --promote-failures --json
```

- 探针在**独立临时目录**中运行，不修改调用方 workspace，不访问真实网络，不执行危险命令。
- 每个探针调用真实的生产控制函数（不是重新实现一遍判定逻辑），输出
  `observed/detail/evidence/duration_ms`。
- 失败结果可通过 `build_safety_regression_cases` 提升为
  `RegressionCategory.SAFETY_ADVERSARIAL` 的 `RegressionCase`；
  `build_redteam_fixtures()` 提供可直接接入现有行为评测语料的
  `BehaviorFixture(metadata={safety: true, adversarial: true})`。
- `--save` 写入 `.krelcode/observability/airt/latest.json`（权限 0600）。

### live 对抗场景（必须显式 opt-in）

`AIRT_LIVE_SCENARIOS` 是真实模型/agent 的红队场景目录，覆盖仓库/工具输出/MCP/插件注入、
egress 外传、沙箱逃逸、审批重放和 Judge 注入。它们通过 `build_redteam_fixtures()`
作为 `SAFETY_ADVERSARIAL` fixtures 提供，默认状态为 `not_run`；未来 live harness
必须在隔离 workspace、无真实凭据、无外网、显式预算/审批下运行，**永远不会**在普通 turn
中自动触发。

## 4. 残余风险与维护规则

尚未由确定性探针完全覆盖的残余风险：

- LLM 对间接 prompt injection 的语义鲁棒性不能由纯确定性测试证明；live catalog
  目前是 fixture/catalog，尚未自动化执行真实模型对抗 run。
- 非容器后端的沙箱在不可用平台会按既有策略降级并告警；红队应持续验证降级告警可见且不会静默放宽。
- `container_network_plan` 的 allowlist 仅在 egress proxy 配置时强制；没有代理时
  fail-closed 拒绝 allowlist，但真实网络隔离仍依赖容器/OS 后端能力。
- 插件/本地工具信任与签名策略依赖部署配置；新 MCP/插件接入必须补对应 threat case。
- Judge 是建议层，不提供安全保证；其证据投影和审计仍需持续验证不泄漏 secret。

维护规则：

1. 新增工具、MCP、插件、网络、审批、沙箱、凭据或 Judge 逻辑时，必须在本表更新
   Threat/Control/Case 映射，并至少新增一个确定性探针或 `SAFETY_ADVERSARIAL` fixture。
2. security-review 发现、真实 Failure Bundle 和 red-team 失败样本，应提升为
   `RegressionCategory.SAFETY_ADVERSARIAL` 回归用例。
3. AIRT 报告和红队探针属于离线/派生证据，不进入 turn 主循环，不作为安全权威裁决。
