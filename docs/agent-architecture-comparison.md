# Krelcode 与 Claude Code Agent 架构差异对比分析

> **报告元信息**
>
> - **分析时点**：2026-12-23
> - **资料版本**：Krelcode 以本仓库当前工作树（HEAD `012-agent-architecture-comparison`）的源码与文档为准；
>   Claude Code 以截至本时点的公开文档与公开行为观测为准（无源码可读）。
> - **时效边界声明**：本报告结论绑定上述分析时点与资料版本。Claude Code 为闭源且迭代较快，
>   其机制的公开描述可能在后续版本变化；Krelcode 侧结论随仓库代码演进可能需要复核。本报告不承诺跨版本持续有效。
> - **证据标注约定**：Krelcode 侧给出仓库相对路径（可附符号名）；Claude Code 侧每条陈述标注
>   `证据：公开资料 / 行为观测 / 推断 | 置信度：高 / 中 / 低`，判定标准见文末「证据与置信度说明」。

## 总体结论摘要

1. **骨架同源、边界不同**：两者都是"LLM 主循环 + 工具执行 + 上下文管理 + 安全审批"的 coding agent，
   Krelcode 侧在 `ARCHITECTURE.md` §1 已明确总结这一收敛模式；差异集中在**阶段显式化程度**与
   **执行器/前端解耦程度**：Krelcode 把一次 turn 拆成显式目录阶段与五阶段事件枚举并做成可执行棘轮，
   Claude Code 的公开行为呈现为更紧凑的 REPL → QueryEngine 六步链。
   （Krelcode 侧：`docs/request-lifecycle.md`；Claude Code 侧：`ARCHITECTURE.md` §8 二手对照 + 公开资料）
2. **Krelcode 更"框架化"**：分层依赖白名单、契约纯度、单一组装根、基线棘轮全部由测试守护
   （`tests/test_architecture.py`、`tests/test_contracts_purity.py`），并显式分离 `agent`（harness）
   与 `runtime`（执行器），后者是 Claude Code 公开架构中不存在的独立层。
   （Claude Code 侧：`证据：推断 | 置信度：中`——公开资料未展示等价的分层闸门）
3. **Claude Code 更"产品化"**：权限模式、hooks、skills、MCP、subagent、斜杠命令围绕单一 CLI 产品
   打包，公开文档以用户可见开关为主，而非内部可替换端口。
   （`证据：公开资料 | 置信度：高`）
4. **安全形态相近、强度来源不同**：两者都有权限模式 + 审批 + OS 级沙箱方向；Krelcode 额外把
   单次授权消费、企业策略优先于用户配置、egress 授权做成代码级不变量（宪法原则 V 的"失败可见"），
   这些细节在 Claude Code 侧公开程度较低。
   （Krelcode 侧：`src/krelcode/decision/agent/turn/tool/approval_runtime.py`；Claude Code 侧：`证据：推断 | 置信度：低`）

## 维度一：主循环与阶段划分

| Krelcode 实现 | Claude Code 对应机制 | 差异性质 | 影响 |
|---|---|---|---|
| 目录四阶段 `agent/turn/{assemble,model,tool,replay,entry}/`，与 `LoopPhase` 五阶段（prepare/model/act/observe/verify）固定映射（`src/krelcode/contracts/loop.py::LoopPhase`、`architecture/turn_phases.toml`、`docs/request-lifecycle.md` §3） | REPL 六步链路：组装请求并分流命令 → 注入 tools 并发起流式调用 → 流式解析 tool_use → 分发执行 → 回填 tool_result → REPL 消费事件继续循环（`ARCHITECTURE.md` §8 二手对照；`证据：推断 | 置信度：中`） | 刻意分歧（粒度） | Krelcode 把"阶段归属"做成可执行契约，新增模块必须登记到阶段目录，换来可审计性；Claude Code 链路更短更紧凑，外部不可见其内部阶段名 |
| `TurnLoopRunner` 驱动显式五阶段，带终止原因枚举 `LoopTerminationReason`（`src/krelcode/decision/agent/turn/replay/loop_runner.py`、`src/krelcode/contracts/loop.py`） | 公开行为：达到最大步数/用户中断/请求完成时退出循环；未公开内部终止原因分类（`证据：推断 | 置信度：中`） | 刻意分歧 | Krelcode 的终止原因可被观测、审计与测试（`docs/agent-observability.md`）；Claude Code 终止语义对用户更透明为 UI 行为 |
| `AgentLoop` 只做编排，机制在 `ModelTurnExecutor` / `ToolBatchExecutor` / `AcceptanceEvaluatorPort`（`src/krelcode/decision/agent/turn/entry/loop.py` 文档串） | 单一 QueryEngine 承载请求装配与流式循环（`ARCHITECTURE.md` §8；`证据：公开资料 | 置信度：高`：Claude Code 公开可见为单一 CLI 循环） | 一致（骨架） | 两者都把"一次模型调用"与"工具批执行"分开；差异只在是否显式命名端口 |
| 验收门 + 验证链在 verify 阶段执行（`src/krelcode/decision/agent/turn/assemble/acceptance.py`、`src/krelcode/decision/agent/turn/replay/verification_chain.py`） | 公开资料未展示独立的验收/验证阶段，完成判定直接由模型回复与工具结果驱动（`证据：推断 | 置信度：中`） | 刻意分歧 | Krelcode 支持契约化验收与部分交付（`PARTIAL_DELIVERY`）；Claude Code 换取更低延迟与更简单的心智模型 |

## 维度二：工具池与并发执行

| Krelcode 实现 | Claude Code 对应机制 | 差异性质 | 影响 |
|---|---|---|---|
| 每轮动态 `TurnToolPool` 按权限模式、运行模式、功能开关、MCP 健康、禁用列表与 TurnIntent 生成本轮边界，schema 与执行共用同一池（`src/krelcode/decision/agent/turn/tool/tool_pool.py`） | 工具集为内置工具（Read/Edit/Bash/Glob/Grep/WebFetch 等）+ MCP 工具，按权限模式过滤；schema 与执行共用工具定义（`证据：公开资料 | 置信度：高`） | 一致 | 两者都避免"只隐藏 schema、仍能执行"的边界漏洞；Krelcode 把过滤因子显式列清单 |
| 流式工具调度器 `StreamingToolExecutor`：连续只读并发，mutating/未知工具作为 barrier 串行，结果按原 index 保序（`src/krelcode/decision/agent/turn/tool/streaming_tools.py`） | 流式解析 tool_use 并在完整时启动；公开行为呈现只读工具并发、写工具串行（`证据：公开资料 | 置信度：中`） | 一致 | 并发策略同构；Krelcode 额外把"barrier 之后必须等待"写成显式调度不变量 |
| 执行路由 `ExecutionRuntimeRouter` 按 `ToolIntent.runtime` 分到 Local/MCP/Sandbox/Remote 四类 runtime（`src/krelcode/execution/tools/runtime/router.py`） | 工具执行以本地进程 + MCP 客户端为主，未见公开的"多 runtime 路由"概念（`证据：推断 | 置信度：中`） | 刻意分歧 | Krelcode 支持远程执行器与能力边界（`ARCHITECTURE.md` §18）；Claude Code 保持单一本地执行面，降低部署复杂度 |
| 工具注册表 `ToolRegistry` 管理执行实例、描述符与统一 `ToolPromptSpec`；内置工具含 `check_syntax`/`find_refs`/`repo_map`/`migration_*` 等（`src/krelcode/execution/tools/registry.py`、`src/krelcode/execution/tools/builtin/`） | 内置工具集偏精简，强调 Bash 与文件编辑的原语组合（`证据：公开资料 | 置信度：高`） | 刻意分歧 | Krelcode 走"能力细分 + 可治理目录"；Claude Code 走"原语少而通用"，依赖 shell 与 MCP 补齐 |
| 工具调用有 `hold`/等待执行策略 `decide_wait_execution`（`src/krelcode/decision/agent/turn/tool/waiting_policy.py`） | 公开资料未见对"等待类调用"的独立执行策略（`证据：推断 | 置信度：低`） | 缺失/未公开 | Krelcode 把长等待纳入统一等待与超时出口（宪法原则 V）；对比时按"未公开"处理，不作为缺陷 |

## 维度三：上下文与记忆装配

| Krelcode 实现 | Claude Code 对应机制 | 差异性质 | 影响 |
|---|---|---|---|
| `ContextAssembler` 收集 `ContextSource`，按 `CATEGORY_ORDER` 排序、隔离异常、计算 cache 边界并产出 provider 绑定消息（`src/krelcode/decision/agent/context/context_assembler.py`、`src/krelcode/decision/agent/context/context_contracts.py`） | 系统提示词 + 项目上下文（`CLAUDE.md` 分层与 @import）+ git 状态 + 目录信息在请求前注入（`证据：公开资料 | 置信度：高`；`ARCHITECTURE.md` §4） | 一致 | 两者都做"请求级装配"；Krelcode 把装配器做成端口 + 确定性排序，便于测试与替换宿主 |
| 确定性 microcompact（零 LLM、零 IO）与结构化 compaction 生命周期（`src/krelcode/decision/agent/context/tool_microcompact.py`、`src/krelcode/decision/agent/context/compaction_lifecycle.py`） | 自动压缩 + `/compact` 手动压缩，接近预算时压缩旧对话（`证据：公开资料 | 置信度：高`） | 刻意分歧 | Krelcode 先做零成本确定性压缩再付 LLM 摘要（`docs/context-and-memory.md`），Claude Code 以用户可见指令 + 自动压缩为主 |
| 分层记忆经统一 Evidence 通道渲染注入（`src/krelcode/decision/agent/context/memory_context_render.py`、`src/krelcode/decision/agent/context/context_source.py`） | `CLAUDE.md` 文件记忆体系 + 自动记忆（公开资料提到会话/项目记忆由文件承载；项目级记忆机制细节见公开文档）（`证据：公开资料 | 置信度：中`） | 刻意分歧 | Krelcode 有 user/project/session 三级结构化记忆（`docs/memory-architecture.md`）；Claude Code 以文件可读可版本化为核心卖点，跨工具共享更自然 |
| 上下文检查点/恢复：`context_checkpoint_coordinator.py`、`context_checkpoint_restore.py`、`rehydrate` 路径（`src/krelcode/decision/agent/context/`） | 会话 `--resume` / `--continue` 与对话历史恢复（`证据：公开资料 | 置信度：高`） | 刻意分歧 | Krelcode 把上下文状态当可恢复检查点（含 workspace 版本），比单会话恢复更重；代价是模块数量与维护面 |

## 维度四：审批与沙箱安全链

| Krelcode 实现 | Claude Code 对应机制 | 差异性质 | 影响 |
|---|---|---|---|
| 权限模式表 `DEFAULT_PERMISSION_MODES`：默认 / Plan / 其他模式，按 rank 做 `narrow` 只缩不放（`src/krelcode/contracts/security_modes.py`） | 权限模式：default / acceptEdits / plan / bypassPermissions（`--dangerously-skip-permissions`）（`证据：公开资料 | 置信度：高`） | 一致 | 两者都以"模式 + 规则"控制副作用；Krelcode 把模式表放进 `contracts/` 并可被企业策略收窄 |
| `SandboxPolicy`：只读放行、写工具路径约束、`run_command` 按 `core/commands.py` 风险分级 DENY/ALLOW/ASK、未知工具保守 ASK（`src/krelcode/execution/safety/policy.py`） | 工具调用前询问用户审批；bash 命令可被规则/设置放行（权限设置 allow/deny 规则）（`证据：公开资料 | 置信度：高`） | 一致 | 两者都采用"风险分级 + 询问"；Krelcode 把未知工具默认 ASK 写成策略代码 |
| 单次授权不可重放：`ApprovalGrant` 单次消费，持久化 store 不可用时退化为进程内 `reserve/settle`，终态不可逆（`src/krelcode/decision/agent/turn/tool/approval_runtime.py`、`docs/approval-chain.md`） | 公开资料未展示"授权一次性消费"的存储不变量（`证据：推断 | 置信度：低`） | 缺失/未公开 | Krelcode 把审批链当不变量并配测试；Claude Code 侧重交互体验，内部持久化语义未公开 |
| OS 级沙箱：Seatbelt / bubblewrap(Landlock) 后端，降级发 `SandboxDegraded` 事件，显式指定不可用则 fail-closed（`src/krelcode/execution/safety/sandbox.py`、`src/krelcode/execution/safety/sandbox_degradation.py`） | 提供操作系统级沙箱能力（macOS Seatbelt / Linux bubblewrap）与沙箱设置（`证据：公开资料 | 置信度：中`） | 一致 | 技术路线相同；Krelcode 额外把"降级必须可见"做成事件与测试（`tests/test_sandbox_degradation.py`） |
| 任务级 egress 授权 `safety/egress.py`、企业策略在审批前生效、合规审计 hash-chain（`src/krelcode/execution/safety/egress.py`、`src/krelcode/decision/governance/`、`docs/mcp-security.md`） | 公开资料未见同等的任务级出网授权与企业策略优先层（`证据：推断 | 置信度：中`） | 刻意分歧 | Krelcode 面向企业合规（OIDC、managed policy、审计）；Claude Code 面向单用户/团队开发体验 |

## 维度五：扩展生态（MCP / Skills / Hooks / Plugins）

| Krelcode 实现 | Claude Code 对应机制 | 差异性质 | 影响 |
|---|---|---|---|
| `HookPort` + `hooks.py`：TOML 配置驱动、生命周期触发（`pre_tool_use`/`post_tool_use`/`pre_compact`/`session_start`/`user_prompt_submit` 等）、结构化 stdin/stdout 决策、LLM 不可注册钩子（`src/krelcode/hooks.py`） | hooks 事件：`PreToolUse`/`PostToolUse`/`UserPromptSubmit`/`Stop`/`SubagentStop`/`Notification`/`PreCompact`/`SessionStart`/`SessionEnd`，命令在 `.claude/settings.json` 配置（`证据：公开资料 | 置信度：高`） | 一致 | 事件集高度重合；Krelcode 更强调"钩子只能由用户定义"的安全模型与净化环境变量 |
| `SkillManager`（文件系统发现、渐进加载、资源访问、release/package 清单）（`src/krelcode/execution/skills/`、`docs/` 无单独文档） | Agent Skills：`.claude/skills/*/SKILL.md`，渐进披露（名称/描述先入提示词，需要时读正文）（`证据：公开资料 | 置信度：高`） | 一致 | 目录形态与渐进披露理念一致；Krelcode 增加 release/package 与缓存管理 |
| `MCPSupervisor`：配置 diff 热重载、断线重启并重注册工具、工具名前缀 `<server>__`、单服务器失败不阻断其他（`src/krelcode/execution/mcp/supervisor.py`、`docs/mcp-security.md`） | MCP 支持 stdio/SSE/HTTP、`.mcp.json` 与 `claude mcp add` 管理；服务器健康与重启行为公开资料较少（`证据：公开资料 | 置信度：高`（协议支持）；`证据：推断 | 置信度：中`（热重载细节）） | 一致/刻意分歧 | 协议层一致（都接 MCP 生态）；Krelcode 将热重载、健康状态与安全边界（OAuth、egress）显式化 |
| `PluginManager`：发现/签名/依赖/integrity/semver、组件注册表（`src/krelcode/execution/plugins/`、`src/krelcode/execution/plugins/integrity.py`） | Plugins 市场（`/plugin`、marketplace 清单 `plugin.json`，打包 commands/agents/skills/hooks/MCP）（`证据：公开资料 | 置信度：高`） | 一致 | 两者都把插件当多组件打包单元；Krelcode 侧重完整性与依赖治理，Claude Code 侧重分发生态 |
| 斜杠命令与 UI 控制面分离：命令不进模型（`src/krelcode/state/session/commands/registry.py`、`docs/request-lifecycle.md` §2） | 斜杠命令（`/help`、`/compact`、`/mcp`、`/agents`、`.claude/commands/*.md` 自定义）（`证据：公开资料 | 置信度：高`） | 一致 | 两者都保证控制面不污染模型上下文；Krelcode 增加 COMMAND/UI/CONTROL/PROMPT 分类路由 |

## 维度六：子代理与多任务编排

| Krelcode 实现 | Claude Code 对应机制 | 差异性质 | 影响 |
|---|---|---|---|
| 子代理拥有独立 `AgentLoop`、history、`ToolRegistry` 与 child `EventBus`，共享父 provider/工作区/审批策略；Pause 协作式、Kill 取消 Task、sidechain 独立落盘（`src/krelcode/scheduling/subagent/manager.py`） | Task 工具派生 subagent（独立上下文窗口）、`/agents` 定义（`.claude/agents/*.md`）、`SubagentStop` hook（`证据：公开资料 | 置信度：高`） | 一致 | 隔离方式同构（独立上下文 + 共享工作区） |
| 委托准入策略 `DelegationContract` / `delegation_policy.py` 做保守准入，`assert_no_nesting` 拒绝嵌套子代理（`src/krelcode/scheduling/subagent/delegation_policy.py`、`src/krelcode/scheduling/subagent/limits.py`） | 公开资料未描述委托准入策略与嵌套限制规则（`证据：推断 | 置信度：低`） | 刻意分歧 | Krelcode 把"该不该派生子代理"做成运行时准入；Claude Code 依赖模型自主决定 |
| 任务运行时 `LocalTaskRuntime` 统一持有任务身份、生命周期、租约、并发上限、超时、取消、检查点与恢复（`src/krelcode/scheduling/runtime/execution/task_runtime.py`、`docs/request-lifecycle.md` §1） | 公开行为呈现单会话顺序 turn 调度；多任务并发语义未公开（`证据：推断 | 置信度：中`） | 刻意分歧 | Krelcode 把物理执行抽成可替换 runtime 并有持久化恢复；Claude Code 保持单会话模型，降低复杂度 |
| 编排并发旋钮：`runtime.max_concurrency`（默认 2）+ `max_subagents`（默认 8）+ 总量天花板 `max_orchestration_concurrency`（默认 0 不限，子代理让路给任务）（`ARCHITECTURE.md` §25、`src/krelcode/scheduling/runtime/orchestration/limiter.py`、`src/krelcode/scheduling/runtime/capacity.py`） | 公开资料未见可配置的并发旋钮，子代理并发行为按实现内部处理（`证据：推断 | 置信度：低`） | 刻意分歧 | Krelcode 支持多会话/多任务共享容量与背压；Claude Code 无此公开配置面 |
| 环境池与工作区版本/租约资源（`src/krelcode/scheduling/runtime/execution/resources.py`、`src/krelcode/scheduling/subagent/workspace_version.py`） | 公开资料未展示环境池/租约概念（`证据：推断 | 置信度：低`） | 缺失/未公开 | Krelcode 的并发正确性依赖租约与 fencing；Claude Code 无对应公开机制 |

## 借鉴建议

> 说明：以下建议仅存在于本报告内，**不落成待办或任务文件**；是否实施由后续独立规格决定。
> 每条建议均给出与 Krelcode 宪法五原则（分层依赖 / 契约纯净 / 单一组装根 / 基线棘轮 / 失败可见）的兼容性判断。

| 建议内容 | 引入理由 | 代价 | 原则兼容性 | 是否属刻意分歧 |
|---|---|---|---|---|
| 1. 在对外文档中提供"用户可见的机制总览页"（权限模式/钩子/skills/子代理一页速查），与内部 `ARCHITECTURE.md` 分开 | Claude Code 生态的优势之一是公开文档面向用户而非维护者；Krelcode 现有 `docs/` 偏内部契约（`docs/` 列表 20+ 篇多为机制细节） | 新增文档维护面，需随代码更新 | 兼容（纯文档，不触碰分层/契约/组装根/基线/失败可见） | 否 |
| 2. 为 hooks 事件表补一份"事件 → 触发点 → 变量"的公开对照文档（`src/krelcode/hooks.py` 已支持 `pre_tool_use`/`post_tool_use`/`pre_compact` 等） | Claude Code `PreToolUse` 等 hook 生命周期是公开契约；Krelcode hooks 能力已存在但对照表停留在代码注释 | 需与 `hooks.py` 的 `HOOK_KINDS`/变量常量保持同步 | 兼容（文档+可能新增只读视图，不新增跨层边） | 否 |
| 3. 保持子代理隔离与委托准入现状，不引入"嵌套子代理" | Claude Code 侧子代理也以单层 Task 派生为主（公开资料），Krelcode 的 `assert_no_nesting` 与 `DelegationContract` 防止失控爆炸 | 无（拒绝变更即零代价） | 兼容（维持现有契约与棘轮） | 是（刻意分歧，不照搬"更自由派生"） |
| 4. 不把 Krelcode 的 `runtime` 层合并进 `agent`（对照 Claude Code 的单循环产品形态） | 宪法原则 I/III 要求 harness 与执行器分离、单一组装根；合并会破坏可执行依赖闸门 | 若照搬会重写分层与门禁 | 冲突（违反原则 I、III） | 是（刻意分歧，不照搬） |
| 5. 借鉴 Claude Code 的"文件可读可版本化"记忆卖点，在 `docs/context-and-memory.md` 增补"记忆即文件、可审计"的分层导出说明（Krelcode 记忆已由 `agent/context/memory_context_render.py` 经 Evidence 通道渲染） | 降低用户理解记忆机制的门槛，便于跨工具共享（`docs/agent-memory-landscape.md` 指出本地 Markdown 共享是趋势） | 文档工作量；需说明与结构化记忆的边界 | 兼容（文档说明；若扩展导出能力需走 contracts 端口并过契约纯度闸门） | 否 |
| 6. 为权限模式补一个"从用户视角的一句话对照表"（`contracts/security_modes.py` 的 `DEFAULT_PERMISSION_MODES` 已有 label/rank/order，可直接文档化） | Claude Code 权限模式命名直观易传播；Krelcode 模式表已有中英文 label | 仅文档，需同步模式表变更 | 兼容（不新增 IO 或依赖边） | 否 |

## 证据与置信度说明

### 置信度三级判定标准

| 等级 | 判定标准 |
|---|---|
| 高 | 公开文档或公开行为观测有明确描述，可直接引用；Krelcode 侧为仓库源码/文档直接可见的事实 |
| 中 | 多个二手来源一致（含本仓库既有对照材料 `ARCHITECTURE.md` §6 §8、`docs/introduction.md`）；或公开资料间接支持 |
| 低 | 单一推测，或仅由一手侧缺失推出的结论 |

### 标注格式

- Krelcode 侧：仓库相对路径（可附 `::符号名`），例如 `src/krelcode/contracts/loop.py::LoopPhase`。
- Claude Code 侧：`证据：公开资料 / 行为观测 / 推断 | 置信度：高 / 中 / 低`。
- 仓库既有对照材料（`ARCHITECTURE.md` §6 §8、`docs/introduction.md`）一律视为**二手来源**，不作高置信度依据。

### 事实与推断的区分

- 标注 `证据：公开资料` 或给出 Krelcode 源码路径的陈述为**事实**；
- 标注 `证据：推断` 的陈述为**推断**，使用非确定性表述；
- 标注 `未公开`/`缺失` 的行表示该维度在对应一侧无公开或代码证据，不作缺陷判定。

## 文档偏差条目

核对 Krelcode 现有文档与实际代码，未发现实质性事实冲突；以下为措辞简化条目（以代码为准）：

| 文档位置 | 偏差 | 实际（代码口径） |
|---|---|---|
| `AGENTS.md` §0 导览："一次 turn 的四阶段（装配 → 模型 → 工具 → 回填）" | 将 `replay` 简化为"回填" | `replay` 阶段含结果应用、中间件提交、验收、进度与停滞恢复（`architecture/turn_phases.toml`、`docs/request-lifecycle.md` §3） |
| `ARCHITECTURE.md` §8 表头为"Claude Code REPL 六步对齐" | 为二手对照，非 Claude Code 官方文档引用 | 本报告中相应条目按二手来源降级为置信度 `中` |

## 附录：对照 Claude Code 的优化建议（优先级与取舍）

> 结论：Krelcode 需要优化，但重点不在“补齐 Claude Code 的能力面”，而在“把已有能力
> 更好地递给用户，并盯住复杂度增长”。以下按“应补 / 不该照搬 / 真正的风险”三类给出。

### A. 应补的（相对 Claude Code 的用户可见短板）

| 优先级 | 优化点 | 证据 | 性质 |
|---|---|---|---|
| P0 | 面向用户的公开文档层：5 分钟上手、权限模式一览、hooks 事件表、skills 用法 | `docs/` 已有 20+ 篇，但多为内部机制/契约说明；Claude Code 文档面向用户（`证据：公开资料 \| 置信度：高`）。可对照 `src/krelcode/contracts/security_modes.py`（模式表）、`src/krelcode/hooks.py`（事件表）已有可文档化的定义 | 应补 |
| P0 | 记忆“文件可读可导出”：把结构化记忆/auto memory 输出为可读 Markdown，支持跨工具共享 | 现有记忆经 `src/krelcode/decision/agent/context/memory_context_render.py` 的 Evidence 通道渲染，缺面向用户的文件化出口；`docs/agent-memory-landscape.md` 指出本地 Markdown 共享是趋势 | 应补 |
| P1 | 默认体验收敛：默认角色/工具面/提示词保持克制，减轻“框架感” | 内置工具 24 个（`src/krelcode/execution/tools/builtin/`），预加载已收窄到 8 个 `CORE_TOOLS`（`src/krelcode/execution/tools/catalog_profiles.py`）；子代理内置 7 类（`src/krelcode/scheduling/subagent/builtin_agents.py`），默认路径应保持简单 | 应补 |
| P1 | 可量化门槛：把用户端到端延迟/开启成本纳入现有 `benchmarks/` | `benchmarks/` 现有 `coding_tasks.toml`、`deepseek-live.toml` 等离线任务 | 应补 |
| P2 | 扩展分发生态（市场/一键安装） | `src/krelcode/execution/plugins/` 有签名、依赖、完整性与 manifest，但缺 Claude Code marketplace 式分发渠道（`证据：公开资料 \| 置信度：高`） | 看定位，非必须 |

### B. 不该照搬的（Krelcode 的刻意分歧）

| 差异 | 为什么保留 |
|---|---|
| 不合并 `agent`（harness）与 `runtime`（执行器） | 宪法原则 I/III；Claude Code 无需承担多前端与持久化恢复 |
| 不放弃显式四/五阶段 turn 与阶段棘轮 | 换来可审计、可观测、可测试（`architecture/turn_phases.toml`、`docs/request-lifecycle.md` §3） |
| 不放开子代理嵌套 | `src/krelcode/scheduling/subagent/limits.py::assert_no_nesting` 是防失控护栏 |
| 不简化审批链/单次授权消费 | 宪法原则 V“失败可见”，`src/krelcode/decision/agent/turn/tool/approval_runtime.py` 是安全不变量 |

### C. 真正的风险：复杂度本身

- 现状：`src/krelcode` 约 **1179 个 Python 文件、33 万行**，`tests/` 约 **435 个测试文件**；
  单文件 800 行硬上限已逼出“`manager.py` 到 823 行登记上限，新逻辑必须落新模块”的
  注释（`src/krelcode/scheduling/subagent/orchestration.py`）。
- 对照：Claude Code 走“少量通用原语 + shell/MCP 补能力”的路线（`证据：公开资料 | 置信度：高`），
  维护面小得多。
- 建议：把“**模块数/抽象层数的增长率**”当作与文件行数同级的棘轮来盯；
  新增能力先回答“是否必须新包/新端口层”，而不是继续加模块。

### D. 建议执行顺序

1. **P0**：用户文档层 + 记忆文件化出口（成本低、收益直观、不触碰架构棘轮）。
2. **P1**：把交互延迟/开启成本纳入 `benchmarks/`，再收敛默认工具面与默认子代理路径。
3. **P2**：视产品定位再考虑扩展分发生态；复杂度增长率先行治理。
