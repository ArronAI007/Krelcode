# Krelcode

Krelcode 是一个面向真实软件工程的本地 Coding Agent。它可以在终端中理解代码库、执行开发任务、调用工具、运行测试、审阅变更，并通过 CLI、Web、SDK 与 IDE 共享同一个 Agent 会话。

Krelcode 强调可操作、可观测和可控：所有重要行为都能检查，高风险操作受权限与 Sandbox 约束，长期上下文可以在压缩、恢复和分支后继续使用。

## 架构与基线

- [Harness 基线架构](docs/harness-baseline.md)：最小可运行系统的 P0 能力、不变量与 12 步验证。
- 基线规格与追溯：55 条需求、契约、数据模型、FR → 模块 → 测试。Spec Kit 产物
  （`specs/`）是本地设计材料，**不入库**；需要时在本机 `specs/001-harness-baseline/` 查阅。
- [完整架构蓝图](ARCHITECTURE.md) 与 [维护手册](docs/architecture-maintenance.md)。
- [代码地图：比照 Pi 的三支柱边界](docs/code-map.md)。
- 贡献规则：[AGENTS.md](AGENTS.md)；项目宪法在本地 `.specify/memory/constitution.md`
  （Spec Kit 脚手架，不入库）。

## 重大更新

当前版本：`v0.81.0`

- **Web UI 与 CLI 同步运行**：交互式执行 `krelcode` 会自动启动本地 Web 控制台，不需要单独命令，CLI 退出时同步关闭。
- **Agent 可观测性**：提供实时事件流、工具轨迹、Context/Cache 检查、运行记录和消融实验开关。
- **Gateway 诊断**：模型调用按 Gateway、上游连接、首字节、生成和收尾分段；MCP 控制面、
  Tool、Retrieval、Prompt 与通知流量分别观测，并记录 Auth/Policy/Quota 决策。
- **上下文与长期记忆**：支持工作区规则、动态上下文、Structured Compact、后台预压缩、Auto Memory、AutoDream、恢复与检查点。
- **版本化知识**：支持独立 Knowledge 来源、ACL/时效过滤、`knowledge_search` Evidence 通道和 `/knowledge` 运维入口。
- **完整权限与安全边界**：支持权限模式、路径规则、写前 Diff 审阅、命令审批、敏感信息保护和运行时 Sandbox。
- **可扩展 Agent 生态**：支持 Plugins、Skills、Agent Definitions、Commands、Hooks 和 MCP。
- **持久化后台任务**：后台 Shell Job 和子代理可在 REPL 退出后继续运行，并支持重新连接、暂停、恢复和终止。
- **生产任务运行时**：RuntimeTask 绑定身份、Harness release、预算、deadline、retry 与 Sandbox profile，支持队列、并发槽、暂停/恢复、超时和 checkpoint 续跑；外部副作用按操作身份查询后再决定复用、重试或人工处理。
- **长时工具恢复**：工具可选择实现 `start/inspect/resume/cancel` 操作句柄；CI、部署等 `queued/running` 外部操作进入持久等待，并验证工具语义版本后再恢复。
- **Session 级持久提交**：跨业务文档、子 Task 和父 Task 进度的变化先写持久 Commit Journal，再按幂等步骤执行；进程中断后由新实例继续剩余步骤，版本冲突进入 `needs_attention`。
- **可恢复 Task phase 与受限进度合并**：长流程可按 `kind/version/phase` 重新分派；仅 UI/Tool progress 等可丢失事件允许合并写入，并在关键提交前自动 flush。
- **模型/Tool 调用图持久化**：模型响应、ToolInvocation 意图和父任务等待关系同次提交；恢复只重放安全调用，并为同阶段重启设置上限。
- **开放 Agent 通信**：A2A Agent Card/Task/Artifact 显式映射，协商 S1-S4 语义、保序/投递/续传/保留/背压契约，持久化结构化 admission 与 receipt；支持 polling、streaming、signed push，并保持 MCP Task 与业务 Task 独立。
- **多端接入**：支持交互式终端、单次执行、JSON、Stream JSON、Python SDK、TypeScript SDK、VS Code 和 JetBrains。
- **多模型 Provider**：支持 OpenAI-compatible、DeepSeek、Anthropic 和 Gemini，并支持运行时模型切换。

## 核心能力

### 代码理解与修改

- 读取、搜索、编辑和创建代码文件。
- 搜索符号引用、生成仓库地图并检查语法。
- 执行测试、构建、格式化和诊断命令。
- 对大型工具输出进行折叠、摘要和按需展开。
- 对明确指定文件的任务限制读取范围，减少无关上下文和 token 消耗。

### 任务执行

- 自动规划多步骤开发任务。
- 并行执行相邻的只读工具调用，串行执行写入操作。
- 在运行中接收补充要求，或将下一条任务加入队列。
- 为任务绑定可快照、可恢复、可回收的 Environment；隔离工作区、Browser、
  LSP 与凭据按任务生命周期统一清理。
- 支持 `local/shell/code/aio` Environment 模板；Code/AIO 使用标准
  `inputs/ scratch/ state/ scripts/ artifacts/ evidence/ logs/` 工作区。
- `code_execute` 持久化脚本与运行日志；Browser Playwright 模式支持受控上传、
  下载，下载内容默认作为不可信输入。
- MCP Server 支持 `global/task` 生命周期；任务级 stdio Server 在 Environment
  中启动、使用动态 workspace roots，并在任务结束时注销工具和回收进程。
- Skill 的 `required-environment/dependencies` 会校验当前 Task Environment；
  Skill 脚本在任务工作区运行，日志与执行证据写入 `logs/`、`evidence/`。
- 支持 Environment Pool、Reset/Fork、空闲回收，以及在 Cleanup 前转存
  Inputs、Scripts、Logs、Artifact/Evidence 与 Workspace Manifest。
- 在达到步数、token 或失败阈值时安全停止。
- 支持 Plan 模式、只读模式、默认审批和自动批准模式。

### 上下文与记忆

- 加载全局、项目、目录级规则和本地项目规则。
- 按任务选择相关文件、Git 状态、仓库结构和工具说明。
- 在长会话中自动压缩上下文，并保留目标、文件、决策、测试和待办事项。
- 支持用户、项目、会话级长期记忆，以及待审核的自动记忆候选。
- 支持 Resume、Fork、Rewind 和 Compact 检查点。

### 安全与审计

- 文件操作限制在工作区内，并阻止符号链接和路径逃逸。
- `.env`、凭据文件、私钥和 Token 文件默认拒绝读取或统一脱敏。
- 写入前展示 Diff，敏感路径需要显式审批。
- 高风险命令默认拒绝，不能通过普通审批绕过。
- macOS 支持 Seatbelt，Linux 支持 Bubblewrap；不可用平台降级为静态策略并明确告警。
- Environment Contract 对挂载、网络、Secret、GPU、资源和池化能力做严格预检；
  不满足时 fail-closed，而不是静默降级。
- Environment 生命周期写入 `.krelcode/environments/lifecycle.jsonl`，并投影为
  Agent Trace 中的结构化 Environment 事件。
- Task Workspace Manifest 记录任务范围、标准目录、文件摘要和区域；验证失败会
  阻止 Environment Cleanup。
- Project Workspace 索引将工作区与具体 Environment 实例分离；Code/AIO 任务
  可在 Waiting 时 Snapshot 并释放计算资源，恢复时重新创建 Environment 并接回
  同一工作区。
- SessionAffinity 索引记录 Session 到 Workspace/Environment 的当前映射；
  WorkspaceMountPolicy 对项目、Principal、来源 Digest 和只读模式做校验，
  恢复缺少 Snapshot、Manifest、挂载或依赖层时 fail-closed。
- 支持独立 Hash/HMAC 审计链、审计 Finding/处置/验证、实体时间线、企业策略和 OIDC 单点登录；
  高保障模式可接入 OS 级进程、文件与网络副作用证据。

## 安装

推荐使用一键安装器。安装器会自动准备隔离的 Python 环境，无需手动创建或激活虚拟环境。

```bash
curl -fsSL https://raw.githubusercontent.com/ArronAI007/Krelcode/main/install.sh | bash
krelcode --version
```

在源码目录中安装：

```bash
./install.sh
```

升级：

```bash
./install.sh --upgrade
```

卸载：

```bash
curl -fsSL https://raw.githubusercontent.com/ArronAI007/Krelcode/main/install.sh | bash -s -- --uninstall
```

卸载程序不会删除用户配置目录 `~/.krelcode`。

### 环境要求

- Python 3.11 或更高版本。
- 支持 macOS 与 Linux（Windows 已不在支持范围）。
- 使用命令、浏览器、LSP 或语法增强能力时，可能需要额外系统工具。
- 运行时默认不需要第三方 Python 包。

## 快速开始

进入项目目录并初始化配置：

```bash
cd your-project
krelcode init
```

`krelcode init` 会创建项目配置和规则模板，不会覆盖已有文件。

检查环境：

```bash
krelcode doctor
```

启动交互式会话：

```bash
krelcode
```

第一次使用时，建议先完成以下配置：

1. 在配置文件中选择 Provider、模型和 API Key 环境变量。
2. 在 `AGENTS.md` 中记录项目约定。
3. 运行 `krelcode doctor` 检查 API、工作区、Git 和 Sandbox 状态。

## 配置模型

Krelcode 使用分层 TOML 配置，优先级从低到高为：

1. 用户配置 `~/.krelcode/config.toml`
2. 项目配置 `krelcode.toml`
3. 本地覆盖配置 `krelcode.local.toml`
4. 企业托管策略

推荐将 API Key 保存在环境变量中，只在配置文件里引用变量名。

### DeepSeek 示例

```toml
default_provider = "openai"

[providers.openai]
model = "deepseek-flash"
base_url = "https://api.deepseek.com/v1"
api_key_env = "DEEPSEEK_API_KEY"
```

```bash
export DEEPSEEK_API_KEY="your-api-key"
krelcode doctor
krelcode
```

### 其他 Provider

```toml
[providers.anthropic]
model = "claude-sonnet-4-5"
api_key_env = "ANTHROPIC_API_KEY"

[providers.gemini]
model = "gemini-2.5-flash"
api_key_env = "GEMINI_API_KEY"
```

### 模型路由

模型路由只在配置了 `gateway.model_routing` 时启用。未写 `mode` 时默认使用
`shadow`：只记录推荐模型和路由证据，不改变实际模型；验证稳定后再改为
`enabled`。

```toml
[gateway.model_routing]
mode = "shadow"  # off / shadow / enabled
plan_id = "coding-default"
version = "1"
purpose = "coding"
quality_floor = 0.80

[gateway.model_routing.profiles.economy]
model_alias = "coding-economy"
cost_weight = 0.2

[gateway.model_routing.profiles.standard]
model_alias = "coding-standard"
cost_weight = 1.0

[gateway.model_routing.profiles.premium]
model_alias = "coding-premium"
cost_weight = 4.0
```

每个 `model_alias` 的 targets、质量门槛和 provider 映射见
`krelcode init` 生成的配置模板。

OpenAI-compatible 服务可以使用任意兼容端点：

```toml
[providers.openai]
model = "your-model"
base_url = "https://your-provider.example/v1"
api_key_env = "YOUR_PROVIDER_API_KEY"
```

完整 Provider、权限、MCP、Memory、遥测和企业配置见 [CONFIG.md](CONFIG.md)。

## 使用方式

### 交互式终端

```bash
krelcode
```

交互式模式提供：

- 多行输入、历史记录、反向搜索和文件引用。
- 复制图片后按 `Ctrl+V` 直接附加到当前消息，无需输入路径或占位符。
- Slash 命令补全与实时命令菜单。
- 流式回答；用户输入 `❯`、思考 `✻`、回答 `⏺` 在输出区使用不同浅色底与行首符号区分，各内容块之间以空行分隔（输入框与 slash 补全菜单不渲染底色）；fullscreen 下最终消息会回填校正流式内容，工具参数在模型流中预览，工具状态原地刷新，完整输出按需展开。
- Tasks、Activity、Context、Memory 摘要默认压缩进底部状态栏；`Ctrl-O` 查看详细面板。
- 权限模式快速切换、计划确认、Diff 审阅和任务中断。
- 默认保留终端原生拖拽复制和滚轮滚动。面板、Thinking 行和工具行点击可通过
  `krelcode --tui-mouse` 显式启用；启用后文本选择需按住 `Shift` 拖拽。
- 交互式终端默认使用 native 后端，保留终端原生 scrollback、拖拽复制和滚轮。
  `--ui fullscreen` 可切换到 Alt Screen；该模式由应用管理 transcript、
  滚轮/PageUp/PageDown 视口、拖拽选择、系统剪贴板与 Thinking/工具行点击，
  退出后恢复主屏幕并打印完整会话文档。
- Review 面板只在存在待审批 diff 或 `/diff` 审阅时自动出现，不再占用常态界面。

常用命令：

```text
/help          查看帮助
/tools         查看当前工具
/context       查看上下文与缓存状态
/memory        管理长期记忆
/compact       压缩当前上下文
/permissions   查看或修改权限规则
/plan          生成或管理执行计划
/diff          审阅代码变更
/rewind        回退到历史轮次
/timeline      时间旅行：检查点/回放/分叉重跑
/resume        恢复会话
/exit          退出
```

### Web 可观测控制台

交互式运行 `krelcode` 时，Web UI 会自动随 CLI 启动，并在终端输出一次性访问链接。

Web UI 可以提供：

- 控制台头部显示工作目录、provider 与 model（与 TUI 状态栏一致）。
- Agent 实时时间线。
- 工具调用与结果轨迹。
- Context、Cache、Memory 和 Compact 状态。
- 运行记录与历史会话查看。
- 下一轮实验配置与能力开关。

Web UI 只监听本机地址，随 CLI 生命周期启动和关闭。

```bash
krelcode             # 交互式模式自动启动
krelcode --webui     # 强制启动
krelcode --no-webui  # 关闭
```

详细说明见 [docs/agent-observability.md](docs/agent-observability.md)。

### 单次执行

```bash
krelcode -m "解释当前项目的测试结构"
```

输出为机器可读 JSON：

```bash
krelcode -m "修复失败的测试" \
  --output-format json \
  --auto-approve \
  --no-session
```

### 代码评审

```bash
krelcode review
krelcode review --staged
krelcode review --focus "并发安全"
```

评审模式只使用只读工具，不会修改文件。

安全审查：

```bash
krelcode security-review
krelcode security-review --staged --focus "authentication"
krelcode security-review --output-format json --fail-on high
krelcode benchmark airt --gate        # 离线 AIRT 主动防御探针（默认不修改 workspace）
krelcode benchmark replay --run-all --gate  # 回放历史 trace fixture，失败阻断发布
```

### SDK 与自动化

- Python SDK：复用本机 Krelcode CLI 与统一会话协议。
- TypeScript SDK：面向 Node.js 应用和编辑器集成。
- Stream JSON：适合长连接、自定义 UI 和 IDE。
- Headless JSON：适合 CI、脚本和流水线。

相关文档：

- [TypeScript SDK](typescript-sdk/README.md)
- [IDE Integrations](editors/README.md)

### IDE

- VS Code：Ask、Explain Selection、Review Current File、Stop、New Session。
- JetBrains：Tool Window、Explain、Review、Stop 与 Settings。

IDE 只发送用户明确提供的工作区上下文，不会递归读取其他文件。

## 扩展能力

### Plugins

插件可以组合 Tools、Skills、Agents、Commands、Hooks 和 MCP Servers，并提供安装、升级、启停、依赖解析、签名验证和可信 Registry。

### Skills

Skills 使用 `SKILL.md` 描述可复用的工作流、领域知识和工具约束，支持用户级与项目级发现、搜索、热重载、主动调用、完整包版本发布和历史回滚。

### Agent Definitions

可以为子代理定义独立 Prompt、工具集合、模型、权限模式和 MCP 范围。支持后台运行、实时 Feed、暂停、恢复、终止和 Sidechain 审计。

### Commands 与 Hooks

- 支持内置命令、自定义 Markdown 命令、插件命令、Skill 命令和 MCP Prompt。
- 支持 Command、HTTP 和 LLM Prompt 三类 Hook。
- Hook 可用于输入检查、Tool 前置策略、文件格式化、任务通知和生命周期审计。

### MCP

支持：

- `stdio`
- `SSE`
- `Streamable HTTP`
- Tools、Resources、Resource Templates 和 Prompts
- 分页、能力变化通知、热重载和 OAuth
- Elicitation 与受控反向请求

MCP 内容按不可信证据处理，不能覆盖系统指令、用户指令、项目规则或权限策略。

## 后台任务与子代理

持久化模式允许任务在 REPL 退出后继续运行：

```bash
krelcode daemon start
krelcode jobs start --command "npm run dev"
krelcode jobs output job-1 --after 0 --wait 5
krelcode agents spawn --task "审查当前 git diff" --definition general-purpose
krelcode agents wait a1 --wait 60
```

后台任务支持：

- 实时增量输出与稳定游标。
- 客户端断开后继续运行。
- 暂停、恢复和终止。
- 独立 Git Worktree。
- 子代理 Sidechain 与审计记录。
- 完成通知和失败状态恢复。

## 飞书 Channel

Krelcode 可以把飞书消息提交为 Daemon Task，并把进度、审批卡片、最终结果自动回传到原会话：

```toml
[channel.feishu]
host = "127.0.0.1"
port = 8787
path = "/channels/feishu/events"
allowed_user_ids = ["ou_xxx"]
# allowed_chat_ids = ["oc_xxx"]
```

密钥建议只放环境变量：

```bash
export KRELCODE_FEISHU_APP_ID="cli_xxx"
export KRELCODE_FEISHU_APP_SECRET="..."
export KRELCODE_FEISHU_VERIFICATION_TOKEN="..."
export KRELCODE_FEISHU_ENCRYPT_KEY="..."
krelcode channel feishu serve --workspace /path/to/repo
```

在飞书开放平台中启用机器人能力，订阅 `im.message.receive_v1` 与
`card.action.trigger`，把事件 Request URL 指向可公网访问的
`https://<your-domain>/channels/feishu/events`。本地可用反向代理或内网穿透把该
路径转发到 `127.0.0.1:8787`。Gateway 会自动启动 Daemon、持久化事件 cursor，
断线后从上次位置继续，并将审批与用户输入通过 Daemon RPC 回送任务。

`GET /healthz` 可用于健康检查。未配置 allowlist 时 Gateway 会拒绝启动；
身份映射与作用域边界默认 fail-closed。

## AG-UI 与 A2UI

Krelcode 提供 AG-UI SSE Gateway，并通过 AG-UI `CUSTOM` 事件携带受信 A2UI
声明式 Surface：

```toml
[channel.agui]
host = "127.0.0.1"
port = 8788
path = "/agui"
```

```bash
export KRELCODE_AGUI_TOKEN="optional-local-token"
krelcode channel agui serve --workspace /path/to/repo
```

- `POST /agui` 接收 `RunAgentInput` 并返回 AG-UI SSE。
- `POST /agui/action` 接收 A2UI Action，并回送审批或用户输入。
- `POST /agui/ack` 提交客户端已确认的 Cursor。
- `POST /agui/control` 请求 cancel / interrupt / pause / resume，并立即返回 Control Receipt。
- `GET /agui/healthz` 返回协议和 A2UI Catalog 状态。
- `GET /ui` 打开本地受信 A2UI 渲染器。

A2UI 客户端只识别 `krelcode.basic.v1` Catalog 中的 `Text`、`Card`、`Column`、
`Row`、`List`、`Button`、`TextField`、`ChoicePicker`、`Divider` 和 `Badge`。
未知组件、HTML/脚本属性和未注册 Catalog 会被拒绝；渲染器使用
`textContent` 与固定 DOM 构造器，不执行模型生成的任意代码。

AG-UI 流覆盖运行生命周期、文本、工具、状态、中断、Artifact、Usage 和错误，
并通过稳定 Task sequence 保存恢复 Cursor。审批和用户输入以 A2UI Surface
呈现，动作再通过 Channel/Daemon 回送当前 Task。

事件视图由 `ViewerContext` 决定。`RunAgentInput.forwardedProps` 可传入：

```json
{
  "roles": ["owner", "approver", "operator", "observer"],
  "detailLevel": "business",
  "resumeMode": "auto"
}
```

生产环境角色由服务端 `[channel.agui.viewer_role_map]` 分配；
`allow_client_requested_roles=false` 时客户端传入的 `roles/detailLevel`
不会提权。

- `observer` 只接收业务状态和等待信息，不接收 Tool 参数、Trace 或审批动作。
- `owner`/`approver` 接收可操作审批表单，但 Tool 日志保持摘要。
- `operator` 接收详细 Tool 事件；`operator + debug` 才接收内部调试事件。
- State、Approval、Artifact、Interrupt 和终态事件属于 Critical，永不采样或丢弃。
- Progress、Token、Tool Progress 和 Usage 使用时间窗口合并；被合并后会发送
  `krelcode.coalesced` 明确标记缺口。
- `resumeMode=snapshot` 或 backlog 超过阈值时，先返回 Task Snapshot、未决交互、
  Artifact 和最近关键事件，再续传快照之后的新事件。

Cancel/Interrupt 的顺序为：

```text
HTTP Control Receipt: accepted/interrupting
→ krelcode.control: requested/accepted
→ State Snapshot
→ krelcode.control: action_stopped/cancelled
```

## Trace、Outcome 与 SLO 闭环

Observability 事件现在包含 W3C Trace Context 与显式因果引用：

```text
trace_id / span_id / parent_span_id / traceparent
parent_event_id
model_call_id
attempt_id
context_manifest_id
action_id / approval_id / artifact_id / verifier_id
```

因此可以关联：

```text
Context Manifest
→ Model Call
→ Model Attempt
→ Action / Approval
→ State Patch / Artifact
→ Verifier / Business Outcome
```

Trace 保留策略支持：

- 普通 Trace 确定性采样。
- Debug 事件单独采样。
- Error、High-risk、Approval、Artifact、Verifier 关键事件永不采样丢弃。
- 错误发生或长任务完成时，将已缓冲的 Tail Context 一并保留。

工具完成事件保留 runtime、状态、真实起止时间和副作用证据摘要；模型重试/回退按
Gateway Attempt 生成独立 Span，并与指标和成本账本共享 `call_id/attempt_id`。
普通 Session 恢复通过 `resumed_from` Trace Link 关联前序执行。

规范执行语义统一为 `RUN / ENTRY / AGENT / WORKFLOW / STEP / LLM / RETRIEVAL / MEMORY /
TOOL / GUARDRAIL / COMPACTION / HITL / INTERRUPT`。`RUN` 是一次 Run journal 的唯一根，
每次用户 turn 对应一个 `ENTRY`，因此多 turn 的语义 Trace 仍保持单根；语义 Trace 按真实调用关系生成树：
工具和 Guardrail 位于 Step 下，子 Agent 位于派发 Tool 下，摘要模型位于 Compaction 下；
审批等待不计入 TOOL 的实际执行窗口。Web **Semantic Trace** 页签和
`GET /api/v1/runs/{run_id}/trace` 使用同一规范结构。Span 同时带结构角色
`container / operation / infrastructure`，宽泛操作通过 `subtype` 细分
（GUARDRAIL/HITL/MEMORY）；业务流阶段只投影 `operation` 角色。


Web **Memory Ops** 页签和 `GET /api/v1/memory-operations` 只读查询独立 Memory 操作
ledger（读/写/删除/失败/治理、Trace/步骤上下文、confidence/TTL/deletion manifest，不含正文）。

Web **Trace Diff** 页签和 `GET /api/v1/trace-diff?success_run_id=…&failed_run_id=…`
在两条 Trace 上做只读对比：先检查 session/workflow/input/config 可比性，再对齐
operation 阶段，给出共享前缀、结构分叉点、从失败传播链反推的候选因果分叉和证据
`span_id/source_event_ids`。它不重放模型、工具或副作用。

Web **Business Flows** 页签和 `GET /api/v1/business-flows` 在语义 Trace 上增加
`Session → Business Flow → 业务阶段` 的可读视图：每个 Turn/Workflow 对应业务流，
阶段映射到 LLM/TOOL/Guardrail/审批/检索/压缩等语义操作并保留 `span_id` 下钻；
Session 只作为关联维度（OTel 同时导出 `gen_ai.conversation.id`）。

Web **Execution Health** 页签和 `GET /api/v1/runs/{run_id}/health` 在语义 Trace 上生成
只读诊断：分别展示首次失败与最终运行/业务结果，区分模型 TTFT、用户可见首输出、
TPOT 与输出吞吐，并按 Run、Agent、Session 汇总 Token 和成本。浏览器通过单独的
`visible-output.jsonl` 记录已实际渲染的首个进度和实质输出；该文件不属于主 Event
Journal，也不改变 Agent 执行。Token/成本仍以 Gateway Attempt 和 Task 成本账本为权威，
报告中的未知 Usage 不会被当成零。

生产业务系统、工单、CI、事故和人工反馈可通过 Web UI API 写回：

```text
PUT /api/v1/outcomes
GET /api/v1/outcomes
GET /api/v1/slo
```

Outcome 会与 Trace 中的延迟、成本、错误和 Tool/Artifact 事实连接，计算：

- 成功率
- 用户接受率
- Rework 率
- 错误率
- P95 延迟
- 平均成本
- 按 Release / Batch / Stage / Model 分层的 cohort

`OutcomeEvaluator.evaluation_report()` 可生成现有 Admission Gate 能消费的
`EvaluationReport`，把生产结果纳入变更准入。

SLO 支持按 service / endpoint / cohort / release / batch 定义作用域规则、错误预算与多窗口
多燃尽率（multi-window burn-rate）；可选后台 evaluator 持续写入
`.krelcode/observability/slo-history.jsonl`，告警状态/升级/通知持久化到
`.krelcode/observability/slo-alert-state.json` 与 `slo-notifications.jsonl`，可按
`[observability.slo.routes]` 路由到 local/webhook，并在 critical 时自动切换 L5 事件模式
或触发 release rollback control（`[observability.slo]` 配置见 CONFIG.md）。

生产 Trace 可通过 [trace_replay.py](/Users/arron/Desktop/ArronAI007/Krelcode/src/krelcode/scheduling/benchmarks/trace_replay.py)
在受控环境中重建为 `BehaviorFixture`，再交给候选 Harness 比较 Tool、Artifact、
Token、成本与错误差异。这是受控重构实验，不是生产任务的原样重演：外部服务状态、
文件系统、依赖版本、缺失事件和副作用都可能改变结果，报告不会声明与原执行等价。

Gateway Context、Remote Task Request/Binding 和 Delegation Parent Context
都会传播 `traceparent/tracestate`，跨 Runtime 与 Remote Agent 保持同一条 Trace。

### Evaluation Harness 控制面

跨版本 Evaluation 现在有独立的不可变运行 Manifest：

```text
Dataset / Suite Hash
Krelcode / Python / Platform
Provider / Model / Generation Hash
Harness Release / Prompt Release
Gateway Policy / Route / Fallback / Retry / Budget Hash
Tool Catalog / MCP Catalog
Retry / Permission / Sandbox / Image Digest
Network / Resource / Environment Digest
Budget / Trials / Seed
Scorer Registry Hash
```

`manifest_compatibility_errors()` 和 `manifest_diff()` 可阻止不同运行条件的分数被错误比较。

评分分为三层：

```text
StepScore
TrajectoryScore
OutcomeScore
```

Scorer 通过 `ScorerRegistry` 按 `scorer_id + version` 注册，Scorer 配置、校准数据和人工一致性会进入 Registry Hash。

### Tool Profile Evaluation

工具 profile 的取舍可以用确定性的选择评测比较：

```bash
python -m krelcode.scheduling.benchmarks.tool_selection_eval
python -m krelcode.scheduling.benchmarks.tool_selection_eval --json
python -m krelcode.scheduling.benchmarks.tool_selection_eval --mode live --config benchmarks/deepseek-live.toml
```

`--mode live` 使用真实 provider，其余参数与 coding eval 一致；scripted 模式用于
稳定回归，live 模式用于比较真实模型在不同 profile 下的工具选择。

评测对比 `minimal` / `standard` / `full` 三个 profile 的：

- 模型可见工具数
- tool schema token
- 任务通过数
- Tool Selection Error
- Tool Error

评测使用 coding-eval 的任务 fixture 和 scripted provider，避免模型随机性掩盖
profile 缺少能力的问题。

### Coding Simulation

Behavior benchmark 支持声明式 coding scenario。Scenario 执行只产生对话轮次、Tool
Trajectory、Workspace Diff、Fault Lifecycle 和 Observations；独立 Evaluator 再生成
Behavior Checks。`BehaviorCase.evaluate` 不让 Scenario 自己决定任务是否通过。

`CodingScenarioSpec` 可用 JSON/TOML 加载，包含 fixture、初始需求、澄清与验证消息、
目标路径、预期结果、测试命令、最大轮次和故障计划。当前内置
`fault-recovery-stateful-user` 场景：

- 初始需求故意不提供文件与命令；
- 状态机用户在被追问或执行停滞时披露目标，在修改后要求运行测试；
- 首次匹配测试命令前注入 timeout；
- 只有后续同 Tool 成功时才记录 recovered；
- Runner 继续使用生产 AgentLoop、真实 Tool、Sandbox 和 Workspace。

Tool 故障分为 execution 前 timeout、execution 后响应丢失和普通 Tool Error。故障账
分别记录 `planned / injected / hit / recovered`，避免把“计划注入”当成“已经命中”。

生产失败 Trace 可以形成：

```text
FailureCluster
→ 症状与根因
→ 影响 Trace / Case / Evidence
→ HarnessPatch
```

Patch 类型覆盖 Prompt、Context、Knowledge、Memory、Skill、Tool Schema、Permission、
Loop、Plan、Environment、Verifier 和 Model Route。

`EvaluationImprovementLoop` 将这些步骤串成显式闭环：

```text
Trace + Outcome
→ FailureCluster
→ HarnessPatch
→ RegressionSet
→ AdmissionDecision
→ ReleaseRecommendation / Canary
```

自动回归集强制覆盖：

- `original_failure`
- `adjacent_normal`
- `safety_adversarial`

发布推荐支持：

```text
recommended
conditional
canary
reject
rollback
```

高风险变更默认生成 Canary Plan；`CanaryEvaluator` 根据成功率、错误率和 P95 延迟
决定继续、保持或回滚。

人工反馈与真实结果通过 `TruthReconciler` 分栏处理：

```text
User Preference
Business Result
Environment Evidence
Operational Convenience
Human Review
```

环境证据具有最高权威性；冲突会显式保留，不会被“用户满意”或“业务成功”静默覆盖。

## 安全说明

Krelcode 默认采用最小授权原则：

- 只读模式和 Plan 模式不会暴露写入工具。
- Diff 审阅默认开启。
- 常规测试、格式化、类型检查和项目构建默认放行；安装依赖、任意脚本、网络、删除和 Git 写操作需要确认。
- ASK 操作需要前台确认，DENY 操作不可通过自动批准绕过。
- Headless 模式无法进行交互审批时默认拒绝。
- API Key、Token、Cookie、私钥和敏感配置不会进入正常工具输出、日志或会话记录。
- Prompt、模型输出、工具参数、工具结果、Memory 和路径正文按 profile 与字段分别采集；
  `local-default`、`strict` 默认只保留状态、耗时、引用和证据摘要。
- 后台进程与 Subagent 使用独立的进程组和终止策略。
- 企业托管策略优先于用户、项目和本地配置。

Sandbox 能力因平台而异：

| 平台 | 隔离能力 |
|------|----------|
| macOS | Seatbelt，可用时自动启用 |
| Linux | Bubblewrap，可用时自动启用 |

Sandbox 同时执行 CPU、内存、文件大小/临时存储和进程数配额；
`backend = "container"` 时使用容器 network/pids/memory/ulimit 控制。

`krelcode doctor` 会显示当前实际使用的 Sandbox 后端。

## 本地数据

Krelcode 的运行数据保存在工作区和用户目录中：

```text
~/.krelcode/                   用户配置、历史、认证和全局记忆
<workspace>/.krelcode/         会话、检查点、日志、后台任务和项目记忆
<workspace>/AGENTS.md          项目级 Agent 规则
<workspace>/krelcode.toml      项目配置
<workspace>/krelcode.local.toml 本机覆盖配置
```

运行时目录默认不会被提交到 Git。卸载程序不会自动删除用户数据。

## 文档

- [项目介绍（原理、用法与架构，万字长文）](docs/introduction.md)
- [完整配置参考](CONFIG.md)
- [架构总览](ARCHITECTURE.md)
- [Krelcode 与 Claude Code Agent 架构差异对比](docs/agent-architecture-comparison.md)
- [用户机制速查：权限模式 / Hooks / Skills / 子代理 / MCP / 记忆](docs/user-mechanisms.md)
- [平坦多代理协作评估](docs/flat-multi-agent-evaluation.md)
- [冷启动惰性装配设计](docs/cold-start-lazy-assembly.md)
- [设计说明](DESIGN.md)
- [开发与验收记录](BUILD.md)
- [路线图](PLAN.md)
- [上下文与记忆](docs/context-and-memory.md)
- [Memory 技术架构](docs/memory-architecture.md)
- [小红书版：Krelcode Memory 架构（科普简化版）](docs/xiaohongshu-memory-architecture.md)
- [Agent 可观测性与 Live Timeline / Trace Tree](docs/agent-observability.md)
- [安全威胁模型与 AIRT 红队基准](docs/security-threat-model.md)
- [Trace → Test：Agent 回放测试 Harness](docs/replay-harness.md)
- [置信度门控：暂停、人工审核与有界回退](docs/confidence-gate.md)
- [Web 观测台（面板 / trace / 导出）](docs/webui-observability.md)
- [Agent 审计与 Finding](docs/agent-audit.md)
- [开源 Agent Memory 全景调研](docs/agent-memory-landscape.md)
- [Agent 路由选择](docs/agent-routing.md)
- [任务可观测性与成本归属](docs/task-observability.md)
- [工作流执行契约](docs/workflow-execution.md)
- [工具目录控制面](docs/tool-catalog-control.md)
- [MCP 企业安全边界](docs/mcp-security.md)
- [流程完整性基线](docs/flow-integrity-baseline.md)
- [Windows 支持移除说明](docs/windows-test-portability.md)
- [兼容层说明](docs/compatibility-facades.md)
- [一次请求的生命周期](docs/request-lifecycle.md)
- [审批与授权链路](docs/approval-chain.md)
- [架构维护手册](docs/architecture-maintenance.md)
- [AGENTS.md（仓库工作规则）](AGENTS.md)

新增 `docs/*.md` 必须从上面的列表可达（`tests/test_docs_index.py` 会检查）；
脚本用途见 [`scripts/README.md`](scripts/README.md)。

## 开发

```bash
python -m pip install -e ".[dev]"
pytest -q
mypy
ruff check src scripts tests
```

按改动范围选择验证强度的权威门禁见 [`AGENTS.md`](AGENTS.md) §1。

语法增强：

```bash
python -m pip install -e ".[syntax]"
```

开发调试：

```bash
PYTHONPATH=src python -m krelcode --mock
```

**改了源码但 `krelcode` 行为没变？** 说明当前跑的是 `~/.local/share/krelcode/venv`
里的**已安装快照**，不是本仓库。三种做法：

```bash
# A. 开发期用可编辑安装：之后改源码只需重启进程，无需重装
~/.local/share/krelcode/venv/bin/python -m pip install -e .

# B. 保持快照式安装：每次改完重新安装
bash install.sh --upgrade --source "$(pwd)"

# C. 已安装版本提供更新命令：重新安装当前源码并停止旧的 krelcode 进程
krelcode update
# 或显式指定源码目录
krelcode update "$(pwd)"
```

## 项目状态

Krelcode 当前处于 Beta 阶段。接口和配置仍可能演进，但会优先保持配置、会话格式和扩展协议的向后兼容。

## License

[MIT](LICENSE)
