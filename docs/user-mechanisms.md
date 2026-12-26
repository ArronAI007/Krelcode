# 用户机制速查：权限模式 / Hooks / Skills / 子代理 / MCP / 记忆

本文是面向使用者的**一页速查**：告诉你 Krelcode 有哪些用户可见机制、怎么配、怎么用。
内部实现与契约细节分别见各自的机制文档（文末「延伸阅读」）；配置项权威列表始终以
[`CONFIG.md`](../CONFIG.md) 为准。

## 1. 斜杠命令：控制面不进入模型

交互式会话里以 `/` 开头的输入是**控制面命令**（如 `/memory`、`/permissions`、`/mcp`、
`/skills`、`/agents`、`/plugins`、`/compact`、`/export`），由 `CommandRegistry` 分流，
**不会作为提示词发给模型**。

- 查看全部命令与参数提示：`/help`
- 交互与事件流语义见 [`docs/request-lifecycle.md`](request-lifecycle.md) §2

## 2. 权限模式

四种内置模式（唯一事实来源：`src/krelcode/contracts/security_modes.py` 的
`DEFAULT_PERMISSION_MODES`），严格度由低到高为 **Plan < 只读 < 默认 < 全自动批准**：

| 模式 | 别名 | 行为 |
|---|---|---|
| Plan（只读调查并生成计划） | `plan` | 禁止副作用，只允许本地只读工具；先出计划，等明确批准后执行；退出 Plan 回到「默认」 |
| 只读 | `readonly` | 禁止副作用，只允许本地只读工具 |
| 默认（按规则审批） | — | 只读调用可并发；写调用串行，仍受审批规则约束 |
| 全自动批准 | `auto` / `autoapprove` | 常规 ASK 自动批准；DENY 与显式 ASK 规则仍然有效 |

要点：

- 权限模式只决定**模式级闸门**；具体命令还要过审批规则（`deny > ask > allow`，见
  `/permissions` 与 `/allow`）与沙箱。
- 模式可以**收窄不能放大**：企业策略在审批策略之前生效（`narrow_permission_mode`）。
- 沙箱降级会打印 `[sandbox] 已降级...` 并发出 `SandboxDegraded` 事件；显式指定
  `seatbelt`/`bubblewrap` 不可用时 fail-closed。
- 审批与授权链路细节见 [`docs/approval-chain.md`](approval-chain.md)。

## 3. Hooks（生命周期钩子）

配置在 `krelcode.toml` 的 `[[hooks]]`：

```toml
[[hooks]]
on = "file_edited"              # 触发器，见下表
command = "ruff format {path}"  # 模板变量自动 shell-quote
tools = ["write_file", "edit_*"] # 可选 glob；只作用于工具型触发器
timeout = 30
enabled = true
```

支持三种类型：`command`（子进程）、`http`（http/https URL）、`prompt`（提示注入）。

**事件表**（`src/krelcode/hooks.py::SUPPORTED_TRIGGERS`，共 16 个）：

| 分组 | 触发器 |
|---|---|
| 会话与输入 | `session_start`、`session_end`、`user_input`、`user_prompt_submit`、`run_finished` |
| 工具与文件 | `pre_tool_use`、`post_tool_use`、`file_edited`、`tool_completed`、`tool_failed` |
| 压缩 | `pre_compact`、`post_compact` |
| 子代理 | `subagent_started`、`subagent_feed`、`subagent_state`、`subagent_finished` |

安全模型：

- 钩子**只能由用户在配置里定义**，LLM 无法注册；`krelcode.toml` 与 `.krelcode/` 是写保护路径。
- 钩子子进程继承**净化后的环境**，默认不传宿主 API key/token/proxy 等秘密。
- 失败、超时、输出过大都不会中断主循环；只有显式 `block` 决策或 Unix 退出码 `2` 会阻断对应工具调用。
- 模板变量值来自模型工具参数或用户输入，替换前按平台 shell 规则引用。

### 默认工具面

`standard` profile 默认只预加载 8 个 `CORE_TOOLS`（`ask_user`、`edit_file`、`grep`、
`read_file`、`run_command`、`tool_search`、`update_plan`、`write_file`）。其余工具的
发现路径：

- 模型可调用 `tool_search(query=..., load=true)` 按需发现并加载 schema；
- 或显式开包：`[tooling].profile = "delegation"`（`spawn_agent`、`agent_read`、
  `agent_control`）、`"research"`（浏览器/web）、`"data"`（notebook/迁移）、
  `"ops"`（后台作业/记忆资产）、`"full"`（全部）；
- `/tools` 会列出 deferred/已加载状态；`/agents` 查看子代理及其与任务的共享并发占用。

## 4. Skills（文件系统型 Agent Skills）

- 发现位置：项目 `.agents/skills/`、`.krelcode/skills/`；全局 `~/.agents/skills/`、
  `~/.krelcode/skills/`；以及内置 `src/krelcode/execution/builtin_skills/`。
- 形态：`<name>/SKILL.md`，以 YAML frontmatter 开头，正文**按需加载**（渐进披露：
  先注入名称/描述，模型需要时再读正文），避免把整份 skill 内容提前塞进上下文。
- 管理入口：`/skills`（列表/重载）、`/skill`（查看与调用）；配置扩展路径见 `CONFIG.md`。

## 5. 子代理（Subagents）

主代理通过工具派生**独立上下文**的子代理执行子任务：

| 工具 | 用途 |
|---|---|
| `spawn_agent` | 派生后台子代理（`task` 需自包含，子代理看不到父对话历史） |
| `wait_agent` | 等待一个或多个子代理结果 |
| `list_agents` | 查看子代理状态 |

内置角色：

| 角色 | 说明 |
|---|---|
| `Explore` | 只读搜索/分析，读写工具被拒 |
| `Plan` | Plan 模式下的只读调研 |
| `general-purpose` | 默认；需要探索+行动的复杂多步任务 |
| `claude` | 兜底角色，使用子代理可用的全部工具 |
| `statusline-setup` | 配置声明式状态行 |
| `claude-code-guide` | 回答 Krelcode 用法问题 |
| `verifier` | 独立对抗式验证（给定范围、基线、观察到的检查与声明） |

自定义：`~/.krelcode/agents/<name>.md` 与项目 `.krelcode/agents/<name>.md`（项目覆盖全局）。

要点：

- `/agents list` 首行显示编排占用（活动/上限、任务数、子代理数、等待数，以及上限来源）；观测失败会输出告警行而不是静默按 0。
- 子代理最多**一层**：定义里声明 `spawn_agent` 会被装配期校验拒绝（`assert_no_nesting`）。
- 多个子代理并行写文件时传 `isolated=true`，各自在独立 git worktree 分支（`krelcode/decision/agent-<id>`）工作。
- 并发上限：`runtime.max_concurrency`（默认 2）、`max_subagents`（默认 8）、
  可选总量天花板 `runtime.max_orchestration_concurrency`（默认 0 不限，子代理让路给任务）。

## 6. MCP（外部工具协议）

配置在 `krelcode.toml` 的 `[mcp_servers.<name>]`，支持 stdio 与 HTTP 传输：

```toml
[mcp_servers.fetch]                 # stdio
command = "uvx"
args = ["mcp-server-fetch"]
lifecycle = "global"                # global | task（任务级由当前 Environment 启动）

[mcp_servers.remote]                # HTTP
url = "https://mcp.example.com/mcp"
```

- 工具注册在 `ToolRegistry`，按 `<server>__` 前缀命名。
- `/mcp` 查看状态；`MCPSupervisor` 做配置 diff 热重载，单服务器失败只告警不阻断其余。
- 认证支持 OAuth（`[mcp_servers.*.oauth]`）；安全边界见 [`docs/mcp-security.md`](mcp-security.md)。

## 7. 记忆（Memory）

三层作用域：`user` / `project` / `session`。**JSONL 是唯一权威**（`entries.jsonl`），
`MEMORY.md` 索引与 `topics/*.md` 是可重建的派生视图：

- 索引 `.krelcode/memory/MEMORY.md`（有界：≤200 主题、每行 150 字符、总计 24,000 字符），
  正文按需由只读工具 `memory_search(id|topic)` 读取。
- 用户作用域正文只写用户目录（`~/.krelcode/memory/`），不复制到项目目录。
- 记忆始终作为不可信 Evidence 注入，不能覆盖指令/规则/权限。

常用命令：

| 命令 | 作用 |
|---|---|
| `/memory list [user\|project\|session]` | 列出已确认记忆 |
| `/memory add <text> [--scope user\|project\|session] [--type user\|feedback\|project\|reference]` | 写入 |
| `/memory show <id>` / `/memory search <关键词>` | 查看 / 搜索 |
| `/memory correct <id> <text>` / `/memory forget <id>` | 纠正 / 删除 |
| `/memory review [pending\|accepted\|rejected\|all\|accept <id>\|reject <id>]` | Auto Memory 候选审核 |
| `/memory scopes` / `/memory metrics` / `/memory trace <id>` | 作用域与可观测 |
| `/memory export [user\|project\|session] [<path>]` | 导出为一份可读 Markdown（跨工具共享） |

## 延伸阅读

- 完整配置与所有键：[`CONFIG.md`](../CONFIG.md)
- 权限与审批：[`docs/approval-chain.md`](approval-chain.md)
- 上下文与记忆：[`docs/context-and-memory.md`](context-and-memory.md)、
  [`docs/memory-architecture.md`](memory-architecture.md)
- MCP 安全：[`docs/mcp-security.md`](mcp-security.md)
- 一次请求的完整链路：[`docs/request-lifecycle.md`](request-lifecycle.md)
- 与 Claude Code 的架构对照及取舍：[`docs/agent-architecture-comparison.md`](agent-architecture-comparison.md)
