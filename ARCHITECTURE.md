# Coding Agent 架构参考（Krelcode 设计蓝图）

本文总结主流 coding agent（Claude Code、OpenAI Codex CLI、Cursor、Aider、OpenHands、Gemini CLI）
的通用架构与技术栈，作为 Krelcode 逐步实现的设计蓝图。

> **基线入口**：[`docs/harness-baseline.md`](docs/harness-baseline.md)。
> 本文是完整设计蓝图；**P0 基线**由 §1–§5、§21–§22 与
> 本地 `specs/001-harness-baseline/`（Design 产物，不入库）共同定义，
> 其余章节是 P1/P2 演进记录。
>
> **导航**：§1 总体 · §2 主循环 · §3 工具 · §4 上下文 · §5 安全 · §6 技术栈对照 ·
> §7 分步映射 · §8 REPL 对齐 · §13 IDE · §14 浏览器/Notebook · §15 TUI/Diff ·
> §16 Benchmark/遥测 · §17 Web UI/观测 · §18 Capability/Gateway · §19 环境契约 ·
> §20 审批 · §21 契约边界 · §22 Turn 四阶段 · §23 runtime 域边界 ·
> §24 恢复语义 · §25 编排并发

## 1. 总体架构

所有主流产品都收敛到同一模式：**LLM 主循环 + 工具执行 + 上下文管理**，外加安全层与交互层。

```
┌─────────────────────────────────────────────────┐
│ 交互层   REPL / TUI / IDE / 流式渲染 / 审批弹窗    │
├─────────────────────────────────────────────────┤
│ Agent 核心                                       │
│   · 主循环: LLM → tool_calls → 执行 → 回填 → 再推理 │
│   · 系统提示词 + 项目上下文注入 (AGENTS.md/git状态)  │
│   · 上下文管理: token估算 / 压缩摘要 / 大输出落盘    │
├─────────────────────────────────────────────────┤
│ 工具层                                           │
│   文件: read / write / edit / glob / grep        │
│   执行: run_command (超时/截断/后台进程)           │
│   扩展: MCP / 本地插件 / Skills / web_search     │
├─────────────────────────────────────────────────┤
│ 安全与权限层                                      │
│   沙箱: Seatbelt / Landlock / Docker             │
│   审批: 白名单 / 危险命令确认 / 只读区              │
├─────────────────────────────────────────────────┤
│ 模型层   LLM API 客户端: tool-calling / 流式 / 重试 │
└─────────────────────────────────────────────────┘
```

## 2. Agent 主循环（心脏）

```python
while steps < max_steps:
    response = llm.complete(messages, tools)
    if response.tool_calls:
        results = executor.run(response.tool_calls)   # 可并行
        messages += [assistant_msg, *tool_result_msgs]
    else:
        break          # 纯文本回复 = 任务完成或向用户提问
```

关键点：
- 工具报错时把错误文本作为 tool result 还给 LLM，让它自我修正（错误恢复）
- 最大迭代步数防止失控
- 工具结果过长时截断/落盘，只留摘要进上下文

## 3. 工具层设计要点

| 工具 | 设计要点 |
|------|----------|
| read_file | 输出带行号；大文件截断 |
| write_file | 全量覆盖；新建目录 |
| edit_file | 精确字符串替换 (old→new)，要求唯一匹配；替换失败给出清晰错误 |
| run_command | 超时；stdout/stderr 合并截断；返回 exit code |
| grep / glob | 直接调 ripgrep / fnmatch，比让 LLM 拼 shell 命令更快更稳 |
| MCP | 标准协议接入第三方工具生态 |

## 4. 上下文管理

- token 估算（chars/4 粗估或 tiktoken），接近预算时压缩旧对话为摘要
- 项目上下文自动注入：user/project 分层 AGENTS.md、按需目录规则与安全 @import、git 分支/diff 状态、目录结构
- 分层记忆：user 跨工作区、project 跟随仓库、session 跟随会话；结构化记录经统一边界脱敏并作为动态 Fragment 注入
- 请求级装配：PromptSnapshot、工具目录、Turn Intent、Hooks 经 ContextSource 收集，ContextAssembler 统一排序、隔离异常、计算 cache 边界并生成 provider-bound system message
- Aider 的 repo-map：用 tree-sitter 生成代码符号地图，低成本让模型了解全仓库

## 5. 安全与权限

- 沙箱：macOS Seatbelt (sandbox-exec)、Linux Landlock/seccomp、Docker/microVM
- 企业策略：managed `EnterprisePolicy` 在动态工具池与审批策略前执行，不能由用户配置/CLI 放宽
- 合规审计：独立 `ComplianceAuditor` 订阅 EventBus，JSONL hash-chain/HMAC，不复用 session 恢复文件
- 身份：OIDC Authorization Code + PKCE + discovery/JWKS RS256；token 仅入私有 store，审计只记录 Principal metadata
- 权限模式：只读 / workspace-write（可写工作区+tmp，默认禁网）/ 全权限
- 审批流：越权操作弹确认，可持久化为规则（如命令前缀白名单）

## 6. 主流产品技术栈对照

| 产品 | 语言 | 交互 | 沙箱 | 特点 |
|------|------|------|------|------|
| OpenAI Codex CLI | Rust (早期 TS) | TUI | Seatbelt/Landlock | AGENTS.md 约定 |
| Claude Code | TypeScript | CLI | OS沙箱+审批 | 工具精简，MCP 生态 |
| Cursor | TS+Rust | IDE | 云/本地混合 | 代码索引 (embedding) |
| Aider | Python | CLI | 无(靠git) | repo-map, git 深度集成 |
| OpenHands | Python | Web | Docker | 事件流架构 |
| Gemini CLI | TypeScript | CLI | Seatbelt/Docker | 开源 |

结论：TS 或 Python 都够用（瓶颈在 LLM 调用）；工具协议向 OpenAI tool-calling 格式收敛；
沙箱与审批是"玩具"和"生产力工具"的分水岭。

## 7. Krelcode 的分步映射

见 PLAN.md：Step 1(模型层+REPL) → 2(主循环) → 3(文件工具) → 4(Shell工具)
→ 5(循环加固) → 6(安全层) → 7(上下文管理) → 8(交互增强)
→ MCP/Skills/Plugins 生态 → 多会话 metadata/fork/resume/rename/search/native exchange。

## 8. Claude Code REPL 六步对齐

| Claude Code 阶段 | Krelcode 对应实现 |
|------------------|-------------------|
| 1. REPL 组装请求并分流命令 | `InputProcessor` 统一规范化/命令分类/附件/Hook；`CommandRegistry` 分流 COMMAND/UI/CONTROL/PROMPT；`AgentRuntime.start_query` 产生 turn 级事件流 |
| 2. QueryEngine 注入 tools 并发起流式 API | `TurnToolPool` 按权限/运行模式/MCP 健康/Skill allowlist 生成本轮 schema；Provider adapter 统一 OpenAI/Anthropic/Gemini 流式协议 |
| 3. 流式解析 tool_use | Provider 发出 `ToolCallStarted/ArgumentsDelta/Ready`；`StreamingToolExecutor` 在模型流结束前登记已完整调用 |
| 4. 分发并执行工具 | 连续只读工具并发；mutating/未知工具作为 barrier 串行；执行顺序为工具池边界→JSON→Schema→审批→execute |
| 5. 封装 tool_result 回填 | `ToolResult`/富 blocks 按原 tool index 保序转成 provider wire 格式；先提交 assistant(tool_calls)，再追加全部 result |
| 6. REPL 消费事件并继续循环 | 有界 `QueryEvent` 背压、renderer drain/flush、ApprovalBroker 前台审批、Esc/Ctrl-C 中止、Enter steering、Alt+Enter 排队下一条 |

## 13. IDE 扩展层（P1-3）

```text
VS Code Extension ───────────────┐
                                 ├── Editor Bridge / SDK ── stream-json v1
JetBrains Tool Window/Actions ───┘                              │
                                                         Krelcode CLI
                                                   ┌───────────┴───────────┐
                                                   │ AgentRuntime + Tools   │
                                                   │ MCP / Sandbox / Memory │
                                                   │ Prompt / Compact       │
                                                   └───────────────────────┘
```

VS Code 与 JetBrains 只实现宿主职责：命令/Action、输入 UI、Output/Tool Window、当前
选区与诊断采集、权限确认。二者共享协议和行为契约，不共享 Provider 代码；JetBrains
不依赖 Node，而是直接管理 `krelcode --input-format stream-json` 子进程。这样 IDE
离线、Daemon、REPL、SDK 与 headless 仍走同一条权限和工具执行链。


## 14. 浏览器 / Notebook / 数据库迁移（P1-4）

```text
                     ┌── BrowserRuntime ── static SafeHttpClient
Browser tools ───────┤                    └─ Playwright (optional, explicit)
                     └─ session TTL / element IDs / approval-bound actions

Notebook tools ─────── nbformat 4 validate → targeted cell edit → atomic replace
                       (outputs are never raw; no implicit kernel)

Migration tools ────── bounded file discovery → framework graph → static findings
                       (no DB connection; apply/rollback = run_command + Sandbox)
```

这三种能力都采用 discoverable tool tier，避免扩大每次请求的 core Schema。工具只在对应
`[browser]/[notebook]/[database]` 启用时进入 Registry；`--no-browser`、`--no-notebook`
与 `--no-database` 可以独立关闭。Browser 的 click/fill/screenshot 仍是 mutating，
在 plan/read-only 模式下被 TurnToolPool 排除并在默认模式走审批；Notebook 写工具与
Migration create 同样不进入只读池。领域执行策略由 Task Workflow L9 提供，而不是污染
稳定 L1 Base Prompt。

## 15. 高级 TUI / Diff 审阅（P2-1）

交互层在原有 `PromptWriter + Panel Dock + stream renderer` 上增加模态 diff review
surface。默认 `fullscreen` 模式使用应用自有的 alternate-screen viewport；`native` 模式
仍保留终端原生 scrollback：

```text
Tool approval / /diff
  └─ DiffReview → DiffPager overlay
       ├─ file/hunk/line 导航
       ├─ bounded + redacted unified diff
       └─ y/n/q → ApprovalBroker / SandboxPolicy
```

`Review` 是默认第五个 Panel Dock 面板，和 `Tasks / Activity / Context / Memory` 共用
稳定布局与缓存快照。写前审阅只读取目标文件和工具参数，不先执行写入；普通 `/diff` 只
采集 Git tracked/staged/安全 untracked 文本。diff 引擎和 Git 采集在 UI 层之外保持纯数据、
可测试、零第三方依赖，实际执行仍完全经过现有权限、审批、Hook 与 Sandbox 链。

全屏页的公共 TUI 底座按以下边界分层：

```text
terminal_caps  环境能力（truecolor / OSC 8 / synchronized output / Kitty / iTerm2）
terminal_image 图片协议编码与可读 fallback
graphemes      extended grapheme、ANSI-aware 列宽、折行、截断、选区切片
layout_tree    VStack / HStack / ScrollView / clip / hitbox / width-aware cache
tool_renderers render_call / render_result 扩展点与 Bash、diff、read、image 内建实现
```

所有宽度与切片只走 `graphemes.py`，不得按 Python 索引切 emoji 或 CJK。第三方工具只能
注册受限的 UI renderer；renderer 缺失或异常时必须回退到通用工具面板。终端能力不确定
时保守关闭 OSC 8 和图片协议，并保留 `text (url)` / `[图片 …]` 的可读降级。

输入编辑器采用词感知折行：英文优先在空格边界断行，CJK/超长单词再回退到 grapheme
边界；slash 候选固定显示在输入框下方，最多 5 行，状态行放在候选之后，避免补全菜单
吞掉整个页面。Thinking 默认只渲染一行摘要，完整推理必须由用户显式展开，防止 reasoning
模型把正文区挤到不可见。

## 16. 规模化 Benchmark 与隐私遥测（P2-3）

Live Benchmark 仍以生产 `AgentLoop → PromptAssembler → Provider → Tool/Sandbox` 为唯一
执行路径。`benchmarks/suite.py` 只提供命名 suite 与确定性 round-robin 分片，不复制 case
实现；`report_store.py` 严格加载 content-light JSON 后再由 `BehaviorReport` 重建 trial，
重新计算 Wilson CI、pass@k/pass^k、flaky、p50/p95、token 与 tool error rate。分片聚合要求
provider/Prompt/runner profile 一致、case/trial 不重叠、trial 连续且 coverage 完整。

```text
EventBus（旁路只读）
  → TelemetryRuntime（enabled? policy? sampled?）
  → bounded normalizer / event whitelist
  → TelemetryStore（0600 JSONL, 10k events/10 MB/30d）
  → HttpTelemetryTransport（remote HTTPS only）
  → 2xx 后 ack；失败保留
```

`TelemetryRuntime` 永不读取 Prompt、代码、路径、工具 arguments/output 或异常原文；只消费
typed event 中的稳定类别和计数，再转换为分桶值。consent 位于用户目录，项目配置只能调
endpoint、采样率与队列参数，不能把项目自动变成采集源。managed `allow_telemetry=false`
在 runtime 与 CLI 两个边界执行。队列、consent、install ID 与 export 均使用原子私有写入并
拒绝 symlink；遥测故障 fail-open，不影响 Agent 主任务。

## 17. 独立 Web UI / Agent Observability（新增）

Web UI 与 CLI/TUI 是并列前端，共同消费 `AgentRuntime`、`EventBus`、Session 与实验
profile，而不是让 Web 进入 CLI 渲染链或 AgentLoop：

```text
                       ┌── CLI / TUI
AgentRuntime + EventBus├── Web UI (CLI 生命周期内 localhost HTTP + SSE)
                       ├── SDK / stream-json
                       └── IDE adapters
          │
          ▼
ObservabilitySink
  ├─ EventProjector + SecretRedactor
  ├─ bounded asyncio queue
  └─ .krelcode/observability/runs/<id>/{manifest,events}.jsonl
```

关键边界：

- `observability/` 只依赖 core 事件契约；`webui/` 只依赖 observability；
- Sink 的同步 EventBus handler 只做投影、脱敏和入队，磁盘 I/O 在后台任务执行；
- 队列满、磁盘错误、投影错误和 SSE 断连都不向 Agent 主流程传播；
- `RunManifest` 在运行前冻结 provider/model/config/tool catalog/experiment hash；
- Web 修改实验 profile 后只影响下一轮进程，turn 中途禁止热改；
- Sandbox、Permission、Network、auto-approve 和 managed policy 不在消融白名单；
- Web UI 不提供独立启动命令；交互式 `krelcode` 在同一进程内托管 Gateway，并随 CLI 关闭；
- Web Gateway 只绑定 loopback，使用随机 token 兑换 `HttpOnly + SameSite=Strict` cookie；
- CLI 与 Web 共享 EventEnvelope schema，后续 SDK/IDE 可复用同一 SSE/JSONL 投影。

这使可观测性和消融实验属于运行时基础设施，而呈现与交互仍保持可替换。

## 18. Capability Registry、Gateway 与远程任务

统一能力视图是只读聚合，不改变各能力的执行所有权：

```text
ToolRegistry ───────┐
MCPSupervisor ──────┤
SkillManager ───────┼─→ CapabilityRegistry.snapshot()
AgentDefinitions ───┤     kind / version / owner / scope
Remote Agents ──────┘     health / gateway / provenance
```

执行仍按协议和能力边界分流：

```text
ToolIntent
  ├─ Local / Sandbox → LocalToolRuntime / SandboxRuntime
  ├─ MCP → MCPRuntime → MCPGateway → MCP Server
  └─ Remote Agent → RemoteAgentTaskExecutor
                       → RemoteAgentTransportPort
                       → A2A / vendor Agent API
```

远程 Agent 使用任务契约而不是同步函数：`RemoteAgentDescriptor` 声明身份、
版本和能力；`RemoteTaskBinding` 持久关联 `local_task_id` 与
`remote_task_id`；状态、事件、Artifact、错误、预算和控制动作通过统一 DTO
映射。`AgentGateway` 负责任务级准入，`RemoteAgentTaskExecutor` 负责把远程
结果转换为本地 `RuntimeTask` 结果，父任务始终保留最终验收责任。

Tool 的 `output_schema` 与输入 Schema 一样是执行契约。Runtime 在结果进入历史
和任务状态前校验结构化输出，失败时产生稳定的 `output_schema_validation`
错误，而不是让无效结果继续污染后续上下文。

## 19. Environment Contract 与 Action 级 Secret

Sandbox 后端不等于完整 Environment。Krelcode 现在分别描述：

```text
EnvironmentContract
  image / OS / architecture
  filesystem mounts
  network policy
  secret references
  package and tool requirements
  CPU / memory / storage / process / GPU limits
  timeout / idle / concurrency
  persistence / snapshot / cleanup / audit policy
```

`RuntimeSandboxBinding.environment` 把该契约绑定到一个 Task。Runtime 验收时比较
Environment 与后端能力；隔离级别、网络、镜像、Secret 投递、Snapshot 或资源
能力不足时，在真正的 Agent Turn 之前 fail-closed。Checkpoint 会记录环境
Contract digest，便于恢复时判断环境是否仍一致。

`LocalEnvironmentProvisioner` 提供本地与隔离工作区的 create / prepare /
snapshot / restore / dispose 生命周期。隔离工作区不直接修改用户真实目录；
本地工作区仍保留给需要真实 IDE 文件状态的 CLI 场景。

Secret 只以 `SecretReference` 出现在 Contract 中。执行侧通过
`CredentialBrokerPort` 获取短时 Grant，仅向目标子进程注入所需环境变量，并在
子进程创建后尽快撤销 Broker 侧 Grant。Grant 的持久化表示只记录 secret 名称和
environment id，不记录明文。

## 20. Action Approval 与 Preview–Commit–Verify

Action 审批不只绑定 Tool 名称，而是绑定具体 Action：

```text
ActionApprovalRequest
├── action / task / session / trace identity
├── actor、agent definition、agent version、runtime actor
├── purpose、resource、risk、data sensitivity
├── side effect、reversibility、environment digest
├── preview digest
├── target object versions
├── requested approval scope
└── failure policy、compensation、alternatives、expiry
```

审批成功生成 `ApprovalGrant`。Grant 绑定 Action id、参数 digest、Preview
digest、Environment digest、目标对象版本、审批人、审批范围和有效期。现有
`yes/no/always` 交互保持兼容：

- `yes` → `ONCE`
- `always` → `ACTION_CLASS`，并保留原有命令 allow 规则行为
- auto-approval → 由策略签发短期 `ONCE` Grant

执行前会重新读取目标文件版本并比较 Grant。等待审批期间文件、参数、Environment
或目标对象发生变化时，Action 以 `approval_stale` fail-closed，并要求重新审批。

Action 完成后产生 postcondition verification：

- 文件变更验证真实文件 digest；
- 外部系统可通过 Action Result evidence 提供 `external_verification`；
- 无法查询真实状态时标记为 `unverified`，超时或已知可能产生副作用时标记为
  `indeterminate`。

人工验收通过时生成 `HumanReviewSignature`，绑定审批人、最终响应 hash、验收
证据 digest、验收条件和 Task scope，避免只记录一句 `human_review=approved`。

## 21. 契约层边界（`contracts/` 只放 DTO 与纯函数）

契约层是唯一被所有运行时层依赖的共享内核，因此它的边界必须可机械校验，而不是靠
约定。`tests/test_contracts_purity.py` 强制执行三档规则：

**A 档 · 硬禁止（无豁免）**：文件系统、进程、网络、数据库、线程、日志、动态导入

```
os  subprocess  socket  urllib  http  sqlite3  shutil  tempfile
importlib  threading  multiprocessing  logging  asyncio
```

以及所有 IO 调用形态：`open()`、`Path()` 构造、`read_text/write_text/exists/mkdir/
unlink/iterdir/glob/resolve` 等路径操作、`subprocess.*`、`urllib.request.urlopen`。

需要字节或路径的契约一律用 `str` / `bytes` / `Path` **类型注解**表达，转换交给
`core/paths.py`、`core/trace_ids.py`、`core/abort.py` 这类底层 helper。

**B 档 · 仅类型**：`pathlib` 可以作为类型出现（9 个文件，预算只允许下降），但契约
不得构造或操作路径。

**C 档 · 用量预算**：非确定性来源按"总用量上限"约束，只允许下降：

| 模块 | 上限 | 现存用途 |
|---|---|---|
| `time` | 96 | DTO 的默认 `created_at` / `updated_at` |
| `hashlib` | 79 | DTO 的内容摘要（`digest` 属性） |
| `uuid` | 40 | 默认对象 id |
| `random` / `secrets` | 0 | — |

新增一处就会超预算而失败——时间与 id 必须由调用方注入，而不是在 DTO 构造时产生。

**为什么"纯函数"留在契约层**：像 `contracts/plan_ops.py`（解析 plan 输入、计算快照
差异）虽然是*语义*，但它是**纯函数**：只依赖入参与 `contracts.plan` 的 DTO，无 IO、
无时钟。它被 `agent`、`safety`、`tools`、`session`、`ui` 同时使用，而依赖规则不允许
`tools`/`safety` 依赖 `agent`——把它"迁到有名字的域包"会立刻制造层层反向依赖。
判断标准是**纯度**，不是"看起来像业务逻辑"。

维护这些边界的可操作规则（拆分、批量改导入、门面退休、类型检查与验证协议）
见 [`docs/architecture-maintenance.md`](docs/architecture-maintenance.md)。

## 22. 一次 Turn 的四阶段与模块归属（`agent/turn`，P0 基线）

`agent/turn` 曾经按"防循环依赖"这条轴切分（`runtime_{state,state_models,state_view,
services,service_view,ports,control_adapters,composition,adapter}` 九个模块），结果是
**没人能回答"一次 turn 的某个阶段归谁"**。现在改为按 turn 阶段归属：**目录即阶段**。

```
agent/turn/
├── entry/      loop · runtime · query · steering    进程级编排，不属于单一阶段
├── assemble/   装配：上下文、提示词、预算、环境、契约预检
├── model/      模型：一次模型调用与其路由证据
├── tool/       工具：工具池、执行、审批、副作用、等待
└── replay/     回填：结果应用、中间件提交、验收、进度与停滞恢复
```

归属清单在 [`architecture/turn_phases.toml`](architecture/turn_phases.toml)，由
`tests/test_turn_phases.py` 守护（清单 ↔ 目录必须一致，根目录只允许 `__init__.py`）。

| 阶段 | 拥有的职责 | 代表模块 |
|---|---|---|
| `assemble` | 组装本轮输入与约束：`AGENTS.md`/规则/记忆→提示词、上下文预算、工具池边界输入、环境租约、契约预检、计划/提醒/workflow 选择 | `context_turn`, `runtime_services`, `runtime_ports`, `runtime_state_*`, `runtime_environment_{start,wait,finish}`, `contract_gate`, `budget*`, `reminders`, `planning`, `capability_lock` |
| `model` | 一次模型调用的执行与证据：请求装配结果落地、流式事件、gateway 路由决策、容量/HITL 指标 | `model_turn`, `gateway_route_turn`, `routing`, `runtime_capacity`, `runtime_sinks` |
| `tool` | 工具可见性与执行：动态工具池、schema 校验、审批与 grant 消费、副作用与确认、等待/唤醒、直接工具 | `tool_turn`, `tool_pool`, `tool_governance`, `approval_runtime`, `side_effect_runtime`, `wait_*`, `action_plane`, `streaming_tools`, `direct_tool` |
| `replay` | 结果回填与判定：tool result 应用/脱敏/大输出落盘、中间件 patch 提交、验收与验证链、进度停滞恢复 | `tool_result_*`, `middleware*`, `verification*`, `acceptance*`, `loop_runner`, `loop_state`, `progress`, `observation` |
| `entry` | 进程生命周期编排：`AgentLoop` 门面、`AgentRuntime` 门面、Query 事件流、steering 队列 | `loop`, `runtime`, `runtime_adapter`, `query*`, `inline_runtime`, `steering_*` |

### 规则

1. **目录即阶段，清单必须一致**。新增模块放在 `<phase>/` 下并登记到
   `architecture/turn_phases.toml`；放在 `tool/` 却登记为 `replay`，或把模块留在
   包根目录，都会让 `tests/test_turn_phases.py` 失败——"无主的工具性模块"不再能
   悄悄长出来。
2. **跨阶段 import 边只允许下降**。当前允许的边（例如 `tool -> assemble` 7 处）
   是评审过的存量；想新增一条边，先问**是不是模块归属错了**，而不是抬基线。
3. **阶段内不要出现新的 `*_view` / `*_ports` / `*_service_view` 分层**。这类模块
   只在"确实被多个阶段共用"时才存在（如 `runtime_ports.py`），否则它只是把耦合
   切碎，并没有降低耦合。
4. 大文件按阶段拆分而不是按行数拆分：`runtime_environment_query.py` 1540 行 →
   `runtime_environment_{start,wait,finish}.py` + 共享的
   `runtime_environment_support.py`，正是这条规则的示例。

维护细则见 [`docs/architecture-maintenance.md`](docs/architecture-maintenance.md)。

---

## 23. `runtime/` 的域边界

`runtime/` 是执行侧的落点，也最容易重新长成"大泥球"：任务运行时内部、环境生命周期、编排
单元、跨存储一致性混在一个目录里时，改一处要先分清"这是谁的语义"。

现在按域分目录（清单 [`architecture/runtime_domains.toml`](architecture/runtime_domains.toml)，
由 `tests/test_runtime_domains.py` 守护）：

| 域 | 位置 | 职责 |
|---|---|---|
| `execution` | `runtime/execution/` | 排队、租约、fencing、检查点、事件日志、恢复、保留、状态分层 |
| `environment` | `runtime/environment/` | 环境契约、供给、池化、复用、重置、健康探测 |
| `orchestration` | `runtime/orchestration/` | 编排单元（团队：成员/拓扑/派发/评审/消息/度量） |
| `state` | `runtime/state_consistency.py` | 跨存储提交一致性 |
| `capacity` | `runtime/capacity.py` | 容量/并发快照，被 execution 与 orchestration 共用 |

规则：

1. **每个模块恰好一个域**：新增文件不登记就失败；
2. **目录承载的域必须真的在那个目录下**：`orchestration/` 的模块不许散落在 `execution/`；
3. **命名兜底**：`execution/` 下不允许出现 `team_*.py`（前缀式域归属发现不了"挪回去"）；
4. **依赖方向固定**（`[edges]`）：`orchestration` 只依赖 `contracts` 与 `capacity`，
   不许依赖 `execution` 的内部实现——编排单元通过端口与任务运行时对话。

`orchestration/team/` 的 19 个模块原先住在 `runtime/execution/`，对 `execution` 其他模块
**零依赖**，因此这是一次纯搬移（0 行逻辑改动）。

---

## 24. 编排单元的恢复语义

三类"编排单元"看起来类似，恢复语义完全不同——这个差异必须显式，否则读者会默认都能 resume：

| 单元 | 执行底座 | 崩溃后 | 可恢复 |
|---|---|---|---|
| `subagent` | 自己起 `AgentLoop` + `asyncio.create_task`，进程内信号量限流 | sidechain（`.krelcode/sidechain/<run>/<agent>.jsonl`）保留，可在 `/agents sidechain` 回看 | ❌ `SUBAGENT_DURABILITY = "best_effort"` |
| `team` | `runtime.submit(...)` → 持久化 `RuntimeTask` | 租约 + 检查点 + 事件游标 → takeover | ✅ |
| `workflow` | `runtime.submit_submission(...)` | 同上，另有 `workflow_checkpoint_binding` | ✅ |

显式化的位置：

- `subagent/models.py` 的 `SUBAGENT_DURABILITY` 常量与 `AgentHandle.resumable=False`；
- `SubagentSpawned` 事件的 `resumable` 字段（UI / 审计可直接读）；
- `/agents list` 末尾的一行说明。

**为什么子代理不因恢复而改造**：子代理是交互式短任务，它的价值在"快"——每次 spawn 多一次
持久化提交（实测 ~60ms）会拖慢每一个委派；而且 sidechain 已经保留了完整 transcript，人工
回看的成本接近 resume。需要"可恢复的多单元编排"时用 `team`/`workflow`，它们本来就为长任务
设计。

若未来确实需要子代理可恢复（例如 daemon 长跑场景），路径是：把 `SubagentManager.spawn`
的 `asyncio.create_task(self._run(...))` 换成 `runtime.submit(RuntimeTask, executor)`，
并让 `_spawn_slots` 让位给任务运行时的并发槽——需要单独的恢复语义测试（中断点、租约回收、
sidechain 与检查点的一致性）。

---

## 25. 编排并发：两个旋钮 + 一个天花板

历史上并发是两套互不相干的旋钮：

| 旋钮 | 默认 | 作用域 |
|---|---|---|
| `runtime.max_concurrency` | 2 | 任务运行时槽位（调度器 + 租约） |
| `max_subagents` | 8 | 子代理信号量（不与任务共享） |

两者互不可见 → 一个会话可能同时在跑 `2 个任务 × 8 个子代理 = 16` 路模型流，只有每轮 token
预算在兜底。

`runtime/orchestration/limiter.py` 补上**总量天花板**：

- `runtime.max_orchestration_concurrency`（默认 **0 = 不限制**，行为与历史一致）；
- 配置后，子代理在 `acquire` 时需要满足 `任务活跃数 + 子代理活跃数 < 总量`，即
  **子代理让路给任务**；
- 任务侧只被**观察**（`task_runtime.active_task_ids`），不改变任务运行时自己的调度与恢复
  语义——这是刻意的：动调度循环会牵动租约/检查点，收益不抵风险。

`agent` 侧只依赖 `OrchestrationLimiterPort`（两个方法），不 import 运行时实现。
`OrchestrationLimiter.snapshot()` 给出 `{total, active_tasks, active_subagents, saturated}`，
可接到面板/指标。
