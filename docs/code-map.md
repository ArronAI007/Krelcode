# 代码地图：比照 Pi 的三支柱边界

Pi 的清晰度来自三块**单向依赖**的包：`pi-ai`（模型接入）、`pi-agent-core`（agent loop）、
`pi-coding-agent`（coding 执行）。Krelcode 不需要照搬拆包与进程边界（我们有 `runtime`、
多前端、契约纯度与可恢复任务），但可以保持同样的**认知模型**：先认支柱，再认依赖方向。

## 1. 三支柱映射

| Pi 概念 | Krelcode 对应目录 | 职责 |
|---|---|---|
| `pi-ai` | `src/krelcode/llm/`（可选外层 `gateway/llm*.py`） | 模型 Provider 协议、OpenAI/Anthropic/Gemini 适配、流式/SSE、缓存协商、错误分类、Provider registry |
| `pi-agent-core` | `src/krelcode/agent/` + `core/` + `contracts/` | turn loop 四阶段/五阶段、上下文装配、提示词、工具调度、验收；`core/` 零上行依赖；`contracts/` 只放 DTO 与纯函数 |
| `pi-coding-agent` | `src/krelcode/tools/` + `safety/` + `runtime/` + `session/` + `subagent/` + `mcp/` + `skills/` + `plugins/` | 文件/shell/编辑等 coding 工具、审批与沙箱、任务运行时与恢复、会话/记忆、扩展生态 |
| 组装根（Pi 的 CLI 包） | `src/krelcode/bootstrap/` | 唯一装配根：把 LLM、工具、安全、运行时、前端接到 `AgentLoop` |
| 前端/接入 | `ui/`、`webui/`、`web/`、`channel/`、`daemon/`、`sdk.py`、`entrypoints/` | 只消费事件/命令契约，不持有 `AgentLoop` 内部 |

## 2. 依赖方向（由 `tests/test_architecture.py` 强制）

```text
core  ←  contracts  ←  llm / safety / tools / session / agent / runtime / ...
agent 只允许 import: contracts, core, llm（+ 历史遗留 tools/safety 见 §4）
runtime 不 import agent；agent 不 import runtime；bootstrap 可 import 一切
```

新增能力时按层落点：

| 能力 | 应落位置 | 不应落位置 |
|---|---|---|
| 新模型/流式协议 | `llm/providers/` | `agent/` |
| 新 turn 阶段语义 | `agent/turn/<phase>/`（并登记 `architecture/turn_phases.toml`） | `runtime/` |
| 新工具/命令 | `tools/builtin/` 或 `plugins/` | `agent/` |
| 新权限/沙箱规则 | `safety/` | `tools/` |
| 新调度/恢复语义 | `runtime/` | `agent/` |
| 新端口/DTO | `contracts/`（纯 DTO，无 IO） | 任何带 IO 的包 |
| 跨组件接线 | `bootstrap/` | 下游包互相 new |

## 3. 接口面与可维护性约定

- **每个目录只暴露一个公共面**：跨包 import 优先走 `contracts/` 或包 `__init__.py` 的公开符号；
  禁止"再导出层"（宪法原则 I）。
- **端口在 contracts，实现由 bootstrap 注入**：`LLMProvider`、`ApprovalPolicy`、`Tool`、`RuntimeTaskRuntimePort`、
  `EventBus`、`ContextSource` 等。
- **可执行约束**：依赖白名单、契约纯度、turn 阶段、文件体积、复杂度、`[pillar_edges]` 都只降不升。

## 4. 当前遗留债务：agent → tools/safety

`tests/test_architecture.py::PACKAGE_ALLOWED_DEPENDENCIES` 仍允许 `agent -> tools/safety`，
现状为 `agent_tools_imports = 13`、`agent_safety_imports = 17`（计数口径：AST 项目 import 语句），
由 `architecture/baseline.toml` 的 `[pillar_edges]` 棘轮冻结（只降不升）。

迁移路线（对齐 pi-agent-core 的"只认端口"）：

1. **已完成**：用 `[pillar_edges]` 棘轮冻结存量，禁止新增；并把纯通用助手
   `tools/prompt.py`、`tools/schema.py`、`tools/fsutils.py` 下沉到 `core/`
   （`core/tool_prompt.py`、`core/tool_schema.py`、`core/fsutils.py`），
   agent→tools 计数从 24 降到 13；
2. **Phase 2**：把 agent 直接引用的具体符号逐类换成 `contracts/` 端口
   （`ToolRegistryPort`、`ApprovalPolicyPort`、`ToolDefinitionTrustPort`、
   `ExecutionRuntimeRouterPort`、权限模式表等），由 `bootstrap` 注入；
3. **Phase 3**：迁完一类就在同一提交下调 `[pillar_edges]` 对应计数，直至删除该段；
4. **不要**为了"像 Pi"把 `agent`/`runtime` 拆成新包（受 `[complexity]` 模块/包计数棘轮约束），
   也不要把 coding 能力塞进 `agent`。

## 5. 一句话

**认三支柱（llm / agent / coding-execution），守单一依赖方向，跨支柱只走 contracts 端口与 bootstrap 装配。**
