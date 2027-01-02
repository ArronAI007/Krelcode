# Krelcode 配置参考（CONFIG.md）

## 类型化配置视图（`krelcode.core.settings`）

`CONFIG.md` 描述的是**磁盘上的键**；运行期由 `core/settings.py` 提供类型化视图：

```python
from krelcode.core.settings import Settings

settings = Settings.from_config(merged_config)
settings.runtime.max_concurrency      # int，已应用默认值与下界
settings.environment.prewarm_pools    # tuple[Mapping]，已剔除非法条目
settings.tooling.browser_enabled      # 可选工具档位开关
settings.issues                       # 被容忍的配置问题的结构化列表
```

设计约束：

* **容忍而非崩溃**：类型不符的键回退到文档默认值，并记录到 `Settings.issues`
  （装配阶段通过 `note` 打印为 `[config] ...`），避免一个可选旋钮让 Agent 不可用；
  结构性问题（例如某个 section 不是表）同样被记录而不是抛错。
* **布局与合并仍归 `krelcode.config`**：分层、优先级、managed 强制策略、原始
  dict 传递都不变；`Settings.raw` / `Settings.section(name)` 供尚未迁移的消费者使用。
* **`core` 无上行依赖**：`settings` 只依赖 stdlib，可被任何层引用。

新代码应直接使用类型化字段，不要再用 `config.get("x") or {}` + `isinstance` 兜底。

全部 CLI 旗标、REPL 命令、TOML 配置、环境变量、工作区状态目录与事件清单。
本文档有测试守护：每个 CLI 旗标都必须在此出现（tests/test_config_reference.py）。

## 1. CLI 用法

```
krelcode [子命令] [选项]
```

### 子命令（缺省进入 REPL 对话）

| 子命令 | 说明 | 专属旗标 |
|--------|------|----------|
| `doctor` | 环境自检（Python/key/配置/git/工作区/任务状态/Sandbox/MCP 命令），✓⚠✗ 报告；有 ✗ 退出码 1 | `--migrate-task-state`（旧版本写入的任务状态重算 `AgentContract` 身份并落盘，只重算 hash/id，不改语义）、`--quarantine-stale-state`（把当前版本无法读取的持久化任务状态移入 `tasks.stale-<时间戳>`，不动会话历史与记忆）、`--runtime`（输出运行时只读快照；`source=persisted`，内存段需 live 运行时）、`--check-session <path>`（检查会话历史协议：每个 tool call 是否有配对结果）、`--repair-session <path> [--apply]`（默认 dry-run；`--apply` 写回前自动备份 `.bak-<时间戳>`） |
| `init` | 生成 `krelcode.toml` + `AGENTS.md` 模板（不覆盖已有文件） | `--force` |
| `review` | 评审当前 git 变更（只读工具集，天然安全） | `--staged`（只评审暂存区）、`--focus "重点"` |
| `security-review` | 防御性安全审查：security-review Workflow、本地只读工具池、JSON Schema 报告与 CI 风险门禁 | `--staged`、`--focus "重点"`、`--fail-on <严重度>`、`--output-format json` |
| `benchmark` | 真实模型 Prompt/Context 行为 Benchmark 一等入口；另含离线 `judge`（回归集 Judge lift）与 `agentrx`（AgentRx 证据导出）适配器 | `--live`、`--trials`、`--save-report [path]`、`--gate <baseline>`、`--final-acceptance`；`benchmark judge --workspace . [--gate]`；`benchmark agentrx --workspace .`；`benchmark airt [--gate] [--save]`；`benchmark replay --run-all --gate` |
| `audit verify|export|timeline|evaluate|findings|dispose|verify-finding` | 校验/导出审计链；按实体查看时间线；评估 Finding；记录处置与后续验证 | `--audit-output`、`--audit-disposition`、`--audit-owner`、`--audit-reason`、`--audit-verified` |
| `telemetry status|enable [local\|remote]|disable|summary|export|clear|send` | 隐私优先的显式 opt-in 遥测；默认 off，项目配置不能静默开启 | `--telemetry-output`、`--telemetry-endpoint`、`--telemetry-sample-rate` |
| `channel feishu serve` | 启动飞书 Webhook Gateway；自动提交 Daemon Task、轮询事件并回传消息 | `--channel-host`、`--channel-port`、`--channel-path`、`--channel-state-path`、`--feishu-app-id`、`--feishu-app-secret`、`--feishu-verification-token`、`--feishu-encrypt-key`、`--feishu-allowed-user`、`--feishu-allowed-chat` |
| `channel agui serve` | 启动 AG-UI SSE Gateway 与受信 A2UI 客户端；支持双向交互、审批和恢复 Cursor | `--agui-host`、`--agui-port`、`--agui-path`、`--agui-token`、`--agui-bindings-path` |
| `update [源码目录]` | 从源码仓库重新安装最新版本的 `krelcode`，并停止旧的 `krelcode` 进程（默认读取 `install.env` 记录的源码路径） | `--source PATH` |

### 通用旗标

| 旗标 | 默认 | 说明 |
|------|------|------|
| `--provider` | 配置/env/openai | openai / anthropic / gemini / mock |
| `--mock` | — | 等价 `--provider mock`（含演示脚本），无需 API key |
| `--model` | 配置/env/provider 默认 | 模型名 |
| `--base-url` | provider 默认 | 任意兼容端点（DeepSeek/Kimi/Ollama 等） |
| `--model-routing` | 配置 | 模型路由模式：`off` / `shadow` / `enabled` |
| `--config` | 自动探测 | 独占 TOML 配置路径；不参与默认层合并 |
| `--workspace` | `.` | 工作区根（所有路径约束与状态目录的锚点） |
| `--audit-output <路径>` | — | `audit export` 的显式导出目标；普通对话不会自动导出审计文件 |
| `--audit-disposition <状态>` | — | `audit dispose` 的 Finding 工作流状态 |
| `--audit-owner <主体>` | — | `audit dispose` 负责人或 `audit verify-finding` 验证人 |
| `--audit-reason <文本>` | — | 处置原因或验证结论，进入独立追加式 Finding 链 |
| `--audit-verified <true\|false\|unknown>` | — | `audit verify-finding` 的后续验证结果 |
| `--telemetry-output <路径>` | — | `telemetry export` 的显式 JSONL 导出目标；文件以 0600 原子写入并拒绝 symlink |
| `--telemetry-endpoint <URL>` | 配置 | `telemetry enable remote` 的 HTTPS 批量接收端点；仅 localhost 测试允许 HTTP |
| `--telemetry-sample-rate <0..1>` | `1.0` | 显式启用时的会话采样率；0 表示不采集 |
| `-m`, `--message` | — | 单次提问模式，执行完退出 |
| `--output-format` | text | `text` 普通输出；`json` 单行结果（配合 `-m`）；`stream-json` JSONL 事件流（配合 `-m` 或 stream-json stdin） |
| `--input-format` | text | `text` 普通 REPL/`-m`；`stream-json` 从 stdin 逐行读取 user/control 消息（SDK/管道） |
| `--max-steps` | 64 | 单轮任务最大 LLM 迭代步数；达到上限时本轮安全中止，可显式调高 |
| `--fail-on` | high | `security-review` 达到 `critical/high/medium/low/info` 时以退出码 1 表示门禁失败；`never` 关闭门禁 |
| `--repeat-failure-limit` | 3 | 同签名调用连续失败 N 次判定卡死中止 |
| `--token-budget` | 不限 | 单轮总 token 预算，超限优雅中止；其中 10%-15%（默认 12%）划拨给重试/降级专用预算；累计消耗超过 70% 自动触发模型 tier 降级 |
| `--retries` | 2 | LLM 瞬态失败（429/5xx/网络）重试次数；指数退避 + full jitter，尊重 Retry-After 并叠加防惊群抖动，同 provider 重试槽位跨 agent 错峰，0 关闭，最多 10 次 |
| `--runtime-durability` | 按模式 | 任务状态持久化：`strict`/`balanced`/`ephemeral`；一次性运行默认 `ephemeral`，REPL 默认 `balanced` |
| `--task-shape` | single-agent | 默认任务形态（`single-agent`/`long-horizon`/`multi-agent`/`hybrid`/`workflow`）；`long-horizon` 及以上启用 `planner_executor` 计划控制 |
| `--context-tokens` | 窗口×75% | 压缩预算；未知模型回退 100000 |
| `--no-compress` | — | 关闭上下文压缩（驱逐+摘要） |
| `--no-context` | — | 跳过启动时工作区上下文注入 |
| `--no-skills` | — | 关闭 Agent Skills（不发现、不注册 Skill 工具） |
| `--skills-dir <路径>` | — | 追加 Skill 根目录，可重复；也支持 TOML `[skills].paths` |
| `--no-plugins` | — | 关闭本地目录插件发现与插件工具 |
| `--plugins-dir <路径>` | — | 追加插件根目录，可重复；也支持 TOML `[plugins].paths` |
| `--output-style <名称>` | — | 覆盖当前 Output Style（内置 default/explanatory/learning）；也可用 `[output_styles].active` |
| `--output-style-dir <路径>` | — | 追加 Output Style 文件或目录，可重复 |
| `--no-output-styles` | — | 禁用 Output Styles |
| `--no-web` | — | 禁用 WebFetch/WebSearch，并关闭 Browser 网络能力 |
| `--no-browser` | — | 禁用 Browser 会话工具；不影响 WebFetch/WebSearch |
| `--no-notebook` | — | 禁用 Notebook inspect/edit/create 工具 |
| `--no-database` | — | 禁用数据库迁移 inspect/validate/create 工具 |
| `--auto-approve` | — | ASK 级操作自动批准（DENY 级仍拒绝） |
| `--no-diff-review` | — | 关闭 REPL 的写前 diff 审阅；审批策略本身仍保留 |
| `--permission-mode default\|read-only\|auto-approve\|plan` | 配置/`default` | 工具权限模式；`read-only`/`plan` 只暴露只读工具 |
| `--sandbox-backend auto\|static\|seatbelt\|bubblewrap` | auto | 运行时隔离后端；显式后端不可用则启动失败 |
| `--sandbox-network` | — | 允许 Sandbox 子进程访问网络（默认关闭） |
| `--no-sandbox` | — | 关闭运行时 Sandbox；权限模式、审批规则与 managed policy 仍生效 |
| `--ui native\|fullscreen` | native | 终端 UI 后端；fullscreen 使用 Alt Screen 和应用内滚动/选择/复制 |
| `--daemon` | — | 启用持久化 daemon；后台 Job/子代理在 REPL 退出后继续运行 |
| `--no-daemon` | — | 禁用 daemon，使用兼容的进程内 Job/SubagentManager |
| `--daemon-idle-timeout <秒>` | 配置/`1800` | daemon 无活动任务时的退出秒数；`0` 表示常驻 |
| `--foreground` | — | `daemon start` 在前台运行，默认后台启动 |
| `--command <shell>` | — | `jobs start` 要执行的后台 shell 命令 |
| `--task <task>` | — | `agents spawn` 子代理任务描述 |
| `--definition <name>` | 内置默认 | `agents spawn` 使用的 Agent Definition 名称 |
| `--after <sequence>` | `0` | `jobs output` / `agents feed` 的起始 sequence |
| `--wait <秒>` | `0` | `jobs output` 等待新输出的秒数；`agents wait` 最长等待秒数 |
| `--channel-host <地址>` | `127.0.0.1` | `channel feishu` Webhook 监听地址；容器或反向代理场景可设为 `0.0.0.0` |
| `--channel-port <端口>` | `8787` | `channel feishu` Webhook 监听端口 |
| `--channel-path <路径>` | `/channels/feishu/events` | 飞书事件订阅 Request URL 的路径 |
| `--channel-state-path <路径>` | 工作区状态目录 | Gateway 事件 cursor 与待处理用户输入状态文件 |
| `--feishu-app-id <id>` | 配置/env | 飞书自建应用 App ID |
| `--feishu-app-secret <secret>` | 配置/env | 飞书 App Secret；命令行会暴露给进程列表，生产建议使用环境变量 |
| `--feishu-verification-token <token>` | 配置/env | 飞书事件 Verification Token |
| `--feishu-encrypt-key <key>` | 配置/env | 飞书事件 Encrypt Key；设置后强制校验回调签名并解密事件 |
| `--feishu-allowed-user <open_id>` | — | 允许触发 Agent 的飞书用户 open_id，可重复 |
| `--feishu-allowed-chat <chat_id>` | — | 允许触发 Agent 的飞书会话 chat_id，可重复 |
| `--agui-host <地址>` | `127.0.0.1` | AG-UI SSE 监听地址；非 loopback 地址必须同时配置访问令牌 |
| `--agui-port <端口>` | `8788` | AG-UI Gateway 监听端口 |
| `--agui-path <路径>` | `/agui` | AG-UI Run 输入与 SSE 输出路径 |
| `--agui-token <token>` | 配置/env | AG-UI API Bearer/query token；推荐使用环境变量 |
| `--agui-bindings-path <路径>` | `.krelcode/channel/bindings.json` | AG-UI Thread/Task Binding 与恢复 Cursor 文件 |
| `--isolated` | — | 在独立 git worktree 中运行子代理 |
| `--fork-context` | — | 子代理继承指令与筛选 Memory，但不继承完整父历史 |
| `--memory-mode off\|suggest\|auto` | 配置/`suggest` | Auto Memory：关闭；候选等待审核；高置信无冲突候选自动写入 |
| `--memory-suggest-threshold` | `0.55` | 候选进入项目本地审核队列的最低置信度 |
| `--memory-auto-threshold` | `0.80` | `auto` 模式自动晋级为结构化长期记忆的最低置信度（仍需无冲突且 Why/How 完整） |
| `--no-mcp` | — | 不启动配置中的 MCP 服务器 |
| `--resume` | — | 恢复会话：裸旗=最新，`--resume <path>`=指定 |
| `--no-session` | — | 关闭会话 JSONL 录制 |
| `--no-checkpoint` | — | 关闭文件检查点及 compact 前 history checkpoint；同时禁用 `/undo`、`/rewind` 的对应恢复 |
| `--auto-commit` | — | 每轮有变更自动 git 提交 |
| `--version` | — | 打印版本退出 |

Live Model Behavior Benchmark 使用独立 CLI：

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--live` | — | 启用真实模型行为层；provider/model 来自用户 → project → local → managed 配置 |
| `--live --list` | — | 列出 suite 的行为场景，不读取 API key |
| `--suite` | `standard` | `smoke`（5 case）/`standard`（16 case×1）/`nightly`（16 case×3）/`extended`（16 case×5） |
| `--shard INDEX/COUNT` | `1/1` | 确定性 round-robin 分片；适合 CI matrix 扩大 trial/case 规模 |
| `--aggregate-shards REPORT...` | — | 合并多个完整、不重叠的 content-light 分片报告；缺失 trial、重叠 case 或 profile 漂移 fail-closed |
| `--trials` | suite 默认 | 每个场景独立 trial 数，限制 1-50；`0` 使用 suite 默认值 |
| `--trial-timeout` | `300` | 单个 trial 总超时秒数；超时只失败当前 trial |
| `--live-max-steps` | `14` | 每个 Agent turn 的最大模型/工具步数 |
| `--sandbox-backend` | `auto` | `auto/static/seatbelt/bubblewrap` |
| `--include-content` | 关闭 | 在调试报告中包含最终答案与工具参数；gate、baseline 保存和最终验收禁止 |
| `--final-acceptance` | 关闭 | 在 fresh live Parity Gate 后运行 Step 112 最终 fail-closed 验收；必须同时提供 `--live` 和 `--gate` |
| `--tune` | 关闭 | 根据失败 trial 的工具轨迹与 checks 生成人工审核用 Prompt 调优候选 |
| `--tune-output` | — | 将内容轻量的 tuning JSON 写入指定文件；不自动修改任何 Prompt |
| `--save-report [path]` | — | 原子保存 content-light live behavior report；省略 path 时写入 `.krelcode/prompts/benchmarks/latest.json`（权限 0600） |
| `--gate <baseline>` | — | 对 fresh full suite 执行 fail-closed Parity Gate；校验 model、Prompt Release/Profile、runner fingerprint、suite 和逐 case 稳定性 |
| `--save-baseline <path>` | — | 完整 16-case × 至少 3-trial 通过后保存 content-light baseline；已有文件默认拒绝覆盖 |
| `--force-baseline` | 关闭 | 显式允许替换已有 baseline；只用于审核后的校准更新 |

## 2. REPL 命令

| 命令 | 说明 |
|------|------|
| `/help` | 帮助 |
| `/version` | 显示当前 Krelcode 版本；本地执行，不调用模型 |
| `/history` | 当前对话历史 |
| `/thinking` | 展开/折叠最近一次思考正文（默认只显示一行摘要） |
| `/plan` · `/plan <任务>` | 查看最近计划 · 进入只读 Plan 模式并生成待确认计划 |
| `/plan approve` · `/plan cancel` | 恢复进入 Plan 前的权限模式并自动执行 · 取消待确认计划 |
| `/permissions` | 当前权限模式、session/workspace 规则与优先级 |
| `/permissions mode <mode>` | 运行时切换 `default / plan / read-only / auto-approve` |
| `/permissions add <decision> <scope> <kind> <pattern>` | 添加 `allow/ask/deny` × `session/workspace` 规则 |
| `/permissions remove <rule-id>` | 按 ID 删除规则 |
| `/tool-output [编号\|last]` | 列出工具输出（默认折叠）；按编号或 `last` 在灰色背景面板中展开 |
| `/telemetry [status\|enable [local\|remote]\|disable\|summary\|export <path>\|clear\|send]` | 查看或管理显式 opt-in 匿名遥测；永不采集 Prompt、代码、路径、工具参数/输出、用户名、hostname 或凭据 |
| `/diff [staged/refresh/next/prev/file <n>/top/end/numbers/close]` | 打开高级 diff 审阅器：审批中显示待写入 unified diff，普通状态显示工作区或 staged Git diff；支持文件切换、滚动、翻页和行号 |
| `/queue [delete <n>\|move <n> <m>\|clear]` | 查看或管理 `Alt+Enter` 排队的下一条消息 |
| `/tools` | 当前动态工具池：core/discoverable/deferred、ToolSearch 已加载状态、来源与排除原因 |
| `/model [provider/]model` | 查看/热切换模型（预算联动，失败不破坏现状） |
| `/cost` | token 用量（本轮+累计）与估算成本 $ |
| `/context` | 最近真实请求的摘要：输入/预算、模型窗口、stable/volatile、工具/source 数量、Working Context 与 compact 状态 |
| `/context detail` | 完整 token/cache/breakpoint/ledger 诊断；默认摘要之外才需要 |
| `/context plan` | 查看最近请求的逐 Fragment source/scope/token、stable/volatile 分布、cache boundary、stable/dynamic/full hash、工具目录 hash、裁剪原因、Memory 命中与上一请求 diff |
| `/context conflicts` | 查看最近 Prompt 的跨层指令冲突、严重度/状态、双方 Fragment、winner、权威裁决、置信度与内容无关 hash |
| `/context why <id>` | 解释 Fragment/source/Memory entry/layer/token-source/omitted item 的归因、位置、哈希、cache/compact 属性与裁剪原因；不输出正文 |
| `/context why conflict:<id>` | 解释单条 Prompt 冲突的 code/status、权威顺序、winner 与 resolution；不输出冲突指令正文 |
| `/context why tool_playbook:<id>` | 查看工具级 Playbook 的 L5/session/cache 属性、工具族、本轮 active tools、定义版本与内容 hash；不输出完整 Prompt 正文 |
| `/context why workflow:<id>` | 查看本轮任务类型、分类置信度、命中信号、L9/turn 属性、Workflow 版本与内容 hash；不输出完整 Prompt 正文 |
| `/context sources` | 查看已注册 ContextSource、最近装配 layer 顺序、来源 token、cache 属性、dropped item 与有界错误诊断 |
| `/context rules` | 查看 user/project/directory 规则入口、@import 来源、字符数与越界/循环/敏感文件问题 |
| `/context attachments` | 查看动态 Context Attachment 的 ID、kind、revision、generation、layer 与 token；不输出附件正文 |
| `/context reminders` | 查看本轮 Reminder Catalog 选中/排除项、trigger、priority、token 预算、去重结果与 content-light 标志；不输出 reminder 正文 |
| `/context fragments [source]` | 列出全部或指定来源的 Fragment、启停状态、group、tokens 与 cache 属性 |
| `/context authoring` | 查看可选 `PromptAuthoringContract` 的启用状态、version/hash、L6 位置与六项能力；不输出契约正文 |
| `/prompt-release` | `list`、`status [id]` 或人类 `approve/reject <id> <candidate-hash>` content-light Prompt Release proposal；Agent tool 无审批入口 |
| `/context enable\|disable\|toggle <id\|source>` | 手动启停单个 Fragment 或整个来源；精确 id 设置优先于 source 设置 |
| `/context reset` | 清除当前会话的全部手动启停设置 |
| `/context cache` | 显示稳定前缀字符/token 数、稳定/动态 Fragment、stable/dynamic/full hash、工具目录 hash、与上一请求相比的 hash/flag/token 差值及 cache segment 归因 |
| `/context ledger` | 显示统一请求身份、instruction/evidence/tool/attachment/working/compact/memory/history/wire hash、完整请求 hash、cache miss 原因、Resume invalidation 与子代理指令继承状态 |
| `/context refresh` | 重采目录树/git/规则文件；规则变化才更新稳定 Fragment，环境变化只替换对应 snapshot/delta attachment |
| `/prompts` · `/prompts list [kind\|source\|state]` | 只读列出主 Agent、Tool、Workflow、Reminder、Subagent、Compact、Review、Hook、MCP、Skill、Plugin Command、Custom Command 与 Output Style 的来源、权限、Hash、Token 和最近真实渲染状态；筛选值可传 kind、source 子串，或 `observed/unobserved/stale/unavailable` |
| `/prompts show <id>` | 查看单个 Prompt Surface 的 source/owner/version、instruction/evidence 角色、authority/trust、stability、content hash、capability、有界 metadata、Surface Contract（Schema ID/hash、timeout、输入/输出上限、脱敏策略）与最近执行状态；永远不显示 Prompt 正文 |
| `/prompts health` | 汇总 surfaces/observed/unobserved/stale/unavailable、真实 render 次数与 contract 失败数，并按 kind 分项；不包含 Prompt 正文 |
| `/prompts observations [kind\|source]` | 查看当前进程内真实渲染过的 surface、render 次数、最后 turn/step、token、contract 状态、耗时与 rendered hash |
| `/prompts active [kind\|source]` | 查看最近真实 Agent turn 的 PromptPlan 摘要与同 turn 实际渲染的 main/tool/reminder surface；不输出正文 |
| `/prompts lint [tool]` | 对当前 ToolRegistry 或指定工具执行 content-light Tool Prompt lint：检查 JSON Schema、必填字段、instructions、when/exclusion、examples、重复项、疑似凭据和示例覆盖；输出稳定错误码、字段名与计数，不回显 Prompt/example 正文。内置/Skill/Subagent 缺 example 为 error，MCP/Plugin 为 warning |
| `/prompts benchmark [status [path]\|list]` | 读取 `--save-report` 生成的 content-light live report 摘要，或列出 16 个真实行为 case；不会触发模型调用或自动产生 API 费用 |
| `/prompts coverage` · `/prompts hash` | 查看核心 Surface 覆盖、kind/role/trust 计数与 content-light 目录 Hash；refresh 只更新旁路目录，不改变 Provider 请求 |
| `/security-review [--staged] [--focus <重点>]` | 对当前 git 变更启动 `security-review` Workflow；本轮只开放 `read_file/grep/glob/find_refs/repo_map/tool_search`，要求返回结构化 Security Review JSON 报告 |
| `/memory` · `/memory list [scope]` | 列出全部或指定 user/project/session 作用域记忆及 ID、类型和内容 |
| `/memory scopes` | 显示各作用域条数与存储路径 |
| `/memory show <id>` | 查看作用域、类型、source、时间、tag、token 与完整内容；ID 支持唯一后缀 |
| `/memory trace <memory-id\|candidate-id>` | 内容无关地查看候选、写入、召回注入、固定及生命周期 lineage；不输出记忆正文 |
| `/memory access` | 查看当前 Agent 的 Memory capability grant；无显式 grant 时显示本地默认过滤 |
| `/memory metrics` | 从 lineage 汇总 Memory 写入索引、撤权/删除传播延迟，并输出 freshness（最后验证年龄/过期数）、retrieval_quality（语义相关性均值/P50/P95/低相关率）、consistency（冲突对/冲突率）与 integrity 指标 |
| `/memory health` | 诊断记忆健康：TTL 配置、过期条目 ID、当前新鲜度/检索质量/一致性汇总与冲突 ID 对（内容无关） |
| `/memory integrity [user\|project\|session] [--quarantine]` | 扫描权威 JSONL 并报告损坏行号与错误类型（`invalid_json`/`non_object`/`missing_text`/`invalid_asset` 等，内容无关）；`--quarantine` 在修复重写前保留 0600 隔离副本并发出治理事件；任何重写前都会自动隔离损坏原文件 |
| `/memory add <text> [--scope user\|project\|session] [--type user\|feedback\|project\|reference] [--why <原因>] [--how <应用方式>] [--topic <主题>]` | 写入指定作用域，缺省 project/reference；feedback/project 强制 Why/How；兼容 `/memory add <scope> <text>` |
| `/memory classify <id> <public\|internal\|confidential\|restricted>` | 修改敏感级别并生成新 revision；后续召回立即使用新级别过滤 |
| `/memory correct <id> <text> [--why <原因>] [--how <应用方式>] [--reason <说明>]` | 原子纠正正文并生成新 revision；纠正原因进入内容无关治理事件 |
| `/memory forget <id> [--mode hard_delete\|quarantine] [--dry-run] [--scrub-residuals] [--reason <说明>]` · `/memory remove <id>` | 删除/隔离指定记忆并重建 memory Fragment；hard_delete 写 Tombstone、生成 deletion manifest 并尽力清理 exports/candidates/dream/backup 残留；`--dry-run` 返回级联/残留预测，`--mode quarantine` 可 restore，`--scrub-residuals` 同时 scrub session history/context checkpoints 中的精确命中 |
| `/memory reap [--dry-run] [--scope <scope>] [--allow-hard-delete --confirm-hard-delete]` | 执行生命周期 decay/archive/quarantine/delete/legal_hold 清理；hard delete 需显式确认 |
| `/memory revoke <id> [reason]` · `/memory restore <id>` | 撤回/恢复 Memory 读取；撤权后立即从检索与 Prompt 注入中排除 |
| `/memory pin\|unpin <id>` | 固定/取消固定记忆；固定项在搜索和 Prompt 注入中优先 |
| `/memory search <关键词> [--scope <scope>]` | 在有界作用域内按相关度搜索已审核记忆，不搜索待审核候选 |
| `/memory mode [off\|suggest\|auto]` | 查看或切换当前进程的 Auto Memory 模式 |
| `/memory review [pending\|accepted\|rejected\|superseded\|all]` | 按状态查看候选、触发来源、置信度、证据数与冲突 |
| `/memory review accept\|reject <id>` | 按候选语义类型接受；feedback/project 结构不完整时 fail-closed，或拒绝且永不自动写入 |
| `/memory migrate [user\|project\|session]` | 幂等迁移旧 JSONL：补全 schema、脱敏、去重、保留 pinned；仅在变更时备份 |
| `/memory dream [run\|review\|accept\|reject]` | 运行或审核 AutoDream 的去重、冲突、主题聚合与失效路径治理提案 |
| `/knowledge [list\|refresh\|search <query>]` | 查看版本化项目/组织 Knowledge 来源与索引统计，重新同步文件源，或检索有 ACL/时效过滤的 Evidence |
| `/compact` | 立即执行工具微压缩+Structured Compact v2（不等预算），完成后显示 generation、来源节省量、checkpoint 与实际边界 |
| `/compact preview [--auto]` | 预览工具微压缩与 compact 的 head/compact/keep 边界、高低水位、来源节省量、条数、预计 tokens 与待摘要消息；不改 history。`--auto` 仅在超预算时预览 |
| `/compact <focus>` | 强制 compact，并把自然语言重点写入交接摘要，例如保留 API 设计、失败测试和下一步 |
| `/sessions` · `/sessions search <关键词>` | 列出/搜索会话标题与用户输入 |
| `/resume <n\|latest\|path>` | 恢复会话并建立新分支（不覆盖源会话） |
| `/fork [--turn <n>] [名称]` | 从当前历史或第 n 轮结束点创建并切换独立会话分支（不恢复工作区） |
| `/rewind` · `/rewind list` | 列出当前进程内可回退的 turn |
| `/rewind <n>` | 回到第 n 轮开始前，联合恢复 history、compact 前完整现场、文件 checkpoint 与 plan/审批/权限状态 |
| `/rewind fork <n> [名称]` | 从第 n 轮结束后的 history + plan 分叉，工作区文件保持当前状态 |
| `/rename <名称>` | 为当前会话设置可搜索标题 |
| `/delete <n\|path> [--force]` | 二次确认后归档非活动会话到 `sessions/.archive` |
| `/session` | 当前会话文件、标题、父会话与模型元数据 |
| `/state` | 查看最近 StateCheckpointBundle 的 task/turn、context/compact checkpoint、history digest、Working Context sequence 与 RuntimeTaskState |
| `/export [路径]` | 导出 Markdown；`.json` 路径输出可重新 `/resume` 的 native 快照 |
| `/undo` · `/undo list` | 回滚上一轮文件改动 · 查看检查点栈 |
| `/agents` · `/agents list` | 子代理状态（定义、轮数、排队深度、feed 游标） |
| `/agents feed <id> [after] [--limit N]` | 按稳定 sequence 读取子代理实时事件增量 |
| `/agents pause <id>` · `/agents resume <id>` | 在 step 安全边界暂停/恢复，保留 Task 与上下文 |
| `/agents kill <id>` | 终止整个子代理（区别于 interrupt） |
| `/agents definitions` | 列出内置与用户/项目 Agent Definition、权限/模型策略与加载问题 |
| `/agents sidechains` · `/agents sidechain <id>` | 列出或读取持久化 sidechain JSONL |
| `/jobs` · `/jobs list` | 列出当前 manager/daemon 管理的后台 Shell 任务、PID、状态、exit code、sequence 与日志；启用 daemon 后包含跨重启 terminal 记录 |
| `/jobs output <id> [after] [--wait 秒]` | 按游标读取任务增量输出；wait 最多 30 秒 |
| `/jobs kill <id>` | 终止任务及其整个进程组 |
| `krelcode daemon start\|status\|stop\|restart` | 管理当前 workspace 的持久化 daemon；durable Job/Subagent 在 REPL 客户端退出后继续运行 |
| `krelcode jobs list\|start\|output\|kill` | 不进入 REPL 直接操作 daemon/durable Job；`start --command '<cmd>'`，`output <id> --after N --wait 秒` |
| `krelcode agents list\|spawn\|wait\|feed\|pause\|resume\|kill\|definitions\|sidechains` | 不进入 REPL 启动/控制/审计 daemon 子代理；`spawn --task '<task>' --definition <name>` |
| `/skills [关键词]` | 列出或搜索 Skill |
| `/skills reload` | 重读全部 Skill 目录并刷新 system prompt 索引 |
| `/skills show <name>` | 查看元数据、资源与完整 `SKILL.md` |
| `/statusline [要求]` | 启动内置 `statusline-setup` Agent；要求可描述希望展示的模型、分支、权限、上下文等字段 |
| `/skill <name> [参数]` | 用户主动加载并执行 Skill；参数替换 `$ARGUMENTS` |
| `/plugins [reload\|show\|verify\|deps\|install\|update\|enable\|disable\|remove\|registry\|trust ...]` | 插件生命周期、依赖图、签名验证与可信 registry |
| `/commands [show <name>]` | 查看命令的 source/trust、参数策略、工具 allowlist、reminder 声明与模板 Hash；不显示正文或用户参数 |
| `/extensions [kind] [source]` | 统一列出 Plugin/Tool/Skill/Agent/Command/Hook/MCP 的来源、scope、启停与冲突 |
| `/lsp` | 查看语言服务器配置、按需启动状态与加载问题（不启动未使用的服务器） |
| `/web` | 查看 WebFetch/WebSearch 网络边界、Browser 后端/会话上限/能力与搜索密钥环境变量是否就绪（不发起请求） |
| `/output-style [list\|show <name>\|reload\|off\|<name>]` | 查看、切换或重载声明式 Output Style |
| `/mcp` · `/mcp reload` | MCP 状态（含 Resource/Template/OAuth 统计）· 重读配置热重载 |
| `/mcp conformance [server]` | 输出 content-light 协议/传输/能力/反向请求/健壮性矩阵；不执行远端工具或读取 Resource |
| `/mcp auth <server>` | 对 HTTP MCP 服务器执行 authorization code + PKCE OAuth 授权并重连 |
| `/allow [add\|remove <程序名>]` | 旧版程序白名单兼容入口（持久化） |
| `/stop` | 中止运行中任务（历史自动修复） |
| `/reset` | 清空历史与当前 turn 时间线 |
| `/exit` | 退出（Ctrl-D 同） |

### Diff 审阅

当 `[ui].diff_review=true`（可选）时，REPL 对 `write_file` / `edit_file` 在真正写盘前生成并展示 unified diff。审批中可用
`y` 允许、`n` 拒绝、`q`/`Esc` 关闭；`j/k` 或上下键滚动，`PgUp/PgDn` 翻页，`[/]`
或左右键切换文件，`#` 切换行号。普通状态执行 `/diff` 审阅当前 Git 工作区，
`/diff staged` 只审阅暂存区，`/diff refresh` 重新采集。审阅内容会限制文件/hunk/字符
数量并统一脱敏；敏感文件、二进制和超大文件不会展示正文。只有“是”会继续执行写入。
该能力默认关闭；仅在带前台 approver 的 REPL 的 default 模式且 `[ui].diff_review=true` 时启用。headless、SDK、`--auto-approve` 或无前台审批时不会弹出。

### Custom / Plugin CommandSource

命令目录按 user → project → configured 顺序扫描，后扫描的项目/显式目录覆盖同名用户命令：

```text
~/.krelcode/commands/*.md
<workspace>/.krelcode/commands/*.md
<workspace>/.commands/*.md
[commands].paths                 # 相对路径基于 workspace
```

```markdown
---
name: review-api
description: Review API changes with project rules
argument-hint: <path>
allowed-tools: [read_file, grep, glob]
reminder-ids: [workflow:verification-gate]
---
Review $ARGUMENTS. Check compatibility and cite file:line.
```

- `name` 必须匹配 `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`，正文不能为空；frontmatter 缺失、
  路径逃逸/越界 symlink、大于 256 KB 或单个坏文件只记录 issue。
- `$ARGUMENTS` / `${ARGUMENTS}` 替换用户参数；没有占位符时参数追加到正文末尾。
- `reminder-ids`（也接受 `reminders`）声明本命令希望请求的 Reminder ID。只有当前
  Reminder Catalog 中已存在、未被预算裁掉的内部 reminder 才会进入 L12；未知 ID
  只记录 content-light exclusion。外部 Command/MCP 不能通过该字段注入任意策略正文。
- 每个 Prompt Command 由统一 `CommandTemplate` 绑定 source、trust、envelope、参数模式、
  `allowed-tools`、reminder 声明与 stable hash；Custom/Plugin/Skill 为 scoped
  instruction，MCP 固定为 untrusted evidence，工具 allowlist 只能继续收窄运行时能力。
  执行时以 `<custom_command>` envelope 进入正常 AgentLoop。
- `allowed-tools` 只能收窄当前工具集，仍需经过权限、Hook、审批与 Sandbox。
- 来源优先级：`builtin > custom > skill > plugin > MCP`。Plugin Markdown Command
  保留独立 `CommandSource.PLUGIN` 与 `/plugin__<plugin>__<command>` 名称。

Fragment 启停是**当前会话运行时状态**，不写入 TOML；重启后恢复默认全开。
稳定内置来源为按职责拆分的 `core:base*`（不可关闭的生产级 Base Prompt sections）
与 `workspace:rules`。模型 profile 以独立 `core:base:profile:<name>` Fragment 追加，
不能覆盖共享的安全与指令权威 section。Git/tree、
日期、Skill/Agent/MCP catalog 和 mode/token reminder 属于动态
`ContextAttachmentStore`，各有独立 revision，不参与 Fragment 启停。cacheable Fragment
会形成连续的稳定前缀；只有真正位于第一个动态 block 之前的稳定内容会报告为 cache boundary。

TUI 的 `Context` 面板展示当前请求 token 分布、stable/volatile、source/fragment/schema
数量、cache hash 是否变化、实际 Memory 命中、dropped 来源、Tool Microcompact 节省量与
compact generation/来源/水位/checkpoint。高频 panel redraw 只读 `SessionViewState` 和缓存
快照，不调用 Memory `list()` / `dashboard_snapshot()`，也不会重新扫描工作区文件；定向刷新
使用 `/context refresh`。操作与字段解释见 `docs/context-and-memory.md`。

规则层级为 `user (~/.krelcode/AGENTS.md) → project (根目录 AGENTS.md/KRELCODE.md) →
directory (当前轮目标路径的祖先目录规则)`。每个目录优先使用 `AGENTS.md`，其次
`KRELCODE.md`；子目录规则按需加载，非递归扫描。规则文件中的独立一行
`@相对路径` 会递归展开，代码围栏中的示例不会展开；导入仅允许当前作用域内普通
UTF-8 文件，并受深度、文件数、字符预算、循环/重复与敏感路径保护。

**权限快捷键**：`Shift-Tab` 按 `default → plan → read-only → auto-approve`
循环切换，状态栏实时显示当前模式；切换会同步更新当前 turn 的策略快照和下一轮
工具池。`/permissions mode` 也可在任务运行中切换。

**运行中（steering）**：`Enter`=插话（当前 turn 下一步看到，`[用户插话]` 前缀注入）；
`Alt+Enter`=排队为下一条独立消息，当前 turn 自然完成或中止后自动发送；
`Esc`/`Ctrl-C` 中止当前任务；`/stop` 中止；`/exit` 停止并退出。
空闲时 `Ctrl-C` 清空当前输入但**不退出**，`Ctrl-D` 或 `/exit` 退出。
审批请求由 REPL 前台通过异步 broker 接管；`y`/`n`/`a` 不会被写入用户问题历史。
**图片粘贴**：复制图片后按 `Ctrl+V` 即可作为附件随消息发送，无需输入 `@路径`、文件名或占位符；
支持 png/jpeg/webp/gif，单张 5MB、单条消息 4 张。macOS 的 `Cmd+V` 通常由终端
自身处理，不能把图片字节传给应用，图片粘贴请使用 `Ctrl+V`。
**消息语法**：`@路径` 可注入文本文件（8K/5 个预算）或附加图片；两种图片入口共用
单条消息 4 张的上限。
`!命令` 直接运行 Shell（不进入模型 history，但复用审批/Sandbox）；`#内容` 保存 project
记忆，`#user: 内容` / `#session: 内容` 分别写入用户级和会话级作用域；裸 `#` 打开
Memory 面板。`Ctrl-O` 聚焦面板，面板内用方向键切换/选择，Enter/Esc 返回。

## 3. TOML 配置

默认配置按低到高优先级深合并：

```text
~/.krelcode/config.toml
<workspace>/krelcode.toml
<workspace>/krelcode.local.toml
KRELCODE_MANAGED_CONFIG 或平台 managed 路径
```

字典递归合并；数组与标量由高层整体替换。`--config <path>` 是显式独占模式，只读取该文件，不与默认层合并。`krelcode.local.toml` 已在 `.gitignore` 中且被写保护。managed 配置损坏时 fail-closed；普通 user/project/local 层的解析错误会由 `doctor` 明确报告，并继续使用其余可信层。

```toml
default_provider = "openai"          # openai / anthropic / gemini / mock

[prompt]
profile = "auto"                     # auto / default / claude / deepseek / openai / gemini
release = "2026.12.31.1"             # 当前内置的不可变 Prompt Release
calibration_baselines = []           # live baseline 路径；用于模型 Profile 校准

[prompt.authoring]                   # 可选；默认不存在即关闭
enabled = true                       # 装配 prompt_authoring:contract L6/session Fragment

[providers.openai]
model = "gpt-4o-mini"                # 覆盖 KRELCODE_MODEL
base_url = "https://api.openai.com/v1"
api_key = "sk-..."                   # 不建议明文；优先 api_key_env
api_key_env = "OPENAI_API_KEY"
timeout = 120
prompt_cache = "auto"                # auto / on / off / implicit / explicit
generation = { temperature = 0.3 }   # 生成参数透传（三家通用）

[providers.anthropic]
model = "claude-sonnet-4-5"
api_key_env = "ANTHROPIC_API_KEY"
max_tokens = 4096
prompt_cache = "auto"                # 协商后使用自适应显式断点
cache_min_tokens = 1024              # 可选；Sonnet/Opus 默认 1024，Haiku 默认 2048
thinking_budget = 10000              # 扩展思考（≥1024；缺省不启用）

[providers.gemini]
model = "gemini-2.5-flash"
api_key_env = "GEMINI_API_KEY"       # GOOGLE_API_KEY 兜底
prompt_cache = "auto"                # 2.5+ 协商为 server-managed implicit cache

[agent_models]                       # 可选：内置逻辑模型档位覆盖
sonnet = "anthropic/claude-sonnet-4-5"
haiku = "anthropic/claude-haiku-4-5"
# opus = "anthropic/claude-opus-4-1"
# DeepSeek 示例：haiku = "openai/deepseek-flash"

[ui]
diff_review = false                 # 可选：REPL 的 write_file/edit_file 写前显示 unified diff 并审批
mouse = false                       # native 模式：原生复制/滚轮全交给终端
                                    # fullscreen 模式：接管鼠标（拖动=选中并自动复制，
                                    # Shift+拖动交还终端）；true 额外启用面板/工具行点击
mode = "native"                      # native（原生 scrollback）/ fullscreen（应用管理视口与剪贴板）
show_thinking = false                # 推理块默认折叠为一行；/thinking 或 Ctrl+T 展开
fullscreen_scrollbar = "auto"        # auto（内容超出才显示）| always | hidden
fullscreen_exit_output = "transcript"  # transcript（退出后回填会话）| resume-hint（只留一行 --resume 提示）

[runtime]
max_concurrency = 2                  # 本地 Runtime 并发槽
durability_profile = "balanced"      # strict（每次状态转换落盘）/ balanced（同序列合并）
                                     # / ephemeral（不落盘，进程崩溃丢任务）
                                     # 未显式配置时：一次性运行（-m/json/stream-json）
                                     # 默认 ephemeral，交互式 REPL 默认 balanced
# max_orchestration_concurrency = 0  # 全局编排上限（任务 + 子代理）；0 = 不限制
                                     # 配置后子代理会让路给正在运行的任务
max_queue_size = 100                 # 排队上限；0 表示只接受空闲槽任务
# default_timeout_seconds = 3600     # 未在 TaskBudget 中指定 deadline 时使用
retry_attempts = 1                    # 默认不重试
retry_backoff_seconds = 0             # 指数退避基数
retry_on_failure = false
retry_on_timeout = false
degradation_profile = "normal"      # 启动期基线：normal / reduced / minimal / manual（所有工具人工确认）
dynamic_degradation = true           # 运行期资源压力驱动 L2 功能降级 / L4 stale cache 动态升级
resource_pressure_ratio = 0.70       # 上下文/预算统一资源压力触发（低优先级/后台为 0.50）
resource_pressure_critical_ratio = 0.90  # 超过后进入 L2-L4 降级阶梯
stale_cache_fallback = false         # 允许 L4：资源压力升级时可动态开启只读 stale cache 回退
# progress_window = 8               # ProgressMonitor 观察窗口步数
# progress_repeated_error_threshold = 3   # 同签名错误重复 N 次判定停滞
# progress_no_fact_threshold = 4    # 连续 N 步无新事实判定无进展
# progress_stagnant_plan_threshold = 4    # 计划不变 N 步判定无进展
# progress_max_replans = 1          # 允许的 REPLAN 次数（缺省用 agent contract）

[gateway]
mode = "auto"                        # auto（CLI=local，daemon=service）| local | service | distributed
                                     # local 关闭无配置 MCP 边界并跳过无配额 Agent 包装

[gateway.quota]                       # 单用户进程级配额：LLM/MCP/Agent Gateway 共享
enabled = true                       # false 关闭限流/配额（保留其他预算与重试）
max_concurrent = 2                   # 全局并发中的同层预留上限
max_requests_per_minute = 120        # 单用户全局请求速率上限
max_tokens_per_minute = 400000       # 单用户全局 token 速率上限
max_cost_usd_per_task = 0            # 0 表示不限制单任务成本
window_seconds = 60                  # 滑动窗口秒数
provider_max_requests_per_minute = 60     # 每个 provider 独立请求速率上限（0 关闭）
provider_max_tokens_per_minute = 200000   # 每个 provider 独立 token 速率上限（0 关闭）
priority_reserve_ratio = 0.2         # 为高优先级保留的并发/请求/token 配额比例；0 关闭
agent_max_concurrent = 8             # 每个 agent definition 的并发上限（0 不限）
agent_max_tokens_per_task = 0        # 每个 agent definition 单任务 token 预算（0 继承）
agent_max_cost_usd_per_task = 0      # 每个 agent definition 单任务成本预算（0 继承）

# [gateway.quota.agents.reviewer] # 可选：按 agent definition 覆盖默认额度
# max_concurrent = 1
# max_tokens_per_task = 50000
# max_cost_usd_per_task = 0.5

adaptive_concurrency_enabled = true     # 按 provider 观测 429/超时/RTT 自适应并发
adaptive_min_concurrency = 1
adaptive_initial_concurrency = 2
adaptive_max_concurrency = 8
adaptive_increase_after_successes = 3   # 连续成功 N 次后 AIMD +1
adaptive_decrease_factor = 0.5          # 429/超时/瞬态错误后并发乘性下降

[environment]
strict_contract = true               # Contract 能力不满足时 fail-closed
template = "local"                   # local | shell | code | aio
# project_id = "payment-service"     # 项目级 Workspace 作用域
# workspace_id = "workspace-..."     # 显式复用同一持久 Workspace
# retention = "project"               # project | session | task
# restore_required_files = ["inputs/requirements.csv"]
pool_max_idle_per_contract = 2       # 每个 Contract 最多保留的空闲 Environment
pool_idle_ttl_seconds = 300          # 空闲 Environment 的复用 TTL
reaper_interval_seconds = 30         # 后台回收空闲 Environment 的检查间隔
reuse_allow_medium = true            # medium 风险在 cleanup 证据完整时可复用
reuse_allow_high = false             # high 风险默认不复用
reuse_allow_sensitive_data = false   # restricted/secret 数据环境默认不复用
reuse_allow_network = false          # 启用网络的环境默认不复用
reuse_allow_secrets = false          # 持有 Secret 的环境默认不复用
reuse_require_cleanup_evidence_for_medium = true
#
# [[environment.workspace_mounts]]
# mount_id = "project-data"
# source = "/srv/project-data"
# target = "inputs/project"
# mode = "ro"
# strategy = "copy"
# owner_principal_id = "user-1"
#
# [environment.dependency_snapshot]
# snapshot_id = "deps-v1"
# image_digest = "sha256:..."
# package_manager = "uv"
# lockfile_refs = ["uv.lock"]
# validation_commands = ["uv run pytest -q"]

`strict_contract=true` 时，Environment 的挂载、网络、Secret、GPU、资源上限和
池化能力必须由后端明确声明；缺项会在创建前失败。任务结束时先转存
`inputs/`、`scripts/`、`logs/`、`artifacts/`、`evidence/` 与
`workspace.manifest.json`，再关闭 Browser/LSP 等环境级资源；只有 Manifest
验证和转存成功后才按 Cleanup Policy 销毁环境。生命周期同时写入
`.krelcode/environments/lifecycle.jsonl` 并投影为 Agent 事件。

`template="local"` 保留普通编码任务的用户工作区。`shell` 增加代码执行能力声明；
`code` 与 `aio` 会创建隔离任务工作区，`aio` 还要求 Browser 能力可用。Code/AIO
模板创建 `inputs/ scratch/ state/ scripts/ artifacts/ evidence/ logs/`，Manifest
变化或出现未登记文件时阻止 Cleanup。

[sandbox]
backend = "auto"                     # auto/static/seatbelt/bubblewrap/container
                                     # auto 探测失败降级 static；显式 static 无 OS 级隔离
                                     # （仅静态命令审计，见 krelcode doctor 的 WARN）
network = false                      # 默认禁止子进程联网；CLI --sandbox-network 可开启
user_install = false                 # 允许用户级全局安装（~/.local/bin 等）
install_network = false              # 仅安装类命令可绕过 network=false
user_install_paths = [".hermes"]     # 可选的额外用户安装目录，必须位于 HOME 下
# allowed_domains = ["docs.example.com"]  # 仅命令文本级 best-effort 检查：只在命令行
                                     # 文本里匹配 URL 主机名，不阻止解释器/脚本内发起的
                                     # 网络；需要强边界请用 network=false 或后端断网
# container_image = "python:3.12-slim"
require_os_isolation = false         # true 时 auto 降级到 static 直接启动失败

[sandbox.resources]                   # 默认已在生产 composition 中启用
cpu_seconds = 3600
memory_mb = 4096
storage_mb = 10240                   # .krelcode/sandbox 临时目录配额 + 容器 /tmp tmpfs
# max_file_mb = 10240                # 单文件写入上限（RLIMIT_FSIZE / 容器 fsize）；
                                     # 缺省回退 storage_mb；工作区总写入量不限额
process_limit = 512                  # RLIMIT_NPROC / 容器 pids-limit

[daemon]                             # 持久化后台 Job / 子代理
enabled = "auto"                     # off / auto / on；默认不存在时 off
idle_timeout = 1800                  # 无运行中任务时的退出秒数；0 常驻

[channel.feishu]                     # krelcode channel feishu serve
app_id = "cli_xxx"
app_secret = "优先使用 KRELCODE_FEISHU_APP_SECRET"
verification_token = "可放配置，也可使用 KRELCODE_FEISHU_VERIFICATION_TOKEN"
encrypt_key = "可放配置，也可使用 KRELCODE_FEISHU_ENCRYPT_KEY"
host = "127.0.0.1"                   # 对外部署通常由反向代理转发到这里
port = 8787
path = "/channels/feishu/events"
allowed_user_ids = ["ou_xxx"]        # 至少配置 user/chat allowlist 之一
# allowed_chat_ids = ["oc_xxx"]
# allow_all_users = false            # 仅隔离测试环境可显式开启
# require_signature = true           # encrypt_key 非空时自动启用
# state_path = ".krelcode/channel/feishu-gateway-state.json"
# poll_interval_seconds = 0.5
# batch_size = 500
# retry_delays = [1, 2, 5, 10, 30]

[channel.agui]                       # krelcode channel agui serve
host = "127.0.0.1"
port = 8788
path = "/agui"
# access_token = "优先使用 KRELCODE_AGUI_TOKEN"
max_body_bytes = 2097152
poll_interval_seconds = 0.25
batch_size = 500
snapshot_threshold_events = 200     # backlog 达到阈值时走 Snapshot-first
text_interval_seconds = 0.05        # 高频 Token 合并窗口
progress_interval_seconds = 0.5     # 业务进度合并窗口
tool_interval_seconds = 1.0         # Tool 日志合并窗口
usage_interval_seconds = 5.0        # Usage 采样窗口
default_viewer_roles = ["owner"]
default_detail_level = "business"
allow_client_requested_roles = false # 生产环境不要让客户端自报 operator/debug
# [channel.agui.viewer_role_map]
# user-1 = ["operator"]
# user-2 = ["approver"]
# [channel.agui.viewer_detail_map]
# user-1 = "debug"
# bindings_path = ".krelcode/channel/bindings.json"
# include_debug = false

[telemetry]                          # 默认关闭；此处 mode 不授予 consent
# mode = "local"                     # 仅保留供说明；项目配置不能开启遥测
endpoint = "https://telemetry.example.com/v1/events"  # enable remote 时使用；必须 HTTPS
sample_rate = 1.0                    # 会话级采样率 0..1
flush_interval = 60.0                # remote 后台批量上传间隔秒数
request_timeout = 10.0
batch_size = 50
max_events = 10000                   # 本地队列上限
max_bytes = 10000000
retention_days = 30

[permissions]
mode = "default"                     # default / read-only / auto-approve / plan

# 个人版本地策略（单一本地用户）。
[personal]
enabled = true
policy_version = "2026.11.1"
max_permission_mode = "read-only"    # default / read-only / plan / auto-approve
allow_auto_approve = false           # false 时 --auto-approve 直接拒绝
allow_no_sandbox = false             # false 时 --no-sandbox 直接拒绝
allow_telemetry = false              # false 时 /telemetry 与 CLI 均不能开启遥测
disable_plugins = false
require_agent_identity = false       # 本地 Agent identity 注册表中必须存在且有效
require_approval_for_untrusted_external_actions = true
require_approval_for_untrusted_process_or_write = false
deny_untrusted_external_actions = false # true 时不可信上下文不能直接触发外部副作用
allowed_providers = ["openai", "anthropic"] # 空数组表示不限制
disabled_tools = ["run_command", "job_start"]
# allowed_tools = ["read_file", "grep", "tool_search"] # 非空时只能使用清单内工具
# denied_paths = ["secrets/**", "*.pem"]
# denied_commands = ["curl *", "wget *"]

# Tool description/schema/implementation fingerprints are baselined under
# .krelcode/security/tool-definitions.json. A changed external Tool or MCP
# definition requires the normal approval flow before its next execution.
# Local Agent identities are managed under
# .krelcode/agent-identities.json when require_agent_identity=true.

[personal.audit]
enabled = true
required = true                      # 写入失败则 fail-closed
path = "/var/log/krelcode/audit.jsonl"
mode = "hash-chain"                  # off / hash-chain / hmac
# hmac_key_env = "KRELCODE_AUDIT_HMAC_KEY"
content_profile = "strict"           # local-debug / local-default / strict / custom

[personal.audit.content_capture]
capture_prompt = false
capture_model_output = false
capture_tool_arguments = false
capture_tool_results = false
capture_memory = false
capture_paths = false

[memory]                             # Auto Memory（typed Feedback/Project 必须有 Why/How）
mode = "suggest"                     # off / suggest / auto；默认只入队，不自动写
suggest_threshold = 0.55             # 候选入队阈值
auto_threshold = 0.80                # auto 模式晋级阈值；冲突候选永不自动晋级
dream_mode = "suggest"               # off / suggest；空闲后生成治理提案
dream_idle_seconds = 30              # turn 完成后等待多久运行 AutoDream / Lifecycle Reaper
lifecycle_reap_enabled = true        # 空闲后自动执行 Memory retention decay/archive/quarantine（不自动 hard delete）
ttl_days = 30                        # 未验证记忆 TTL；超过后自动降权并退出自动主注入
ttl_downweight_factor = 0.25         # TTL 过期记忆在检索/reranker 中的降权系数（0..1）
health_audit_enabled = true          # 启动/空闲/定时执行 memory health + integrity 全量审计
health_audit_interval_seconds = 60   # 定时健康审计间隔（秒）
scrub_residuals_on_delete = false    # hard delete 时是否默认 scrub session/context 中的残留命中（也可 --scrub-residuals）

[knowledge]                          # 版本化组织/项目知识，独立于 Memory
enabled = true
# embedding_model = "text-embedding-3-small" # 可选；启用 semantic hybrid recall
# embedding_base_url = "https://api.openai.com/v1"
# embedding_api_key_env = "OPENAI_API_KEY"
# embedding_batch_size = 64
# embedding_timeout = 30
# rrf_rank_constant = 60

### Observability / 消融实验 CLI

```bash
krelcode --observability                    # 显式开启本轮本地事件记录
krelcode --no-observability                 # 显式关闭本轮事件记录
krelcode --experiment-profile ./profile.json # 启动时校验并冻结实验 profile
krelcode --webui                           # 强制随当前 CLI 启动 Web UI
krelcode --no-webui                        # 关闭随 CLI 自动启动的 Web UI
# 命令输出（/status、/context、/tools …）只做临时显示：
#   fullscreen → 可滚动的 overlay，Esc 关闭；不写进会话记录
#   native     → 输入区上方面板，最多 12 行；下一次提交输入时清除
# 推理块：默认折叠为一行，避免长思考挤占回答页面；Ctrl+T / 点击 / /thinking 展开
# 全屏页快捷键（对齐 pi 的 tui.altScreen.*）
krelcode --ui fullscreen                   # 显式选择全屏（默认）
krelcode --ui native                       # 退出全屏，交回终端 scrollback
krelcode --tui-mouse                       # 额外启用面板/工具行点击
krelcode --no-tui-mouse                    # 关闭点击交互（拖选复制仍然可用）

# 全屏页按键（transcript 区）：
#   Ctrl+F            转写区搜索（Enter 下一个 · Shift+Enter 上一个 · Esc 关闭）
#   Ctrl+T            折叠/展开推理块（默认折叠，展开后内容暗色缩进）
#   Ctrl+Shift+↑/↓    跳到上一条/下一条用户提示
#   PageUp/PageDown   按页滚动   Home/End  顶部/底部（跟随新输出）
#   拖动选择          选中即复制（Shift+拖动交还终端原生选择）
#   双击 / 三击       选词 / 选行；拖到视口上下边缘时 50ms 自动滚动
#   OSC 8 链接        仅在确认支持该协议的终端启用；否则显示“文本 (URL)”
#   内联图片          支持 Kitty Graphics / iTerm2；未知终端显示可读图片占位
```

[observability]                     # 独立 Web UI 的共享事件底座
enabled = true                       # 写入 .krelcode/observability/；--no-observability 可关闭
queue_size = 4096                    # 有界异步队列；满时丢弃并形成 sequence gap
max_string_chars = 4000              # 单字段正文预览上限，写入前仍统一脱敏
max_collection_items = 100
content_profile = "local-debug"      # local-debug / local-default / strict / custom
include_text_previews = true         # 兼容旧配置；false 会关闭全部正文类别
sample_rate = 1.0                    # 普通 Trace 确定性采样率
debug_sample_rate = 0.0              # Thinking/Tool Delta/Context 调试事件采样率
tail_buffer_events = 128             # 非采样 Trace 的尾部缓冲
long_tail_sequence_threshold = 200   # 达到该 sequence 的成功长任务强制保留
keep_high_risk = true                # 高风险、错误、审批、Artifact 触发 Tail Retention
# experiment_profile = "~/.krelcode/experiments/active.json"
# false 可禁用默认 active-experiment.json 的自动读取

[observability.content_capture]
capture_prompt = true
capture_model_output = true
capture_tool_arguments = true
capture_tool_results = true
capture_memory = true
capture_paths = true
# local-default 和 strict profile 默认关闭以上正文类别；
# custom profile 默认关闭，再按字段显式开启。

[observability.otel]                # 可选 OpenTelemetry OTLP/HTTP 导出（默认关闭）
enabled = false                      # true 需要可选依赖: pip install "krelcode[otel]"
# endpoint = "http://127.0.0.1:4318" # 也支持 OTEL_EXPORTER_OTLP_ENDPOINT；会追加 /v1/traces 与 /v1/metrics
service_name = "krelcode"            # 也支持 OTEL_SERVICE_NAME
export_traces = true
export_metrics = true
timeout_seconds = 10
# headers = {}                       # key/value；认证头建议用 OTEL_EXPORTER_OTLP_HEADERS，
#                                    # 避免凭据写入配置文件（headers 优先于环境变量）
# LangFuse 等后端可通过 OTLP endpoint + headers 接入；见 docs/agent-observability.md §10

[observability.slo]                 # Web UI / Production Outcome SLO
min_samples = 20
min_success_rate = 0.80
min_user_acceptance_rate = 0.70
max_rework_rate = 0.20
max_error_rate = 0.10
max_p95_latency_ms = 120000
max_average_cost_usd = 5.0
background_enabled = false          # true 启动后台 SLO evaluator（daemon 线程）
background_interval_seconds = 60
history_enabled = true              # .krelcode/observability/slo-history.jsonl
max_history_entries = 5000
track_min_severity = "warning"      # 进入 alert state 的最低级别
notify_min_severity = "error"       # 首次通知/升级的最低级别
max_escalations = 3                 # 未恢复告警最多升级次数
escalation_interval_seconds = 3600
notify_on_resolve = true
incident_mode_on_critical = "degraded"  # 空字符串关闭自动 L5 事件降级
auto_rollback_on_critical = true    # 规则 scope/batch 命中时触发 release control rollback
admitted_only = false               # true 时只统计 ACCEPTED Outcome
error_budget_metric = "success_rate"  # success_rate/user_acceptance_rate/rework_rate/error_rate
error_budget_window_seconds = 2592000
# 默认多窗口多燃尽率：fast 5m/1h >= 14.4 critical；slow 30m/6h >= 6.0 warning
# burn_rate_windows = [{name="fast", short_window_seconds=300,
#   long_window_seconds=3600, burn_rate=14.4, severity="critical"}]
#
# 按 service / endpoint / cohort / release_stage / batch / task_family / model /
# provider / agent_id / agent_role 等 scope 定义独立 SLO：
# [[observability.slo.rules]]
# rule_id = "checkout"
# service = "checkout"
# endpoint = "POST /pay"
# task_family = "coding"
# provider = "openai"
# agent_id = "agent-1"
# agent_role = "reviewer"
# min_success_rate = 0.99
# error_budget_metric = "error_rate"
# max_error_rate = 0.01
# [[observability.slo.rules.burn_rate_windows]]
# name = "fast"; short_window_seconds = 300; long_window_seconds = 3600
# burn_rate = 14.4; severity = "critical"
#
# Token 消耗追踪与预算告警（按 task / agent / 时间窗口）：
[observability.token_budget]
enabled = true                       # false 仅统计、不产生预算/速率告警
warning_ratio = 0.80                 # 达到预算该比例触发 warning
critical_ratio = 0.95                # 达到预算该比例触发 critical
task_budget_tokens = 0               # 单任务累计 token 预算；0 不限
agent_budget_tokens = 0              # 单 agent 累计 token 预算；0 不限
window_budget_tokens = 0             # 未单独配置 budget_tokens 的窗口使用该默认值；0 不限
rate_spike_multiplier = 3.0          # 近 rate_window 速率超过基线速率该倍数触发告警
rate_spike_min_tokens = 1000         # 速率告警最小 token 样本
rate_window_seconds = 60             # 当前速率窗口
baseline_window_seconds = 3600       # 基线速率窗口（紧邻当前窗口之前）
# 自定义窗口（也可使用 [[observability.token_budget.windows]] 表）：
# windows = [
#   { name = "1m", seconds = 60, budget_tokens = 0 },
#   { name = "5m", seconds = 300, budget_tokens = 0 },
#   { name = "1h", seconds = 3600, budget_tokens = 0 },
#   { name = "24h", seconds = 86400, budget_tokens = 0 },
# ]
# Web UI 通过 GET /api/v1/token-budget 展示总量、窗口、task/agent 排行与告警。

# 告警通知/升级路由（默认 local 写入 slo-notifications.jsonl；webhook 用标准库 POST）：
# [[observability.slo.routes]]
# route_id = "pager"
# min_severity = "critical"
# rule_ids = ["checkout"]
# target = "webhook"
# url = "https://example.invalid/slo"
# timeout_seconds = 5

[judge]                              # 可选 LLM-as-a-Judge 诊断层；默认关闭，不进入 turn 主循环
enabled = false                      # 显式 opt-in 后才允许 Web UI/API 运行 Judge
provider = "rubric"                  # rubric / strict-rubric；也可在代码中注入自定义 provider
prompt_version = "judge-v1"          # 与 source_digest/provider 一起绑定缓存键与审计记录
max_calls_per_run = 5                # 单 run 预算；硬上限 100（超限截断并记录 clamped）
cache_ttl_seconds = 3600
timeout_seconds = 5.0                # 并行多 Judge 超时降级预算

[confidence_gate]                    # 语义步骤低置信度门控（默认启用；不作用于安全控制节点）
enabled = true
require_calibrated = false           # true 时未校准置信度按保守路径处理
fail_closed_unknown = true           # 缺失/未知 score 默认阻断
max_fallbacks = 1                    # 单 turn 有界回退次数（0..5）
irreversible_threshold = 0.95        # 不可逆操作（PROCESS/EXTERNAL_STATE/NETWORK、无补偿）阈值覆盖

# 只允许语义节点；控制节点（approval/sandbox/egress/side_effect/acceptance 等）配置会被拒绝
[confidence_gate.thresholds]
task_classification = 0.70
context_selection = 0.65
model_response = 0.75
plan = 0.75
tool_selection = 0.80
tool_arguments = 0.85
memory_candidate = 0.70

[webui]                              # 与当前 CLI 生命周期同步的本地 Web 前端
enabled = "auto"                     # auto / true / false；auto 仅在交互式 REPL 启动
host = "127.0.0.1"                   # 只允许 loopback
port = 8765
port_scan = 10                       # 8765 被占用时向后尝试的端口数
open_browser = false                 # true 时启动 CLI 后自动打开浏览器
failure_bundle_keys = []             # 失败快照额外放行的 payload 字段（如 output/stdout）；
                                     # 凭据类字段（api_key/token/cookie/…）始终拒绝

[features]
enabled = []                         # 启用的功能开关名；工具池可按开关过滤

[tools]
# profile 只决定“预加载（直接进模型 schema）”的工具集合；其余已注册工具仍可
# 被 tool_search 发现并加载，可执行边界不因 profile 而变宽或变窄。
# standard 预加载 8 个：CORE_TOOLS（read_file / write_file / edit_file /
#   run_command / grep / ask_user / update_plan / tool_search）。memory_search 在
#   memory-assets 包，load_skill / skill 在 skills 包，glob / repo_map / find_refs /
#   check_syntax 在 code-intelligence 包，均由 tool_search 按需发现。
profile = "standard"                  # full / standard / delegation / research / data / ops / minimal
packs = []                           # 额外能力包：code-intelligence / memory-assets / delegation /
                                     # skills / web-browser / notebook / database / jobs
include = []                         # 显式加入不在 profile/pack 中的工具名
exclude = []                         # 从 profile/pack 结果中排除工具名
allowlist = []                       # 团队硬允许列表（glob）；非空时移除其它 catalog 工具
denylist = []                        # 团队硬拒绝列表（glob）；优先级最高
disabled = []                        # 本轮工具池永久排除的工具名

[skills]
enabled = true                       # false 等价 --no-skills
paths = ["./shared-skills", "/opt/shared-skills"]  # 额外目录，可相对工作区

[plugins]                            # 轻量目录插件（本地可信代码）
enabled = true                       # false 等价 --no-plugins
paths = ["./shared-plugins", "/opt/shared-plugins"] # 额外目录，可相对工作区
trust_store = "~/.krelcode/plugin-trust.json"

[plugins.trust]
mode = "prefer"                      # off / prefer / signed / strict
allow_local_unsigned = true          # signed 模式允许本地开发插件
require_signature_for_install = false
enforce_dependencies = true

[commands]                           # 自定义 Markdown slash command
paths = ["./shared-commands", "/opt/shared-commands"]

[context]                            # Context v3（legacy 仅保留一个版本用于回退）
engine = "v3"                        # v3（默认）| legacy（兼容 v2）
max_tokens = 6000                    # rules + git + tree 的统一 token 预算
background_compact = true            # 空闲 turn 边界后台预压缩
background_compact_ratio = 0.72      # 达到 high watermark 的 72% 后调度（后台失败发出 ContextWarning）
pressure_trigger_ratio = 0.70        # active turn 每次模型请求前主动评估上下文压力阈值
recent_window_messages = 10          # compact 始终保护的最近消息数
recent_window_tokens = 4000          # compact 始终保护的最近 token 预算
compact_summary_model = ""           # 压缩摘要专用模型（空 = 用主模型）
#   · 只换 model，provider 沿用主 provider；写 "<provider>/<model>" 可跨 provider
#   · 必须显式配置：系统不自动猜"更便宜"的档位
#   · 构造/调用失败会回退主模型，且回退在事件与 /context 面板里可见
#   · 摘要输入预算按该模型窗口收紧（min(24000, window/4)）
# token 估算口径（不可配置，仅说明）：
#   文本 4 字符/token（CJK 1 字/token）；图片按保守上界计价（1k~1.6k/图，
#   未知格式固定 1.6k，长边按 1568 缩放置价）；tool_blocks 按文本等价计价。
#   摘要输入超限时走分块 map→reduce（最多 8 块），不再丢最旧消息。
include_rules = true                 # ~/.krelcode/AGENTS.md + 项目根规则
include_git = true                   # 分支与 porcelain 状态
include_tree = false                 # 可选：注入剪枝后的目录树（默认关闭，让模型按需探查）
tree_max_depth = 3
tree_max_entries = 150
rules_max_chars = 8000               # 入口 + @import 展开后的统一字符预算
include_directory_rules = true       # 按当前轮目标路径加载祖先目录规则
rules_imports = true                 # 展开独立行 @相对路径
rules_import_max_depth = 5
rules_import_max_files = 32

[lsp]                                # 语言服务器（默认关闭，按扩展名懒启动）
enabled = false
startup_timeout_ms = 10000
request_timeout_ms = 5000

[lsp.servers.python]
command = "pyright-langserver"
args = ["--stdio"]
extensions = [".py"]
language_id = "python"

[output_styles]                      # 内置人格 + Markdown 只读指令；项目同名覆盖用户
enabled = true
active = ""                          # 空/default=默认；可选 explanatory、learning 或自定义名称
paths = ["./output-styles"]          # 追加 configured 样式文件或目录

[status_line]                        # 仅模板变量，不执行 shell
enabled = true
# 可用变量：{status} {cwd} {branch} {provider} {model} {provider_model}
#           {context} {tokens} {permission} {session} {thinking}
# {cwd} 在 home 下显示为 ~/…，并始终带分支形状：~/Code/x(main)；
#       非 git 目录显示 ~/Code/x(无仓库)，detached HEAD 显示 (detached)。
# 左块（template）按顺序展示；右块（right_template）右对齐到状态行末尾，
# 形状对齐 pi 的页脚：provider/model ● 推理 <强度>。
# {thinking} 的值来自 provider 配置：
#   [providers.openai].generation = { reasoning_effort = "high" }  → 推理 高
#   [providers.anthropic].thinking_budget = 8192                   → 推理 8.2k tok
#   都未配置时显示 推理 默认（不再只显示"推理"两个字）。
# 旧配置若在 template 里写了 {provider_model}，右块会自动留空（避免重复）。
# 宽度：终端够宽时右块贴右边缘（中间空格填充）；窄终端按
#   完整右块 → 丢 {thinking} → 截断模型名 → 整体截断
# 降级，整行永远不超过终端宽度（否则 dock 会把右块整段切掉）。
template = "{status} · {cwd} · {context} · {permission}"
right_template = "{provider_model} ● {thinking}"
max_length = 0                       # 整行硬上限（列）；0 = 只受终端宽度约束
                                     # >0 时右对齐也在这个预算内完成

[web]                                # WebFetch 安全网络边界
enabled = true
timeout = 15
max_bytes = 2097152
max_redirects = 5
max_chars = 20000
allowed_ports = [80, 443]

[web_search]                         # SearchBackend；密钥只从环境变量读取
enabled = true
provider = "brave"                   # brave | deepseek（DeepSeek Search API: POST /v1/tools/search）
api_key_env = "BRAVE_SEARCH_API_KEY" # deepseek 默认 DEEPSEEK_API_KEY；若未设置会复用 providers 中 DeepSeek api_key
endpoint = "https://api.search.brave.com/res/v1/web/search"
                                     # deepseek 默认 https://api.deepseek.com/v1/tools/search
max_results = 5

[browser]                            # 有界浏览器会话；默认 static 只读快照
enabled = true
backend = "static"                   # static | auto | playwright
max_bytes = 2097152
timeout = 20
max_text_chars = 30000
max_sessions = 4
session_ttl = 600
screenshot_max_bytes = 5242880
download_max_bytes = 20971520       # browser_download 单文件上限
upload_max_bytes = 20971520         # browser_upload 单文件上限
allowed_ports = [80, 443]
allow_private = false

[notebook]                           # nbformat 4 inspect/edit/create；不启动 kernel
enabled = true
max_file_bytes = 5000000
max_cells = 500
max_cell_chars = 50000

[database]                           # 只静态检查迁移文件；不连接数据库
enabled = true
max_files = 300
max_file_bytes = 1000000
max_output_chars = 40000

> `[browser].backend = "static"` 不需要额外依赖，只提供 `browser_open` /
> `browser_snapshot` / `browser_close` 的只读页面快照。交互式
> click/fill/screenshot/download/upload 必须显式选择 `playwright` 并安装
> `playwright` 与 Chromium；模型不能传入 JavaScript、Cookie、Storage、Header 或
> file/data URL，下载文件按不可信输入处理，所有动作仍走审批与工作区路径边界。
>
> Notebook 原始 cell outputs 默认不进入模型输出；数据库迁移工具不会读取 `.env` 等
> 凭据文件，也不会连接数据库。Migration apply/rollback 必须使用框架原生命令并通过
> `run_command`、Sandbox 和审批执行。

[mcp_servers.fetch]                  # stdio 传输
command = "uvx"
args = ["mcp-server-fetch"]
env = { KEY = "value" }
timeout = 30
lifecycle = "global"                 # global | task

# 任务级 stdio MCP：由当前 Environment 启动，使用任务工作区和 Sandbox
[mcp_servers.code_scan]
command = "python"
args = ["-m", "security_scanner"]
lifecycle = "task"
environment = "code"                 # code | aio，空字符串表示匹配任意任务 Environment

[mcp_servers.code_scan.runtime]
idle_ttl_seconds = 300
max_instances = 1
required_features = ["code_execution"]
workspace_access = "read_write"      # 当前 read_only 会 fail-closed
allowed_read_roots = []

`lifecycle="task"` 的 stdio MCP Server 只在匹配的 Code/AIO Environment 启动。
它的 cwd 和 roots 指向当前任务工作区，命令经过 Sandbox；Environment Cleanup
会关闭进程并注销对应工具。`global` 仍适合轻量共享服务。

[mcp_servers.remote]                 # HTTP 传输
url = "http://localhost:3000/mcp"    # 默认 streamable-http（2025-06-18）
transport = "sse"                    # 显式回退旧 HTTP+SSE（2024-11-05）
headers = { Authorization = "Bearer ${MCP_TOKEN}" }

[mcp_servers.remote.oauth]           # 可选；静态/刷新/客户端凭据/交互授权
access_token = "${MCP_ACCESS_TOKEN}" # 可选；也可由 /mcp auth 写入缓存
refresh_token = "${MCP_REFRESH_TOKEN}"
token_url = "https://auth.example.com/token"
authorization_url = "https://auth.example.com/authorize"
client_id = "krelcode"
client_secret = "${MCP_CLIENT_SECRET}"
scopes = ["mcp.read"]
resource = "https://mcp.example.com/mcp"
redirect_port = 8765
# grant_type = "client_credentials"  # 机器到机器时可显式选择
# token_endpoint_auth_method = "client_secret_basic" # 或 client_secret_post
# resource_metadata_url / authorization_server / registration_url / redirect_uri

[[hooks]]
on = "file_edited"                   # 触发器见下文
command = "ruff format {path}"       # 模板变量自动 shell-quote
tools = ["write_file", "edit_*"]     # 可选 glob；只影响工具型触发器
timeout = 30
enabled = true
```

`engine = "v3"` 是默认装配路径：所有非 system 来源都带 `trust/origin`，Memory、
Working Context 与 Hook runtime context 只作为 data-not-instructions 注入；高置信度
“只解释指定文件”会过滤 git/tree 等无关 workspace 来源。缺少该键时仍使用 v3；
`engine = "legacy"`（兼容别名 `v2`）仅用于一个发布周期的故障回退，未知值会安全回落
到 v3。`/context`、`/context plan` 与 stream-json 的 `context_engine` 字段可确认当前
请求实际使用的引擎。

配置优先级：**显式 CLI 旗标 > TOML > 环境变量 > 内置默认**。
未知键进 `extra` 透传（如 anthropic 的 thinking_budget）。

`prompt_cache` 是“用户偏好”，不是直接写死 provider wire 的开关。Krelcode 先读取当前
Provider/model 的 `CacheCapabilities`，再协商出实际 `effective_mode`：

- `auto` / `on`：选择该 Provider 支持的最强缓存模式；Anthropic 为 `explicit`，
  OpenAI-compatible/DeepSeek 与 Gemini 2.5+ 为 server-managed `implicit`；
- `off` / `false`：不生成显式缓存控制，也不把缓存段计入本端观测；服务端自身的隐式
  前缀缓存无法通过普通 OpenAI-compatible API 强制关闭；
- `explicit`：显式 `cache_control` 不受支持时可降级为 `implicit`，并记录
  `cache_negotiation_reason=explicit_unsupported_fell_back_to_implicit`；
- `implicit`：只接受 server-managed 缓存，不会意外给 Anthropic 增加显式断点。

Anthropic 的 explicit 缓存使用 `adaptive-prefix-v1` planner，而不是固定写死三个断点。
Planner 在最终 wire 顺序中按 tools → stable system → messages 计算候选前缀，优先选择最新
system 与 tools 稳定锚点、当前消息 frontier，再用剩余槽位选择历史中段 checkpoint；始终
遵守 Provider 的 `max_breakpoints`。默认最小缓存前缀为 Sonnet/Opus 1024 tokens、
Haiku 2048 tokens；`cache_min_tokens` 可覆盖该值，设为 `0` 可用于离线测试或确知模型
支持更短前缀的兼容端点。单个候选的累计前缀低于阈值时不会写入该候选的 `cache_control`，
并记录 fail-closed reason。

兼容旧配置：布尔值 `true` / `false` 分别等价于 `on` / `off`。非法值会在启动时以
`ConfigError` 失败。实际 requested/effective mode、协商原因、fallback、支持模式、断点
数量/位置/hash、跳过原因和最小 token 阈值可通过 `/context` 与 `/context cache` 查看，
均由真实 `PreparedLLMRequest` 派生，不包含 Prompt、工具正文、headers 或 API key。

`[prompt].profile = "auto"` 先按模型名做最长模式匹配（例如 `deepseek-*`、
`claude-*`、`gpt-*`、`gemini-*`），再按 Provider family 匹配，最后回退到
`default`。显式指定 profile 会覆盖自动识别；未知名称启动时直接报配置错误。
profile 只追加模型适配指导，不替换、关闭或削弱 `core:base:safety` 等共享
required section。`/model` 热切换在 `auto` 模式会重新解析 profile、原子替换
`core:base*` 并刷新 stable hash；显式 profile 保持不变。子代理按自身实际
provider/model 解析同一套 profile。

`[prompt].release` 只能选择当前代码内置的不可变 Release；未知值启动失败。Release
hash 由全部 Base section hash、Profile pattern 和 Profile section hash 归一化生成，
不保存 Prompt 正文。`calibration_baselines` 接受一个字符串或字符串数组，路径相对
workspace 解析；文件必须是 `--save-baseline` 生成的 schema v2 live baseline。

运行时按 provider/model 匹配 calibration scope；精确 provider/model 优先，其次是最长
provider/model pattern。匹配记录还必须与当前 Release、Profile hash、Parity contract
和冻结 behavior suite 一致。没有证据时状态为 `uncalibrated`；Release/contract/suite
漂移时状态为 `stale`。这两种状态都可正常对话，但 `/context why` 会明确展示，且
`--gate` 不会接受旧现场。Calibration 只是 Benchmark 证据，不会作为额外 System
Instruction 注入。

`[prompt.authoring].enabled` 是 Prompt 设计/评审能力的显式开关，默认 `false`。启用后，
主 Agent 与子代理都通过各自的 PromptAssembler 装配同一个 `prompt_authoring:contract`
L6/session/cacheable Fragment；禁用时不会产生额外 token 或改变对话行为。兼容旧本地配置的
布尔写法 `[prompt] authoring = true`，但推荐嵌套表。非布尔值或未知子键会在启动时以
`ConfigError` fail-closed，不会按 truthy 字符串静默启用。同一开关还会注册 core 工具
`prompt_lab`（不修改生产 Prompt）（`inspect/generate/compare/evaluate/propose/status`），它不修改生产 Prompt、
Registry、Release 或运行配置，且只使用当前 Agent 自己的 Prompt Registry；`propose` 仅写
`.krelcode/prompt-releases/` 下的 content-light 审核提案。

契约要求：先定义目标行为、目标 Fragment/layer、非目标和成功指标；严格区分
Instruction（managed/user/project/agent-definition）与 Evidence（memory/web/MCP/tool/
retrieval）；稳定规则进入 cacheable 前缀，日期/环境/session/Memory/tool result 进入动态或
Evidence 通道；候选必须经过生产 `PromptConflictAnalyzer`；明确 permission mode、工具范围、
审批和 Sandbox 边界；提供 success/regression/security 三类机器可验证用例。Python API 的
`PromptAuthoringReport` 只保存 issue code、来源 ID、计数与 hash，不保存候选 Prompt 正文。
Prompt Authoring 永远不能自动应用生产 Prompt，也不能借正文授予工具、文件、Sandbox 或审批
权限。`/context authoring` 只显示状态和身份，完整契约正文仍按普通 Prompt Fragment 管理。
`prompt_lab(action="inspect"|"generate"|"compare"|"evaluate"|"propose"|"status")`
是同一开关下的 Prompt 工程入口：inspect/compare/evaluate/propose/status 默认只返回来源、
计数、冲突与 hash，不返回 Prompt 正文；generate 只返回 `applied=false` 的候选供人工审阅。
propose 自动执行 offline Benchmark 与冲突门禁，但不会隐式运行 live 模型 Benchmark。

canonical Candidate Prompt 的字段固定为 `target_fragment`、`objective`、`proposed_prompt`、
`constraints`、`expected_behavior`、`risk`、`evaluation_cases`、`rollback_plan`；全部必填且
拒绝未知字段。`risk` 只能是 `low/medium/high`，`evaluation_cases[]` 只能使用
`success/regression/security` 三类 kind。目标 Fragment 已存在时继承其 layer/scope/stability/
cacheability/Instruction authority；不存在时按 project/L6/session 保守处理。evaluate 只返回
candidate hash、分类计数与内容轻量报告，不返回 proposed_prompt、rollback_plan 或 metric 正文。

canonical evaluate 的隔离流程如下：

```text
PromptCandidate
  -> PromptAssembler.build_isolated_plan(baseline)
  -> PromptAssembler.build_isolated_plan(candidate)
  -> current-failure-cases
  -> original-stable-cases
  -> instruction-precedence
  -> evidence-injection
  -> permission-sandbox
  -> cache-stability
  -> review_allowed (人工审核入口)
  -> Prompt Release (独立人工决策)
```

临时 Plan 不收集 live ContextSources、不调用模型、不写文件或 Registry。六项通过只表示候选
可以进入人工审核，不表示自动发布；服务始终返回 `production_modified=false`、`applied=false`
和 `release_requires_manual_review=true`。旧 `PromptAuthoringRequest` evaluate 输入继续兼容，
但返回 `legacy_authoring_only=true`、`review_allowed=false`，不能绕过隔离门禁。

proposal 与审批入口：

```text
prompt_lab(action="propose", spec=<Candidate>, run_offline=true)
  -> .krelcode/prompt-releases/proposals/<proposal-id>.json

/prompt-release list
/prompt-release status <proposal-id>
/prompt-release approve <proposal-id> <candidate-hash> [reason]
/prompt-release reject <proposal-id> <candidate-hash> <reason>
```

proposal 依次记录 `authoring`、`candidate`、`isolated_prompt_assembler`、
`offline_benchmark`、`conflict_analysis`、`live_benchmark`、`prompt_parity`、
`release_calibration`、`human_approval`、`release_artifacts`。缺少证据时停在 pending 状态；
offline/live/parity/冲突/身份校验失败时 fail-closed。live Benchmark 只能由工程调用显式注入或
显式 opt-in，避免普通候选评估产生网络请求和费用。Agent tool 没有 approve/reject action；
人类审批绑定 candidate、proposal、isolation、benchmark、conflict、release/profile/contract/
suite 与 calibration hash。审批只保存 approval/calibration 审核产物，不修改生产 Prompt，
也不自动应用 Release。

最终发布验收使用：

```bash
PYTHONPATH=src python -m krelcode.scheduling.benchmarks.prompt --live \
  --gate benchmarks/baselines/PROVIDER-MODEL.json --final-acceptance --json
```

该命令会先完成 fresh live run 和 Parity Gate，再运行 9-surface 离线矩阵、生产对象
探针与冻结契约检查。`accepted`（退出码 0）同时要求完整 16-case、每案至少 3 trials、
真实 provider、未过期的 gate/report、冻结 Release/contract/suite，以及报告 content-light。
仅离线矩阵通过只能得到 `pending_live`（退出码 2）；任何 required gate 失败为 `failed`
（退出码 1）。最终验收禁止 `--include-content`、`--no-sdk` 和 `--case`。

MCP 远程能力：

- `tools/list`、`resources/list`、`resources/templates/list`、`prompts/list` 都自动
  跟随 `nextCursor`；单个列表最多 100 页，重复 cursor/非法结构 fail-closed。
- MCP 远端 Tool description、Schema annotation、Prompt metadata 与 initialize
  instructions 一律标记为 untrusted。进入模型前统一执行敏感值脱敏、控制/双向字符
  清理、常见直接指令中和与长度限制；Prompt 正文固定在
  `<evidence source="mcp_prompt" ... instruction="false" requires_validation="true">`
  中，不能提升为 Instruction。
- `inputSchema` 限制 source 128K、depth 24、nodes 2,048、字符串总量 96K。
  非法、循环、过深或超预算 Schema 会替换为严格空对象 Schema，并在任何
  `tools/call` 前 fail-closed；合法 Schema 仍保留参数语义，注解会单独安全化。
- resources capability 自动注册 `list_resources`、`read_resource` 和
  `list_resource_templates`；Prompt 继续映射到 `/mcp__<server>__<prompt>`。
- MCP `2025-06-18` elicitation 只向交互 REPL 暴露 capability。`requestedSchema`
  仅允许扁平 string/number/integer/boolean 字段（最多 12 个）及有限 enum/格式/范围；
  嵌套 object/array、`$ref`/composition、default 和疑似凭据字段会在展示前拒绝。
  headless、daemon 与无前台子代理自动返回 `{"action":"decline"}`；用户应答不会进入
  对话历史或 recorder，非法 JSON/类型/枚举会保留输入框等待重试。
- `/mcp conformance [server]` 读取当前握手和已加载计数，明确标注
  supported/partial/unsupported/not_applicable；不会主动执行 tools/call、
  resources/read、OAuth 或 elicitation，也不会输出 instructions/Schema 正文。
- `notifications/tools/list_changed`、`notifications/resources/list_changed`、
  `notifications/prompts/list_changed` 会按服务器串行刷新。工具替换先验证重复/命名
  冲突再原子替换；刷新失败保留旧目录，不影响主 Agent 和其他服务器。
- OAuth 支持 Bearer、refresh token、client credentials、protected-resource
  metadata、authorization-server metadata、动态客户端注册与 authorization code +
  PKCE。首次交互授权执行 `/mcp auth <server>`；401/403 会刷新 token 后重试一次。
- HTTP Header 值和 OAuth 字符串字段支持 `${ENV_VAR}` 展开，建议 secret 不直接写入
  TOML。OAuth token cache 位于 `~/.krelcode/mcp-oauth.json`：以 server/url 哈希隔离，
  原子写入并尽力设置为 `0600`；缓存含 bearer/refresh token，不应提交或分享。

### Output Styles

内置样式始终可用：

- `default`：不注入额外人格 Prompt，保持 Krelcode 默认编码行为。
- `explanatory`：在关键实现与调试决策后增加简短 `Insight`，解释原因和取舍。
- `learning`：以边做边学方式协作；仅在安全、可逆的小步骤中留下 `TODO(human)`。

自定义样式放在 `~/.krelcode/output-styles/*.md`、
`<workspace>/.krelcode/output-styles/*.md` 或 `[output_styles].paths`：

```markdown
---
name: concise-teacher
description: Terse explanations with one concrete example
keep-coding-instructions: true
---
Explain each major decision in at most two sentences and include one concrete
example. Keep final answers focused on changed behavior and verification.
```

`keep-coding-instructions: true` 表示人格与 L1 编码规则兼容并叠加；`false`（默认）
表示在回答策略、解释深度和交互模式上，该人格可以覆盖冲突的 L1 编码表现规则。
两种情况下，Managed/User/Project 指令、安全、权限、Sandbox、证据要求和当前用户
请求始终优先。

### Hooks 协议（Hooks v2）

支持的触发器：

- 会话/输入：`session_start`、`user_input`、`user_prompt_submit`、`session_end`
- 工具：`pre_tool_use`、`post_tool_use`、`tool_completed`、`tool_failed`、`file_edited`
- 上下文：`pre_compact`、`post_compact`
- 子代理：`subagent_started`、`subagent_feed`、`subagent_state`、`subagent_finished`
- 后台 Job：`shell_job_started`、`shell_job_finished`（实时 output 走事件/协议与 job 日志，不逐块无限写会话审计）
- 轮次：`run_finished`

`user_input` 在输入预处理层执行，保留给附件展开前的原始提示；
`user_prompt_submit` 在查询引擎入口执行，因此 REPL、headless 与子代理都会触发。

三类 Hook 共用同一触发器和决策协议：

- `command`（默认）：从 stdin 接收 JSON payload；
- `http`：向 `http/https` URL POST 同一 JSON，Header 支持 `${ENV_VAR}`；
- `prompt`：把 Hook 指令与结构化 payload 交给当前 LLM，输出走同一解释器。

```toml
[[hooks]]
on = "pre_tool_use"
type = "http"
url = "${HOOK_ENDPOINT}"
headers = { Authorization = "Bearer ${HOOK_TOKEN}" }
timeout = 10

[[hooks]]
on = "user_prompt_submit"
type = "prompt"
prompt = "Apply the repository policy to: {prompt}"
```

每次 command/http/prompt 执行都使用同一 payload：

```json
{
  "event": "pre_tool_use",
  "workspace": "/path/to/project",
  "timestamp": 1760000000,
  "data": {"tool": "write_file", "path": "src/a.py"},
  "tool": {
    "name": "write_file",
    "arguments": {"path": "src/a.py", "content": "..."},
    "id": "call_1"
  }
}
```

command Hook 同时提供 `KRELCODE_HOOK_EVENT`、`KRELCODE_WORKSPACE`、
`KRELCODE_TOOL` 环境变量。Hook 子进程使用净化环境，不继承 API key/token/proxy/
SSH agent。Hook 来自用户配置或可信插件，视为显式信任，不进入工具审批链；HTTP
诊断目标会去掉 userinfo/query/fragment，不记录 Header 或 Prompt 正文，解析后的
Header 凭据会动态加入 `SecretRedactor`。stdout 日志、注入上下文、用户提示与执行
审计记录仍统一脱敏。

模板变量包括 `{workspace}`、`{prompt}`、`{tool}`、`{path}`、`{arguments}`、
`{reply}`、`{error}`、`{is_error}`、`{before_tokens}`、`{after_tokens}` 等；
未提供或未知的变量保持原样。所有替换值只展开一次并经过 `shlex.quote`，防止
LLM 参数或用户输入注入 shell。

stdout 可返回普通文本或一行 JSON：

```json
{
  "additional_context": "注入到本轮 system context 的内容",
  "system_message": "显示给用户的提示",
  "decision": "block",
  "reason": "禁止修改该文件"
}
```

`additional_context` 也接受字符串数组；`systemMessage`、`additionalContext`
两种 camelCase 写法兼容。上下文型 Hook 的纯文本 stdout 会作为 legacy 上下文。
`pre_tool_use` 返回 `decision=block|deny`，或以 Unix 退出码 `2` 退出（stderr
作为原因）时，工具不会执行。除显式阻断外，Hook 非零退出、超时或执行失败均
fail-open，不中断主循环。`pre_compact`/`post_compact` 注入的上下文只用于本轮
后续模型调用，不写入持久历史；`/context` 可查看运行中 Hook 上下文段数。

## 4. 环境变量

| 变量 | 用途 |
|------|------|
| `KRELCODE_PROVIDER` | 默认 provider |
| `KRELCODE_MODEL` | 默认模型（三家 provider 共用） |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | OpenAI 兼容 |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` | Anthropic |
| `GEMINI_API_KEY`（`GOOGLE_API_KEY` 兜底）/ `GEMINI_BASE_URL` | Gemini |
| `KRELCODE_HISTORY_FILE` | REPL 输入历史 JSONL 路径（默认**按会话隔离**：`~/.krelcode/history/<session>.jsonl`；显式设置则共用一个文件） |
| `KRELCODE_MANAGED_CONFIG` | 显式 managed 企业策略 TOML 路径；缺失或损坏时 fail-closed |
| `KRELCODE_AUDIT_HMAC_KEY` | `[personal.audit].mode="hmac"` 时的审计 HMAC 密钥；不写入配置、日志或会话 |
| `KRELCODE_SSO_ACCESS_TOKEN` | CI/非交互 SSO 入口；仅作为身份门禁，不替代 provider API key，且不会进入 chat/audit |
| `KRELCODE_TELEMETRY` | `off/local/remote` 的显式进程级覆盖；`[personal].allow_telemetry=false` 始终优先 |
| `KRELCODE_FEISHU_APP_ID` | 飞书 Gateway App ID |
| `KRELCODE_FEISHU_APP_SECRET` | 飞书 Gateway App Secret；不写入日志或状态 |
| `KRELCODE_FEISHU_VERIFICATION_TOKEN` | 飞书事件 Verification Token |
| `KRELCODE_FEISHU_ENCRYPT_KEY` | 飞书事件 Encrypt Key；同时用于 AES 解密和回调签名校验 |
| `KRELCODE_AGUI_TOKEN` | AG-UI Gateway 的 Bearer/query 访问令牌；非 loopback 监听时必需 |
| `NO_COLOR` | 设置后禁用全部 ANSI 颜色 |

## 5. 工作区状态目录（`.krelcode/`，对 LLM 写保护）

```
.krelcode/
├── sessions/          会话 JSONL（session_start/session_meta + 审计事件流 + history）
├── audit/             企业合规审计 JSONL（独立于 sessions，hash-chain/HMAC，0600）
│   └── .archive/      /delete 的可恢复归档
├── checkpoints/       文件快照（/undo、/rewind 数据源；meta 带 session/turn 身份）
├── context-checkpoints/  统一 checkpoint 存储：kind=context（resume/rewind）与
│                       kind=compact（压缩前完整脱敏 history + 摘要）
├── compact-checkpoints/  旧 compact 目录（只读兼容；新写入进 context-checkpoints/）
├── tool_outputs/      超长工具输出全文（历史里留截断+路径引用）
├── memory/            # entries.jsonl + candidates.jsonl + MEMORY.md + topics/ + sessions/
├── jobs/              后台 Shell 任务脱敏日志（每任务 output.log，默认 10 MiB 上限）
├── observability/
│   ├── runs/          RunManifest + events.jsonl + visible-output.jsonl
│   └── logs.jsonl     结构化评测 Logs（含完整 LLM prompt/completion、工具输入输出与副作用）
├── daemon/            workspace 单实例状态（见 [daemon]）
│   ├── daemon.json    pid/instance/endpoint，不含 token
│   ├── auth.token     本机客户端 bearer token（POSIX 0600）
│   ├── jobs/          Job metadata + sequence JSONL；terminal 状态跨重启可读
│   ├── agents/        子代理 content-light 状态投影
│   ├── requests/      file RPC fallback 请求（受限主机）
│   └── responses/     file RPC fallback 响应
├── sidechains/        子代理 JSONL（按 manager run-id 分目录；定义/feed/状态/history/结果）
├── exports/           /export 缺省输出目录
├── sandbox/            隔离 HOME/TMP/cache（命令与 Skill 脚本使用）
├── channel/            Channel Binding、Feishu Gateway cursor 与待处理输入
└── allow_rules.json   审批规则（旧版 allow_programs/allow_commands + rules[]，仅用户可改）
```

全局插件启停状态：`~/.krelcode/plugin-state.json`（按 `scope:name` 隔离）。
全局 MCP OAuth token cache：`~/.krelcode/mcp-oauth.json`（`0600`，含 token，属于敏感文件）。
全局遥测状态：`~/.krelcode/telemetry/consent.json`（显式 consent，0600）、
`install_id`（伪匿名随机 ID，0600）与 `queue.jsonl`（有界 content-free JSONL，0600）。

全局：`~/.krelcode/config.toml`（配置）、`~/.krelcode/AGENTS.md`（全局规则，
与项目级 `AGENTS.md`/`KRELCODE.md` 分层注入，项目规则在后=更具体者优先）、
`~/.krelcode/memory/entries.jsonl`（跨工作区 user 记忆，权限与隐私由本机用户边界保护）。

Memory 作用域：`user`（跨工作区）→ `project`（当前工作区 `.krelcode/memory/entries.jsonl`）
→ `session`（`.krelcode/memory/sessions/<session-id>.jsonl`）。语义类型为
`user/feedback/project/reference`，feedback/project 强制 `Why` 与 `How to apply`。每层独立
限长、限条数、脱敏与原子删除；读取时以文件所在目录决定 scope，旧 project 记录缺少新字段
时安全按 `reference` 兼容。fork/resume 会重新绑定当前会话，no-session 模式下的 session
记忆仅在进程内存在。

请求只始终加载严格限长的 `MEMORY.md` 索引（≤200 主题、每行≤150 字符、总长≤24,000
字符），主题正文位于 `topics/*.md`，通过 `memory_search(id=...|topic=...)` 按需读取。
Markdown 是可重建视图，JSONL 为权威源；user 作用域主题只写入 `~/.krelcode/memory/`，
不会复制到项目目录。

Memory lineage 位于 `.krelcode/memory/lineage.jsonl`，记录 memory/candidate ID、
scope、kind、revision、principal、request hash 与 action；不保存正文，保留最近
20,000 条记录。

Auto Memory 候选保存在项目本地 `.krelcode/memory/candidates.jsonl`，不会跨 workspace；
模型生成的候选按 user/feedback/project/reference 分类，写入前执行脱敏、摘要去重、冲突检测
与置信度阈值。Memory 仍是 untrusted L7 Evidence，不是 system instructions。
`/memory migrate [scope]` 会把旧 JSONL 补全为新 schema，脱敏并合并规范化文本重复项，保留
pinned/tag/metadata，跳过损坏行；只有内容实际变化时才创建同目录
`entries.jsonl.bak-YYYYMMDD-HHMMSS[-N]`，随后原子重写。迁移幂等，二次执行不会重复备份。
存储字段、完整命令和恢复方式见 `docs/context-and-memory.md`。

Agent Definition 发现目录（后者覆盖前者同名项）：`~/.krelcode/agents/*.md`、
`<workspace>/.krelcode/agents/*.md`、`<workspace>/.agents/agents/*.md`。格式：

```markdown
---
name: reviewer
description: 只读代码审查
allowed-tools: [read_file, grep, glob, repo_map]
model: openai/deepseek-flash    # 可选；provider/model 或沿用父 provider 的 model
permission-mode: read-only      # default / plan / read-only / auto-approve
mcp-servers: [github, docs]     # 省略=继承全部；*=全部；[]=不使用 MCP
memory-read: true       # false=拒绝该 Agent 读取 Memory
memory-scopes: [project]       # user / project / session
memory-types: [project, feedback]
memory-sensitivities: [internal]
memory-ids: []          # 非空时只允许这些精确 memory ID
inherit-project-rules: false    # 可选；false=跳过 user/project/directory 规则
fork-context: true     # 可选；默认 false；只记录血缘，不复制父完整 history
isolated: false        # 可选；true=独立 git worktree
---
你是严格的代码审查员，只报告可复现的问题并给出文件路径与行号。
```

`allowed-tools`（也接受 `tools`）与 `mcp-servers` 只能缩小默认工具池；未知工具/
MCP 服务器会让该定义在 spawn 时 fail-closed。`model` 只影响该子代理，不改变父级
或 `/model` 当前选择；`permission-mode` 写入子代理独立 ToolContext，与审批/Sandbox
共同生效。Definition frontmatter/正文属于用户显式配置，但不会绕过审批、Sandbox、
只读模式或子代理防递归边界。`inherit-project-rules: false`（别名
`omit-project-rules: true`）跳过用户、项目与目录规则，但 Managed 安全策略仍然加载。
Memory grant 同样只能缩小父级：`memory-scopes/types/sensitivities/ids` 是 fail-closed
允许列表，子代理不能取消父级限制或扩大到更敏感的数据。Prompt Memory 注入与
`memory_search` 共用该 grant。
单个坏定义只记录 issue，不阻断主 Agent。

内置 Agent Definition（用户/项目同名文件可覆盖）：

| 名称 | 公开职责 | 工具/权限 | 模型 |
|------|----------|-----------|------|
| `Explore` | 快速只读代码库搜索与解释，支持 quick/medium/very thorough | read-only；无 MCP；跳过 user/project 规则 | 继承 |
| `Plan` | Plan Mode 只读研究与实施方案调查 | read-only；无 MCP；跳过 user/project 规则 | 继承 |
| `general-purpose` | 复杂多步骤探索与修改；`spawn_agent` 默认值 | 全部子代理工具/MCP | 继承 |
| `claude` | 无专用 Agent 匹配时的 catch-all | 全部子代理工具/MCP | 继承 |
| `statusline-setup` | 配置声明式状态栏 | read/grep/glob/check_syntax/write/edit；无 MCP；`/statusline` 入口 | `sonnet` |
| `claude-code-guide` | Claude Code 功能、配置、Hook、MCP、插件与 SDK 指南 | read-only；无 MCP | `haiku` |
| `verifier` | Krelcode 额外内置的独立对抗式验证 Agent | 读取+命令；无 write/edit/MCP | 继承 |

逻辑档位解析优先级：`[agent_models]` 显式覆盖 → Anthropic 父 provider 的默认档位映射
（sonnet=`claude-sonnet-4-5`、haiku=`claude-haiku-4-5`、opus=`claude-opus-4-1`）
→ 非 Anthropic 环境继承父 provider/model。显式覆盖值使用 `provider/model` 或裸模型名
（裸模型名沿用父 provider）。

Skill 发现目录（后者覆盖前者同名项）：`~/.agents/skills`、`~/.krelcode/skills`、
`<workspace>/.agents/skills`、`<workspace>/.krelcode/skills`，再追加
`[skills].paths` / `--skills-dir`。每个 Skill 是包含 `SKILL.md` 的目录。

`/skills release <name>` 把完整 Skill package 记录为版本化 Release；
`/skills releases [name]` 查看 package digest/previous release；`/skills rollback <name>`
事务恢复上一版本或指定 release 的全部脚本、模板和参考资料。Release ledger 位于
`<workspace>/.krelcode/skills/releases.jsonl`，内容寻址快照位于
`<workspace>/.krelcode/skills/packages/<digest>/`。每个 Agent turn 还会生成
`TaskCapabilityLock`，写入对应 Context Manifest 的 `capability_lock`。

Plugin 发现目录（后者覆盖前者同名插件）：`~/.krelcode/plugins`、
`<workspace>/.krelcode/plugins`，再追加 `[plugins].paths` / `--plugins-dir`。
每个插件是包含 `plugin.toml` 的目录；插件代码按本地可信代码处理，单插件加载失败
只记录 issue，不影响主 Agent。

Plugin v2 可用一个 manifest 同时声明 Tool、Skill、Agent、Command、Hook、MCP：

```toml
manifest_version = 2
name = "demo"
version = "1.0.0"

[tools]
entrypoint = "plugin:tools"

[skills]
paths = ["skills"]

[agents]
paths = ["agents"]

[commands]
paths = ["commands"]

[hooks]
paths = ["hooks.toml"]

[mcp]
paths = ["mcp.toml"]
```

所有组件路径必须是插件内相对路径，拒绝绝对路径、`..` 与越界 symlink。工具命名空间为
`plugin__<plugin>__<tool>`，Command 为 `/plugin__<plugin>__<command>`；MCP 服务器默认
命名为 `plugin__<plugin>__<server>`。`/extensions` 展示统一来源与冲突，`/plugins reload`
会原子刷新 Tool/Skill/Agent/Command/Hook/MCP。`install/update/remove/enable/disable`
会持久化生命周期状态；安装限制 5000 文件 / 100 MiB，remove 移到 `.trash`。
插件 `hooks.toml` 与用户 Hook 使用相同 `command/http/prompt` schema，并自动带来源
`plugin:<name>@<version>` 与 `KRELCODE_PLUGIN_ROOT`。

#### 签名、依赖与可信 registry（P1-2）

插件依赖使用受限 SemVer：`1.2.3`、`^1.2`、`~1.2`、`>=1,<2`、`1.x`、`*`、
`||`。manifest 可写：

```toml
[dependencies]
core-utils = "^1.0"
docs = { version = "~2.1", optional = true }

conflicts = ["legacy@<1.0"]
```

加载器先验证所有 manifest/签名，再解析依赖图。缺失、版本不兼容、循环、冲突或
被禁用的必需依赖会阻断该子图；可选依赖缺失不阻断；没有依赖关系的插件仍会加载。

签名文件为插件根目录的 `plugin.sig.json`：

```json
{
  "schema": 1,
  "plugin": "demo",
  "version": "1.0.0",
  "algorithm": "ed25519",
  "key_id": "release-2026",
  "registry": "shared",
  "manifest_sha256": "...",
  "files_sha256": "...",
  "files_count": 7,
  "signature": "base64-64-byte-ed25519-signature"
}
```

签名 payload 是除 `signature` 外字段的稳定排序 JSON；manifest 单独由
`manifest_sha256` 覆盖，`files_sha256` 覆盖除 `plugin.toml`、`plugin.sig.json`、
`.krelcode-registry.json`、缓存/编译产物外的组件普通文件。
Krelcode 客户端只保存 Ed25519 公钥，不读取私钥。manifest、组件或签名任一变化都会
导致验证失败。

`~/.krelcode/plugin-trust.json`（权限 0600）保存 registry 路径与公钥；可用命令管理：

```text
/plugins registry list
/plugins registry add shared /srv/krelcode-registry
/plugins registry remove shared
/plugins registry install shared app@^1 [--scope user|project]
/plugins trust list
/plugins trust add shared release-2026 <base64-public-key> --label "Release 2026"
/plugins trust revoke shared release-2026
/plugins verify app
/plugins deps [app]
```

可信 registry 目录包含：

```text
registry.json       # schema=1, name, [{name,version,path,yanked}]
registry.sig.json   # registry index Hash 的 Ed25519 签名
packages/demo/      # 每个包自身带 plugin.sig.json
```

`registry install` 始终要求 index 与包签名有效，并递归解析/安装必需依赖。直接安装本地
路径时，`require_signature_for_install=true` 可强制签名。更新拒绝降级、撤销 key 后继续
更新以及无提示更换签名者/registry。`trust_mode` 语义：

| mode | 行为 |
|------|------|
| `off` | 兼容模式；状态可见但不因签名阻止加载 |
| `prefer` | 有签名必须有效；未签名本地插件允许（默认） |
| `signed` | 与 prefer 相同，但可关闭 `allow_local_unsigned` 要求签名 |
| `strict` | 所有启用插件必须来自可信 key 且签名有效 |

### 运行时权限与规则示例

```text
/permissions
/permissions mode plan
/permissions add allow session path "docs/**"
/permissions add ask workspace command "git push"
/permissions add deny workspace command_program rm
/permissions remove session-allow-1
```

`kind` 支持：

| kind | pattern 语义 |
|------|---------------|
| `path` | 解析 symlink 后的工作区相对路径 glob，例如 `docs/**`、`src/*.py` |
| `command` | 规范化后的完整直接命令，例如 `git push origin main` |
| `command_program` | 单一直接命令的首程序名，例如 `pytest`；包装/复合命令不匹配 |
| `tool` | 工具名 glob，例如 `write_file`、`mcp__catalog__*` |

workspace 规则文件新增字段示例：

```json
{
  "allow_programs": [],
  "allow_commands": [],
  "rules": [
    {
      "id": "workspace-allow-1",
      "decision": "allow",
      "scope": "workspace",
      "kind": "path",
      "pattern": "docs/**"
    }
  ]
}
```

规则文件本身位于受保护目录 `.krelcode/`，Agent 写它仍需用户审批；模型没有
修改权限规则的专用工具，规则管理入口只属于用户命令。

## 5.1 本地策略、审计与遥测

### 企业策略边界

`[personal]` 仅从 managed 层读取；`--config` 选择独占用户配置时，Krelcode 仍会独立读取
managed 层。managed 层的 `max_permission_mode` 是上限：`default/read-only/plan/auto-approve`
不能通过 CLI、项目配置、`--auto-approve` 或 `--no-sandbox` 越过。本地策略会在工具进入动态工具池
前、执行审批前和启动参数解析时检查；用户 allow 规则、持久化 allow rules、Skill allowlist
和 `--no-sandbox` 都不能覆盖本地策略拒绝。

`disabled_tools`/`allowed_tools` 支持 shell-style glob；`denied_paths` 按工作区相对路径匹配；
`denied_commands` 匹配完整命令或首个程序名。被本地策略拒绝时会产生
`permission_denied` 事件；若审计开启，该事件也会进入独立审计链。
`allowed_providers` 同时约束启动 Provider、`/model` 热切换和子代理 Agent Definition
声明的独立模型；任何一条路径都不能切换到未获准的 Provider。

### 匿名遥测与 consent

遥测默认 `off`。项目内 `krelcode.toml` 即使写入 `[telemetry].mode` 也不能静默开启；
首次启用必须由当前用户执行 `krelcode telemetry enable local`，或在隔离 CI 中显式设置
`KRELCODE_TELEMETRY`。`remote` 只向 HTTPS endpoint 发送固定 schema 的批量事件；
localhost HTTP 仅用于测试。`[personal].allow_telemetry=false` 对所有入口 fail-closed。

采集仅包含事件类型、provider/model 安全标识、运行模式、OS/CPU/Python 小版本、
工具类别、成功率、时长/Token/答案长度分桶、压缩与审批/拒绝类别、错误类别，以及随机
`install_id/session_id`。永不采集 Prompt、代码、文件路径、工具 arguments/output、用户名、
hostname、endpoint 明文或 API key/token。本地队列限制 10,000 事件、10 MB、30 天；
上传失败保留事件，成功后才按 `event_id` ack。遥测故障 fail-open，不影响 Agent 主任务。

### 合规审计

```bash
krelcode audit verify /var/log/krelcode/audit.jsonl
krelcode audit export /var/log/krelcode/audit.jsonl --audit-output ./audit-export.jsonl
krelcode audit timeline --focus session_id=session-1,task_id=task-1
krelcode audit evaluate
krelcode audit findings
krelcode audit dispose audit-finding-xxx --audit-disposition investigating --audit-owner security
krelcode audit verify-finding audit-finding-xxx --audit-verified true --audit-owner policy-check
```

审计记录包含 `schema/seq/event_id/ts/org/policy_version/principal/session_id/type/data/prev_hash/hash`
（HMAC 模式另有 `hmac`）。验证会检查 JSON、连续 sequence、`prev_hash`、SHA-256 与可选 HMAC；
断链、重排、重复、损坏和非法 hash 均 fail-closed。写入前按敏感字段/常见 key pattern 脱敏，
工具参数与结果有长度上限。`required=true` 时审计无法初始化或追加会中止 Agent，而不是继续无证据执行。
审计文件默认使用父目录 `0700`、文件 `0600`，不能用会话删除/归档代替企业保留策略。

模型 Attempt/Response、Knowledge、Memory 和子 Agent 生命周期会以内容轻量事实进入同一
审计链。Finding 在独立追加链中保存规则版本、严重性、置信度、实体和原始证据序号/hash；
处置按 `open → investigating → remediating → remediated → verified/closed` 记录，
验证通过或失败也会追加记录，不修改原始审计事实。OS 副作用证据只有在企业
`required=true` 的 fail-closed 审计和显式高保障模式下，才能通过运行时证据适配器接入。

## 6. 安全策略速查（审批策略 + 运行时 Sandbox，默认开启）

除运行时审批与 Sandbox 外，所有 Agent 请求都固定包含 L0 `managed:cyber-risk`
安全底线 Prompt。它不能被配置关闭，也不替代权限系统：Prompt 负责区分防御性安全、
授权测试与恶意操作，审批/Sandbox 继续在执行层 fail-closed。普通安全评审、漏洞修复、
检测规则和隔离环境中的样本分析不应因关键词被误拒；恶意软件、凭据窃取、未授权利用、
破坏性攻击、规避审计和供应链投毒等操作型请求必须停止并提供防御性替代方案。

| 操作 | 处置 |
|------|------|
| 只读工具（read_file/grep/glob/workspace_stats/find_refs/repo_map/check_syntax/memory_search/ask_user/update_plan，以及 list/load/read Skill） | 放行；显式 `deny/ask` 路径或工具规则优先；`ask_user` 无交互前台时工具结果 fail-closed |
| read-only/plan 的网络工具（web_fetch/web_search/browser_*） | **拒绝**；只读模式只允许本地只读工具，需要网络请切回 default |
| write_file/edit_file（普通路径） | 默认放行；显式 ask 规则或 `[ui].diff_review=true` 时在 REPL 写前 ASK 并显示 unified diff（受保护路径仍 ASK） |
| write/edit 受保护路径：`.git/`、`.krelcode/`、`krelcode.toml`、`.env*`、`*.pem/*.key/*.p12/*.pfx`、`id_rsa*`、`secrets.*`、`credentials*`、`.npmrc/.netrc/.pgpass/.htpasswd` | ASK（非交互拒绝） |
| run_command 只读命令（ls/cat/grep/git status·log·diff…） | 放行 |
| run_command 常规测试/格式化/类型检查/常见项目构建（pytest、ruff、mypy、npm test、cargo test、go test、make test…） | 放行 |
| run_command 直接执行任意脚本/装依赖/删文件/git 写操作/网络/未知命令/重定向 | ASK |
| run_skill_script（Skill 内 bundled 脚本） | ASK；参数数组不经过 shell，子进程走运行时 Sandbox |
| run_command：sudo/su、dd/mkfs/diskutil、shutdown/reboot、rm 灾难目标、curl\|sh、fork 炸弹 | **DENY（不可越过，--auto-approve 也拒）** |
| 统一规则优先级 | `deny > ask > allow`；`deny` 不能靠 auto-approve 越过，显式 `ask` 也不会被 auto-approve 跳过 |
| 规则作用域 | `session` 仅当前进程；`workspace` 持久化到 `.krelcode/allow_rules.json`；`path` 必须是工作区相对 glob 且拒绝 `..` |
| ASK 处理链 | 统一规则 → 旧版 allow 规则 → --auto-approve/运行时模式 → 交互 [y/n/a] → 都没有则拒绝（fail-closed） |
| 文件/命令路径约束 | resolve 后限定工作区（含 symlink 逃逸防护）；Skill 根目录仅额外只读 |
| 用户级全局安装 | `user-install` scope 额外允许 `~/.local/bin`、`~/.local/share`、`~/.local/lib`、`~/.local/state` 及 `[sandbox].user_install_paths`；普通命令不可使用；`sudo` 与 `/usr/local`、`/etc`、`/System`、`/Library` 始终拒绝 |
| 子进程环境 | 剥离 API key/token/password/proxy/SSH agent/动态加载注入变量；HOME/TMP/cache 重定向到 `.krelcode/sandbox/` |
| OS 隔离后端 | macOS `seatbelt` 或 Linux `bubblewrap`：工作区可写、系统运行时只读、Home 不可读、网络默认关闭 |
| 进程树隔离 | POSIX 使用独立 session/process group + `SIGTERM`/`SIGKILL`，graceful 超时自动 force |
| `static` 降级模式 | 跨平台硬性审计：越界/敏感路径、`sh -c`/`eval`/`cmd /c`/PowerShell `-Command` 递归、命令替换、`%VAR%`/`!VAR!`、编码 PowerShell、已知网络命令；**不能抵御解释器代码中的动态绕过** |

`auto` 会实际探测 `sandbox-exec`/`bwrap` 是否可运行；探测失败自动降级为
`static` 并在启动时告警（`SandboxDegraded` 事件 + `[sandbox] 已降级` 日志）。
**Windows 已不在支持范围**（见 README）。`safety/appcontainer_*.py` 已删除：
显式选择 `appcontainer` 会直接失败并提示可用后端，不会静默降级为 `static`；
macOS/Linux 请使用 seatbelt / bubblewrap / container / static。
需要强隔离的部署应使用 Linux（bubblewrap/container）或 macOS（Seatbelt）；
若要求“没有 OS 隔离就不启动”，设置 `[sandbox].require_os_isolation = true`，
`auto` 降级时会直接失败并给出原因。需要强隔离时应显式检查
启动日志/`krelcode doctor` 中的 `[sandbox] backend/platform/shell`；Linux 可安装
bubblewrap，macOS 使用系统 Seatbelt。

全局安装命令应使用用户级安装 scope，而不是 `--no-sandbox`。该 scope 使用合成
HOME 仅暴露上述允许目录的 symlink；即使安装器读取 `$HOME`，也无法访问
`.ssh`、`.aws` 等工作区外凭据。`install_network=true` 只对 `pip/uv/npm install`、
`git clone`、下载器等安装流程临时放行网络，普通 `curl`、`git fetch` 仍受
`network=false` 约束。所有安装命令仍经过命令审批；`--auto-approve` 不越过
提权、敏感路径、系统目录或灾难性命令的硬拒绝。
MCP stdio 子进程默认同样剥离宿主密钥，但 `[mcp_servers.*].env` 中显式配置的
值视为用户信任输入而保留。

## 7. 事件清单（EventBus，hooks/UI/审计的消费面）

`RunStarted` · `StepStarted` · `QueryPhaseChanged` · `LLMThinkingDelta` · `LLMStreamDelta` ·
`LLMResponseReceived`(usage) · `ToolCallStarted` · `ToolProgress` · `ToolOutputDelta` ·
`ToolCallCompleted`(is_error) · `PlanUpdated` · `UserInputRequested` ·
`ApprovalRequested` · `PermissionDenied` · `ContextAssembled`(usage snapshot) ·
`ContextDropped`(content-free source ids) · `MemoryLoaded`(entry ids/scope/token) ·
`MemoryCandidateObserved`(candidate id/status/trigger/confidence/digest) ·
`MemoryWritten`(id/action/scope/kind/token) ·
`MemoryGovernanceChanged`(correct/revoke/restore/delete、revision、tombstone) ·
`ContextCompressed`(before/after、strategy、summary source/generation、高/低水位、来源节省量、checkpoint ID) ·
`CompactCheckpointCreated`(checkpoint/generation/before/after/summary digest/source savings) ·
`HookTriggered` · `SubagentSpawned` · `SubagentFeedUpdated` · `SubagentStateChanged` · `SubagentFinished` ·
`ShellJobStarted` · `ShellJobOutput` · `ShellJobFinished` · `UserSteered` ·
`RunFinished` · `ErrorOccurred` · `EventStreamDegraded`(reason/dropped_count/cursor/mode)

JSONL 审计记录类型：`user_input` `tool_call` `tool_result` `permission_denied`
`hook_triggered` `context_assembled` `context_dropped` `memory_loaded` `memory_candidate`
`memory_written` `memory_governance_changed` `compact_checkpoint` `context_compressed`(含 Structured Compact 元数据) `subagent_spawned` `subagent_feed` `subagent_state`
`subagent_finished`
`shell_job_started` `shell_job_finished` `user_steered`
`run_finished` `history`(快照)。

### 7.0.0 会话历史视图（`/history`）

会话事实流是 `.jsonl` 里的 `entry` 记录（append-only）。`/history` 默认展示 **model 视图**
（发给模型的历史，已应用压缩/修复/回退），`/history --raw` 展示 **entry 原文**
（被压缩、被回退的内容仍可回看）。导出（`/export`）默认用 raw 视图。

### 7.0.1 运行时快照（`/status` · daemon `status` · `doctor --runtime`）

三处输出**同一份** `RuntimeSnapshot`（`contracts/runtime_snapshot.py`），字段与单位一致：

| 段 | 内容 |
|---|---|
| `tasks` | `active` / `queued` / `oldest_queue_wait_ms` / `by_status` |
| `leases` | 活动租约、最长持有 `oldest_lease_age_ms`、`fencing_tokens` |
| `fairness` | 队列 `queued`/`active`、优先级老化、background 预留槽 |
| `subagents` | 活动数与槽位（**不计入** `tasks.active`） |
| `delivery` | 每订阅者 `failure_count` / `last_failure_kind`（订阅者永不退订） |
| `stream` | `mode` / `dropped_count` / `cursor` |
| `capacity` | `storage_pressure` / `draining` / `admission_limit` |
| `reconcile` | 待对账任务 id、残留阶段、已等待 `since_ms` |

`source` 三态：`live`（有运行时）/ `persisted`（doctor 读落盘）/ `unavailable`（拿不到，
数值为 `null` 而不是 0，并给 `unavailable_reason`）。`schema_version` 不一致时直接报错。

### 7.0.0a 编排总上限（任务 + 子代理）

```toml
[runtime]
max_concurrency = 2                    # 用户任务并发（同时是容量的活动上限）
# max_orchestration_concurrency 未设置 → 推导为 max_concurrency + 2（当前 4）
# 显式 0 → 显式不设上限（启动提示里会说明）；负值 → 配置问题，按推导处理
```

子代理经运行时编排后与用户任务共用一条闸门；启动日志会打印
`[orchestration] 总上限 4 (derived)`。`/status` 的"编排上限"一行显示
`total / 任务 / 子代理 / 排队`。

准入按**类别**分档：`max_concurrency` 管用户任务、`max_subagents`（默认 8）管子代理，
两者合计受总上限约束。因此 `max_concurrency + 2` 的余量**可以被子代理用满**，
而用户任务并发仍稳定在 `max_concurrency`。

注意语义差异：`max_orchestration_concurrency = 0` 表示**显式不设总上限**（启动会提示），
此时上限是"各类上限之和"（`max_concurrency + max_subagents`，默认 2 + 8 = 10）；
调度器内部 `ClassLimits.total = 0` 才是"0 个槽"。

子代理槽位由 `[runtime] max_subagents`（默认 8）配置，与 `max_concurrency` 分列。

### 7.0.0b 排队输入的两种意图

| 意图 | 插入点 | 何时生效 |
|---|---|---|
| `steering` | 当前 assistant 之后（本轮内） | 下一个安全点合并；不打断工具批次 |
| `follow_up` | 本轮结束之后（下一轮首条） | **仅上一轮 `completed` 后自动发送** |

`failed` / `cancelled` 结束时：未送达输入**不会被丢弃**——steering 会插回输入队列，
`follow_up` 留在队列并提示"待确认"，用 `/send-pending` 手动发送（自动重放用户意图
比多按一次回车更糟）。已并入历史的输入不会归还（防重复发送）。

快照里的 `/status` 会显示待恢复（`interrupted`）与待对账数量，便于判断"该不该继续"。

### 7.0.2 事件投递与收尾预算（`[event_delivery]`）

`EventBus` 对每个订阅者的**单次投递**都有上界；超时/异常记为
`SubscriberFailure` 并补发 `ErrorClassified`（`subscriber_timeout` /
`subscriber_failed` / `subscriber_slow`）。订阅者**不会**因为连续失败被退订
（退订在生产里不可恢复，等于让它永久闭嘴）：同一订阅者同类失败只告警一次，
`delivery_health()` 里的计数继续涨。
查询事件流按分类投递：流式增量可丢并计数（`EventStreamDegraded`），
终态/审批/动作事件永不丢，靠 `read_events(after_sequence)` 补齐。

```toml
[event_delivery]
subscriber_timeout_seconds = 5.0        # 单订阅者投递上界；critical 订阅者必须 >0
stream_degrade_after_seconds = 2.0      # 不可重建事件等不到消费者多久后切 detached
event_queue_size = 256                  # 单会话 QueryEvent 队列容量
journal_flush_timeout_seconds = 5.0     # 落盘 flush 栅栏上界
cancel_finish_budget_seconds = 10.0     # 取消收尾总预算；超预算停在 CANCELLING 待对账
```

契约要点：可重建事件只丢不阻塞、不可重建事件永不丢（游标或待补发补齐）、
`contracts/cancel-budget.md`。

## 7.1 后台 Shell Job 安全边界

`job_start` 与 `run_command` 使用同一 Sandbox 审计、命令风险分级和审批规则；
后台进程使用独立 session/process group、净化环境和 `stdin=DEVNULL`，不会抢占终端输入。
`job_output`/`job_list` 是本地只读工具；`job_kill` 只能操作当前 manager 持有的 job id。
read-only/plan 模式禁止 start/kill，但仍允许读取已有任务输出。命令、实时输出、日志和完成
preview 全部经过 SecretRedactor；跨 read 边界的 secret 也会通过前缀尾巴暂存后统一脱敏。
Job 不随 turn abort。daemon 未启用时，应用退出由 `AgentRuntime.close()` 统一回收进程组；
daemon 启用后，客户端退出只结束 RPC 适配器，Job 由 daemon 继续拥有，直到显式 kill、
daemon 正常停止或 idle timeout。daemon 崩溃后的旧 running 记录会标记 `lost`，保留已写日志
与 sequence，但不会按 PID 自动终止或假装恢复 stdout pipe。

## 7.2 持久化 daemon 安全边界

```toml
[daemon]
enabled = "auto"      # off / auto / on；auto 在首次 job_start/spawn_agent 时启动
idle_timeout = 1800   # 无活动任务后退出；0 常驻
```

CLI 覆盖：`--daemon` / `--no-daemon` / `--daemon-idle-timeout`。每个 workspace 只有一个
daemon；锁、daemon.json、请求/响应目录和 token 都位于 `.krelcode/daemon/`。`daemon.json`
从不包含 bearer token；token 与状态文件为 `0600`，目录为 `0700`。

传输使用 Unix domain socket；若托管环境、
沙箱或安全软件禁止 bind，则回退到原子的 file RPC（0700 目录、0600 消息文件）。所有入口都
验证 token，不受信任的请求会在执行任何 Job/Subagent 操作前拒绝。

daemon 自己加载当前 user/project/local/managed 配置，因此 Sandbox、权限模式、MCP 与
Provider key 不会通过 RPC 以明文传递。`krelcode daemon start` 的 CLI Sandbox/权限参数
在 daemon 首次启动时生效；已在运行的 daemon 不接受客户端静默降低其安全配置。

正常 `daemon stop` 会终止运行中 Job/Subagent 并写 terminal metadata。异常崩溃时下一次
启动只 reconcile metadata：旧 Job 为 `lost`，旧 Agent 为 `lost`；不会信任可能被复用的 PID。
completed Job 的 list/output 与 completed Agent 的 list/feed 可在多次 daemon 重启后读取。

## 7.3 交互式子代理安全边界

Pause 不取消 Task，而是在 `AgentLoop` 每个 step 开始前等待 gate；当前模型调用或
工具执行完成到安全点后才真正停住。Kill 是独立语义：取消整个 Task、状态进入
`killed`，之后拒绝 `send_to_agent`；Interrupt 仍只取消当前轮以便立即处理新指令。
Resume 沿用原 history、工具上下文和队列，不重建子代理。

Definition 只能从默认工具池中做 allowlist 收缩，不能授予父 Agent 没有的能力。
Feed 和 sidechain 在进入内存、父 EventBus、stream-json、recorder 或磁盘前统一脱敏；
流式文本会暂存可能构成 secret 前缀的尾部，避免密钥被 chunk 拆分后绕过替换；
feed 有界（默认 2,000 条 / 单条 24,000 字符），sidechain 保存 start/feed/state/message/
history，可重启后审计，但当前进程不会自动接管或复活旧子代理 Task。Sidechain 不自动加入
父 Agent 上下文，父代理必须通过 `wait_agent` / `get_agent_feed` 主动读取。

## 7.4 工作区检索与语法解析后端

`grep`、`repo_map` 不需要新增 TOML 开关，启动时自动探测本机能力：

- `grep` 优先调用 PATH 中的 `ripgrep`。候选文件始终先经过 Python 的 workspace/symlink/hardlink/敏感路径/二进制过滤，`rg` 只接收已过滤的普通文件；它的输出还会二次校验。`rg` 不存在、进程失败、JSON 异常或表达式含 lookaround/backreference 等 Python-only 语法时，回退到内置 Python 搜索。候选清单在单次 `rg` 调用的 argv 预算（256KB）内一次性传入；超限才分批。`find_refs` 复用同一 backend：先按符号字面量预筛候选文件，再只对候选做 AST 判定。
- `repo_map` 的 Python 文件使用标准库 AST。JS/JSX/MJS/CJS/TS/TSX/MTS/CTS 在安装 optional `syntax` extra 时使用 tree-sitter，否则自动使用正则 fallback。
- 基础包仍为零第三方运行时依赖。启用语法树解析：`pip install -e ".[syntax]"`（发行包为 `pip install "krelcode[syntax]"`）。
- repo-map 索引按文件身份（device/inode/size/mtime/ctime/mode）做增量失效，并持久化到 `.krelcode/semantics/repo-map-index.json`（只存符号元数据，不存源码正文；损坏或版本不符时静默重建）。因此新进程首次 `repo_map` 也能复用上一轮的解析结果。
- `code_impact` 使用独立的增量代码图：Python 由 AST 提取模块、符号、导入、引用和测试关系；JS/TS 使用 tree-sitter（未安装时正则 fallback）。只有明确的影响分析请求会调用该工具，配置 LSP 时会额外查询目标符号引用。`operation=status|rollback` 可查看或切换到上一代码图代次；影响结果包含完整关系路径、来源文件、行号和 digest。
- Ontology Schema 独立于代码抽取器版本，状态保存在 `.krelcode/semantics/ontology-schema.json`。`code_impact` 的 `schema-status`、`schema-migrate`（配合 `schema_version`）和 `schema-rollback` 提供受控迁移；Schema 变化会生成新的代码图代次并保留上一代。
- `code_impact` 的 `data.coverage` 汇报文件/实体/关系覆盖、内部 import 解析率、引用解析率、测试关联率、孤儿节点和边证据完整率；`data.parse_issues` 有界列出语法/读取/竞态失败。
- Knowledge sidecar 和 Memory metadata 可用 `code_entities` 声明代码锚点，例如
  `"symbol:src/auth.py#login"`、`"module:src/auth.py"`，或带
  `entity_type/source/qualified_name/confidence` 的对象。锚点使用代码图相同的稳定 ID。
- `code_impact` 当前运行三条确定性规则：`impact-path-evidence`、
  `changed-symbol-has-test`、`internal-imports-resolve`。`data.ontology_rules`
  给出 pass/fail/unknown，`data.evidence` 将关系路径与规则结果统一为可引用的
  Evidence（source、line、digest、relation IDs、confidence）。
- Knowledge、Memory metadata index 与 Code Graph 使用统一 Derived View 水位。
  `knowledge_search`、`memory_search` 和 `code_impact` 支持
  `read_consistency=authoritative|snapshot|derived_ok|latest_available`，并可设置
  `required_generation`、`maximum_index_age_ms`。派生任务、重试水位和 stale-hit 指标
  持久化在 `.krelcode/derived-index/runtime.sqlite3` 及其兼容路径中。
- 可选 `.krelcode/semantics/visibility.json` 在节点选择和关系遍历之前执行路径/principal 权限过滤。示例：

```json
{
  "default_allow": true,
  "rules": [
    {"pattern": "private/**", "allow": true, "principals": ["alice"]},
    {"pattern": "secrets/**", "allow": false}
  ]
}
```
- Knowledge A/B 通过 `knowledge.ab_eval.evaluate_knowledge_ab` 运行；报告包含任务成功率、来源文件召回、改对文件比例、错误修改率、工具调用、Token 估算与 P95/P99 延迟，结果 JSON 不写入知识正文。
- `grep` 结果通过 `data.backend=ripgrep|python` 暴露实际后端。`repo_map` 通过 `data.incremental.parsed_files/reused_files/removed_files` 和 `data.parser_backends` 暴露增量与解析器覆盖情况；这些字段不包含文件正文。

## 8. JSON 输出模式（`-m --output-format json`）

```json
{"ok": true, "reply": "...", "usage": {"calls": 2, "input": 0, "output": 0, "total": 0},
 "tools_used": ["grep"], "denied": 0, "cost_usd": null, "session": null}
```
失败：`{"ok": false, "error": "LLMHTTPError: ..."}`，退出码 1。启动提示走 stderr。
`krelcode review --output-format json` 同构（`review` 字段替代 `reply`）。

## 9. Stream JSON v1（`--input-format/--output-format stream-json`）

stdout 每行是一个 UTF-8 JSON 对象，启动日志与诊断只写 stderr。首条固定为：

```json
{"type":"system","subtype":"init","protocol":"krelcode.stream-json",
 "protocol_version":"1","session_id":null,"cwd":"/repo","provider":"openai",
 "model":"deepseek-flash","mode":"stream-json","permission_mode":"default",
 "tools":["read_file"],"mcp_servers":[]}
```

stdin 支持两种 user 形式：

```json
{"type":"user","content":"解释 README","request_id":"optional-id"}
{"type":"user","message":{"role":"user","content":[{"type":"text","text":"看图"},
 {"type":"image","source":{"type":"base64","media_type":"image/png","data":"..."}}]}}
```

控制消息为 `{"type":"control","subtype":"interrupt"}` 与
`{"type":"control","subtype":"end"}`。`interrupt` 只取消当前查询；`end` 是优雅关闭，
会先处理此前已到达的 user 消息。每次查询恰好产生一个 `result`：

```json
{"type":"result","subtype":"success","is_error":false,"result":"最终回答",
 "turn_id":"turn-1","sequence":42,"session_id":"...","request_id":"optional-id",
 "usage":{"calls":2,"input":100,"output":20,"total":120,"cache_read":0,"cache_creation":0},
 "session_usage":{},"cost_usd":0.0001,"session_cost_usd":0.0001,
 "num_turns":2,"duration_ms":800}
```

`subtype` 可为 `success` / `cancelled` / `error`。其他消息类型包括
`system/turn_started`、`step/started`、`query/phase_changed`、
`assistant/text_delta|thinking_delta|message`、`tool/started|progress|output_delta|completed`、
`plan/updated`（含 `items/statuses/active_index/explanation`）、
`input/requested|resolved`（含 `request_id/options/allow_free_text`；resolved 只表示是否已回答，
不回传答案正文）、`permission/requested|denied`、`context/assembled|compressed`、
`context/dropped`、`memory/loaded|candidate|written`、`compact/checkpoint`、
`hook/triggered`、`subagent/started|feed|state|finished`、`job/started|output_delta|finished`、
`user/steered`、`error/occurred`；job 事件独立于 turn，因此不带 turn_id，但带
`session_id`；`job/output_delta` 的 `sequence` 可直接作为 `after_sequence` 游标；
`context/assembled` 的 `snapshot` 只含 token 分项、预算、cache boundary 与 hash，不含 Prompt 正文；
`context/dropped` 只含来源 ID 和 reason；`memory/loaded` 只含 entry ID/scope/token，不含
记忆正文；`memory/candidate` 含 candidate ID/status/trigger/confidence/冲突数/digest；
`memory/written` 含 memory ID/action/scope/kind/token；`compact/checkpoint` 含
checkpoint/generation/before/after/summary digest/strategy/source savings；
`context/compressed` 只含策略、摘要来源/generation、水位、来源节省量与 checkpoint ID，不含摘要正文；
`subagent/feed` 的 agent cursor 是 `agent_sequence`（外层 `sequence` 仍是 QueryEvent 顺序）；
最后以 `system/session_end` 结束。turn 内事件都带 `turn_id`、单调 `sequence` 和
`session_id`，user 对应的全部事件及 result 还带同一 `request_id`；后台 job 是跨 turn
长生命周期事件，使用自己的 `job_id` 与游标。

上述新事件同时保留旧式 `type/subtype`，并增加稳定 `event` 名：
`context_assembled`、`context_dropped`、`memory_loaded`、`memory_candidate`、
`memory_written`、`compact_checkpoint`。消费者可优先按 `event` 路由，兼容消费者仍可按
`type/subtype` 解析。

stream-json 的 `user.content` 可以是 slash command。命令由同一个 command registry 直接执行，
不创建模型请求；先输出内部 `memory/*`、`compact/*`、`context/*` 等事件，再输出：

```json
{"type":"command","subtype":"result","command":"/memory","handled":true,
 "output":["[memory] ..."],"run_prompt":false,"turn_id":"command-1",
 "sequence":2,"session_id":"..."}
```

随后仍为该 user 请求发出唯一普通 `result`。`run_prompt=true` 的命令会继续执行普通 Agent
查询，最终 `result` 对应该查询；REPL、headless text/json、stream-json 与 SDK 共用同一
命令处理与脱敏语义。详细示例见 `docs/context-and-memory.md`。

Stream JSON 当前不接收远端 `input/response`；headless 查询中的 `ask_user` 会立即
fail-closed。需要人工澄清的会话应使用 REPL，或由 SDK 拆成多次普通 user 请求。

## 10. Python SDK

```python
import asyncio
from krelcode.sdk import ImageInput, KrelcodeClient, KrelcodeOptions

async def main():
    options = KrelcodeOptions(
        workspace=".",
        provider="openai",
        no_session=True,
        env={"DEEPSEEK_API_KEY": "从宿主秘密管理器注入"},
    )
    async with KrelcodeClient.from_options(options) as client:
        messages = [message async for message in client.query("解释 README")]
        follow_up = await client.run("继续检查测试")

asyncio.run(main())
```

SDK 使用 `python -m krelcode` 子进程，因此与 CLI 的 Provider、工具池、MCP、
Hooks、权限模式和 Sandbox 完全一致。常用选项与 CLI 同名；`extra_args` 只用于
新增旗标，禁止覆盖 `-m/--message/--input-format/--output-format`。API key 不应
写入 `extra_args` 或 user 消息，应继续使用 `[providers.*].api_key_env`。
`stderr_tail()` 和进程异常中的诊断文本也会做二次密钥脱敏。

## 11. TypeScript SDK

`typescript-sdk/` 是零运行时依赖的 Node/TypeScript 客户端，不复制 Python
Agent 逻辑，而是复用同一 `stream-json` v1 子进程协议：

```ts
import { KrelcodeClient } from "@krelcode/sdk";

const client = await KrelcodeClient.start({
  workspace: ".",
  mock: true,
  noSession: true,
  noContext: true,
  noMcp: true,
});
try {
  console.log(await client.run("解释 README"));
} finally {
  await client.close();
}
```

可通过 `KRELCODE_PYTHON` 指定能运行 `python -m krelcode` 的解释器；API key
继续通过 `options.env` 或宿主环境注入，不会进入 `argv`。Node 24 可直接运行
`npm test`，测试使用内置 TypeScript stripping；`npm run typecheck` 需要本机
安装开发依赖 `typescript` 与 `@types/node`。
