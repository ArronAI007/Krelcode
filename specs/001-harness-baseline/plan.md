# Implementation Plan: Coding Agent Harness 基线参考架构

**Branch**: `001-harness-baseline` | **Date**: 2025-12-04 | **Spec**: [spec.md](./spec.md)

**Input**: Feature specification from `/specs/001-harness-baseline/spec.md`

## Summary

把"最小可运行的 coding agent harness"定义成一套可审计的参考架构：分层依赖方向、
端口清单、turn 状态机与四阶段契约、上下文装配管线、审批状态机、事件模型、失败语义、
组装根与配置所有权。产物不是新代码，而是 **基线清单 + 契约 + 一致性门禁**，
用于约束 Krelcode 后续演进，也供其他实现对照。

Krelcode 现状：P0 能力已基本具备（mock 端到端闭环、单次授权、检查点恢复、
类型化事件、零运行时依赖），缺的是**基线定义、术语统一、需求到断言的可追溯性**；
另有一批历史遗留的超限文件与文档漂移需要显式登记并下降。

## Technical Context

**Language/Version**: Python 3.11+（参考实现）；架构本身与语言无关

**Primary Dependencies**: 运行时零第三方依赖（`pyproject.toml` → `dependencies = []`）；开发期 `pytest` / `mypy`

**Storage**: 本地文件系统：append-only JSONL 事件日志 + 周期检查点 + 落盘的大工具输出

**Testing**: `pytest`；架构闸门在 `tests/test_architecture.py`、纯度闸门在 `tests/test_contracts_purity.py`、阶段闸门在 `tests/test_turn_phases.py`

**Target Platform**: macOS / Linux 终端优先，可嵌入 SDK 与 Web 前端

**Project Type**: 单仓库、单包（`src/krelcode`），含并列前端与运行时

**Performance Goals**: 基线一致性套件 ≤60s；单 turn 装配开销不随历史线性增长（依赖压缩与缓存前缀）

**Constraints**: 单文件 ≤800 行（新文件）；契约层无 IO；`agent` 与 `runtime` 互不 import；基线只降不升

**Scale/Scope**: 参考实现当前约 1082 个 Python 文件 / 32 万行；P0 基线只覆盖其中一条主链（约 15 个包）

## Constitution Check

`.specify/memory/constitution.md` 仍是未填充模板（占位符 `[PRINCIPLE_1_NAME]` 等），
因此本次以仓库现行硬约束作为门禁，并在 `tasks.md` 中安排一次"批准宪法"任务：

| 门禁 | 来源 | 本计划是否通过 |
|---|---|---|
| 分层白名单 | `tests/test_architecture.py::PACKAGE_ALLOWED_DEPENDENCIES` | 通过：新增产物不引入新依赖边 |
| 契约纯度 | `tests/test_contracts_purity.py` | 通过：基线清单为 TOML，一致性测试只读不写 |
| 阶段声明 | `architecture/turn_phases.toml` + `tests/test_turn_phases.py` | 通过：仅统一术语，不新增跨阶段边 |
| 体积棘轮 | `architecture/baseline.toml` | 通过：不新增超限文件；登记存量下降计划 |
| 零静默异常 | AGENTS.md §3 | 通过：一致性测试失败即失败，无 skip 兜底 |

*设计后复核（Phase 1 结束）*：新增文件仅 5 类（`architecture/harness_baseline.toml`、
`tests/test_harness_baseline.py`、`docs/harness-baseline.md`、`specs/001-*/traceability.md`、
`specs/001-*/contracts/*`），不触碰生产分层，四项门禁仍为通过。

## 参考架构

### 1. 分层与依赖方向

```
L5 入口/前端     cli · tui · webui · headless · sdk · channel
                  只消费事件流；不持有 loop、不直接调用工具
L4 组装根        bootstrap（唯一装配者）
                  读配置、建端口实现、注入；不含业务判断
L3 用例/会话     session（会话状态、命令、恢复、压缩策略）
L2 回合          agent/turn（assemble → model → tool → replay，entry 负责编排）
L1 能力          llm（供应商端口） · tools（注册表与实现） · safety（审批/沙箱） · runtime（进程/调度）
L0 内核/契约     core（事件、消息、token、layout、settings） · contracts（DTO + 纯函数）
```

依赖规则（硬约束，白名单可执行）：

| 规则 | 理由 |
|---|---|
| 只允许向下依赖，禁止反向与跨层回调 | 反向依赖会把 turn 循环和具体执行器焊死 |
| `contracts` 只依赖 `core`，且无 IO / 进程 / 网络 / 线程 / asyncio | 契约必须可在任何宿主中复用与单测 |
| `agent` 不得 import `runtime`，反之亦然 | harness 与执行器必须能独立替换 |
| `tools` 不得 import `agent` / `session` | 工具要能被单独测试与复用 |
| `safety` 不得 import `tools` | 审批策略不能依赖具体工具实现 |
| 只有 `bootstrap` 可以知道所有层 | 组装逻辑集中，便于替换与审计 |

### 2. 端口清单

| 端口 | 调用方 → 实现方 | 契约要点 |
|---|---|---|
| `LLMProvider` | `agent/turn/model` → `llm/providers` | `stream(messages, tools) -> Iterator[LLMEvent]`；统一 finish_reason / usage / tool-call 增量 |
| `ToolRuntime` | `agent/turn/tool` → `tools` | `invoke(ToolSpec, args, ToolContext) -> ToolResult`；错误是结果而非异常 |
| `ApprovalPort` | `agent/turn/tool` → `safety` | `request(action) -> ApprovalDecision`；`consume(grant) -> Consumption` 原子且单次 |
| `EventSink` | 所有层 → `core/events` | `emit(AgentEvent)`；订阅者异常隔离；有界队列 |
| `SessionStore` | `session` → `storage` | append-only 追加、按序加载、写检查点；不含业务规则 |
| `Clock` / `IdSource` | 所有层 → `bootstrap` 注入 | 禁止模块内直接取系统时间与随机数（契约层尤其） |
| `WorkspacePort` | `tools` / `safety` → `core/layout` | 路径解析与工作区边界判定只有一个实现 |
| `ProcessPort` | `tools.run_command` → `core/process` | 超时、输出上限、后台句柄、容错解码 |
| `BudgetPort` | `agent/turn/assemble` → `contracts/budget` | 预留/消费/退回；四类预算统一记账 |

### 3. Turn 状态机

```
                    ┌──────────────────────────────────────────┐
                    v                                          │
 idle ──submit──> assembling ──> calling_model ──no tool──> replaying ──> completed
                    │                  │                        │
                    │                  └──tool calls──┐         │
                    │                                 v         │
                    │                          awaiting_approval│
                    │                                 │ approve │
                    │                                 v         │
                    └──────────────────────────> executing_tool─┘
 任意状态 ──cancel──> cancelling ──> cancelled
 任意状态 ──error───> failed(reason)
```

不变量：

1. `executing_tool` 期间不得并发发起模型调用；
2. `awaiting_approval` 必须可被取消、超时、上游死亡唤醒；
3. `replaying` 是唯一允许写会话状态与检查点的阶段；
4. 进入 `completed` / `failed` / `cancelled` 后不得再产生副作用。

### 4. 四阶段契约

| 阶段 | 输入 | 输出 | 禁止 |
|---|---|---|---|
| `assemble` | 会话状态、任务意图、预算、工具目录 | `PromptSnapshot`（有序片段、工具白名单、意图、预算凭证） | 调用模型、执行工具、写会话 |
| `model` | `PromptSnapshot` | 模型事件流、工具调用、用量 | 执行工具、修改上下文 |
| `tool` | 工具调用、审批决策、预算 | `ToolResult` 列表、审批事件 | 调用模型、改会话历史 |
| `replay` | 工具结果、模型输出 | 新消息、检查点、终止决策 | 副作用、模型调用 |

阶段边界只允许传声明式数据。任何需要"回调进内核"的需求，优先改成事件或端口。

### 5. 上下文装配管线

```
sources(项目规则/技能/记忆/工具输出/历史)
   │  collect：逐源隔离，失败降级为告警事件
   v
normalize → classify(static | session | turn) → budget pack → serialize → cache boundary
```

- **确定性**：同输入同输出；时间、随机、目录遍历顺序必须由调用方注入。
- **稳定前缀**：`static` 片段排在最前，相邻请求保持字节一致，缓存断点落在稳定区末尾。
- **预算策略**：先截断/落盘 `turn` 级内容，再摘要 `session` 级，最后才压缩 `static`；压缩不得静默丢弃用户指令。
- **大输出**：超过阈值落盘，上下文只留摘要 + 引用（路径 + 偏移），引用可被 `read_file` 直接消费。

### 6. 审批状态机

```
requested ──rule match──> auto_allowed
    │
    └──pending──> approved ──reserve──> consumed
            │           └─────────────> released（执行失败/取消）
            ├──> denied
            ├──> expired（超时）
            └──> cancelled（上游死亡）
```

- 默认拒绝；白名单规则必须显式、可审计、可撤销。
- `approved → reserved → consumed` 必须原子；无持久化 store 时用进程内实现，语义不变。
- 迟到的批准不得生效；授权带作用域（工具 + 动作指纹 + 会话）。
- 事件流必须记录"按规则放行"，否则自动允许不可审计。

### 7. 事件模型

| 家族 | 代表事件 | 必备字段 |
|---|---|---|
| run | `RunStarted` / `RunFinished` | run_id、user_input、状态 |
| turn | `TurnStarted` / `TurnCompleted` | turn_id、序号、终止原因 |
| step | `StepStarted` / `StepCompleted` | step、耗时 |
| model | `TextDelta` / `ToolCallReady` / `StreamFinished` | provider、usage、finish_reason |
| tool | `ToolCallStarted` / `ToolCallCompleted` | 工具名、参数摘要、状态、耗时、截断 |
| approval | `ApprovalRequested` / `ApprovalResolved` | 动作摘要、决策、作用域 |
| context | `ContextAssembled` / `ContextWarning` | 片段清单、预算、告警 |
| state | `CheckpointWritten` / `TaskRecovered` | 检查点序号、格式版本 |

规则：不可变值对象；订阅者异常隔离；有界队列 + 可观察丢弃计数；持久化事件可回放渲染。

### 8. 失败、预算与取消语义

1. **禁止静默吞异常**：输入源、后台线程、事件泵失败必须终止前台或产生可见告警。
2. **所有等待有出口**：审批、外部事件、子进程、模型流都必须有超时或上游死亡传播。
3. **结果未知优先于重试**：副作用执行后超时，标记"未知"并进入对账，不自动重试。
4. **预算四账本**：步数、token、墙钟、费用；超限终止原因可区分、可展示。
5. **取消传播**：取消令牌从入口传到 model / tool / approval，任一处忽略取消即为缺陷。

### 9. 组装根与配置所有权

- `bootstrap` 是唯一组装根：读配置 → 建端口实现 → 注入 → 启动入口；不得含业务分支。
- 路径只来自 `core/layout`；配置只来自 `core/settings`（`Settings.from_config`）。
- 禁止 `config.get("x") or {}` + `isinstance` 兜底；缺字段必须在装配期失败并给出字段名。
- 前端只依赖事件与命令契约，不 import `agent/turn` 内部模块。

## Krelcode 实现映射与差距

| # | 基线要求 | 现状证据 | 状态 | 差距 / 动作 |
|---|---|---|---|---|
| G1 | 分层白名单与执行 | `tests/test_architecture.py::PACKAGE_ALLOWED_DEPENDENCIES`；43 个包 | ✅ 满足 | 无需改动；作为基线判据引用 |
| G2 | 契约层纯度 | `tests/test_contracts_purity.py`；`contracts` 仅依赖 `core` | ✅ 满足 | 无 |
| G3 | 四阶段目录与跨阶段边 | `architecture/turn_phases.toml`（assemble/model/tool/replay/entry） | ✅ 满足 | 无 |
| G4 | 阶段术语单一来源（FR-054） | `docs/request-lifecycle.md` §3 已加固定映射表；`AGENTS.md`、`turn_phases.toml` 已指向同一来源；`tests/test_harness_baseline.py` 校验 | ✅ 满足 | 枚举是否收敛留到 P1 评估 |
| G5 | 最小闭环可执行 | `tests/test_e2e_files.py`：`AgentLoop + MockProvider + 真工具`，无网络 | ✅ 满足 | 提升为基线套件的一部分并加入审批场景 |
| G6 | 单次授权与并发消费 | `safety/approval_consumption.py`（reserve/consume/release，状态机） | ✅ 满足 | 补一条基线断言：并发消费仅一个成功 |
| G7 | 检查点恢复与对账 | `session/checkpoint.py`、`session/task_recovery.py`、`bootstrap/.../task_state_guard.py` | ✅ 满足 | 补基线段言：未确认副作用进入待对账 |
| G8 | 类型化事件总线 | `core/events.py`（不可变 dataclass + `EventBus`） | ✅ 满足 | 补订阅者异常隔离的基线断言 |
| G9 | 运行时零第三方依赖 | `pyproject.toml` → `dependencies = []` | ✅ 满足 | 保持；新增依赖需走基线变更 |
| G10 | P0 需求 → 模块 → 测试 的机器可读清单 | `architecture/harness_baseline.toml`（55 条 FR）+ `tests/test_harness_baseline.py` 已落地 | ✅ 满足 | 后续新增需求必须同提交登记 |
| G11 | 每条 P0 需求有可执行断言 | 48 条 P0 全部有真实断言；`test_every_p0_requirement_has_assertion` 守护；仅 FR-037（P1）待补 | ✅ 满足 | 新增 P0 必须同提交补断言 |
| G12 | 文件 ≤800 行 | `architecture/baseline.toml` 存量 20+ 条超限，最大 `runtime/execution/task_runtime.py` 3317 行 | ⚠️ 部分 | 不抬基线；登记下降顺序（先 1446/1331，再 3317） |
| G13 | P0 边界清晰 | `agent/turn` 约 2.3 万行、`contracts` 100+ 模块，无"最小链"标注 | ⚠️ 部分 | 在清单中标注 P0 子系统，非 P0 模块不计入基线套件 |
| G15 | 默认拒绝（FR-023） | 交互式 REPL `review_writes=True`；headless 按 workspace-write 隐式放行写入 | ⚠️ 部分 | 差异登记为 SEC-001，P1 二选一收敛（显式信任边界或默认审批） |
| G14 | 文档与行为同步 | 术语与失效路径已修正（`ui/command_dispatch.py`、`agent/turn/entry/*`）；`CONFIG.md` 113KB 仍无索引；尚无"文档引用路径必须存在"的断言 | ⚠️ 部分 | 加文档索引；T047 补路径校验断言 |

> 结论：**不需要重写**。G1–G10 已满足，主要工作是 G11（可执行追溯补全）、
> G14（文档索引与路径校验）、G12/G13（存量债务显式化与下降）。

## 分期

| 阶段 | 范围 | 验收 |
|---|---|---|
| **P0（本次）** | 基线清单、一致性套件、术语统一、追溯矩阵、宪法批准 | SC-001/003/007/008 可验证；基线套件 ≤60s |
| **P1** | 上下文预算与压缩断言、恢复对账断言、审批并发断言、文档索引 | SC-004/005 可验证 |
| **P2** | 超限文件下降、provider/tool 扩展成本度量、第二前端回放验证 | SC-006 可验证 |

不在本期：沙箱矩阵、MCP 生态、子代理/团队编排、长期记忆、Web 控制台、企业策略。

## Project Structure

### Documentation (this feature)

```text
specs/001-harness-baseline/
├── plan.md                 # 本文件
├── spec.md                 # 需求与验收
├── research.md             # 关键决策与备选
├── data-model.md           # 实体、字段、不变量
├── quickstart.md           # 对照任意实现的 12 步验证
├── traceability.md         # FR → 模块 → 测试 → 状态
├── contracts/
│   ├── turn-loop.md        # 四阶段契约
│   ├── ports.md            # 端口签名与依赖方向
│   ├── events.md           # 事件分类与必备字段
│   └── tool-and-approval.md# 工具声明与审批状态机
├── checklists/
│   └── requirements.md     # 规格质量清单
└── tasks.md                # 由 $speckit-tasks 生成
```

### Source Code (repository root)

```text
src/krelcode/
├── core/            # 事件、消息、token、layout、settings（零上行依赖）
├── contracts/       # DTO + 纯函数（只依赖 core）
├── llm/             # Provider 端口与适配器
├── tools/           # 注册表与内置/扩展工具
├── safety/          # 审批、沙箱、凭据、egress
├── agent/turn/      # assemble | model | tool | replay | entry
├── session/         # 会话状态、命令、恢复
├── runtime/         # 进程、任务、环境、调度
├── bootstrap/       # 唯一组装根
└── ui/ webui/ channel/ entrypoints/   # 并列前端

architecture/
├── harness_baseline.toml   # 新增：P0 需求 → 模块 → 测试
├── baseline.toml           # 体积/环/动态导入棘轮
└── turn_phases.toml        # 四阶段与跨阶段边

tests/
└── test_harness_baseline.py  # 新增：基线一致性套件
```

**Structure Decision**: 沿用单仓库单包结构。新增产物只有两类：`architecture/harness_baseline.toml`
（机器可读清单）与 `tests/test_harness_baseline.py`（一致性断言）；其余为 `specs/` 下的设计文档。
不新增生产包、不改变现有依赖方向。

## Complexity Tracking

| 需要解释的复杂度 | 为什么需要 | 更简单的替代为什么不可行 |
|---|---|---|
| 四阶段 + 入口编排，而非单文件主循环 | 阶段边界是可测试、可替换、可审计的最小单位 | 单文件循环无法对"装配错误/工具错误/回放错误"分别断言，也无法阻止跨层依赖 |
| 端口 + 纯契约层 | 让 provider、工具、前端、存储可独立替换 | 直接调用具体实现会把模型 wire 格式与沙箱细节泄进内核 |
| 事件流作为唯一真相 | 多前端（TUI/Web/SDK/审计）共享一套语义 | 各前端各自读内部状态会立刻分叉，且无法回放 |
| 基线清单 + 一致性测试 | 架构文档会漂移，只有可执行断言能阻止回退 | 仅靠文档评审在 30 万行规模上不可持续 |
