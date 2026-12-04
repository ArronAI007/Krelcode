# Krelcode Constitution

本宪法定义 Krelcode 仓库不可协商的工程原则。操作性细节（命令、检查清单、常见坑）
仍以 [`AGENTS.md`](../../AGENTS.md) 与 [`docs/architecture-maintenance.md`](../../docs/architecture-maintenance.md)
为准；两者冲突时，以本文件的原则为准，并应尽快修正 AGENTS.md。

## Core Principles

### I. 分层依赖只向下（NON-NEGOTIABLE）

模块只能依赖同层或更低层。`core` 零上行依赖；`contracts` 只依赖 `core`；
`agent` 与 `runtime` 互不 import；`tools` 不依赖 `agent`/`session`；`safety` 不依赖 `tools`。
只有 `bootstrap` 允许同时认识两侧。依赖白名单是硬约束，由
`tests/test_architecture.py` 执行，新增边必须显式评审。

理由：反向依赖会把 turn 循环与具体执行器焊死，任何一次替换都变成重写。

### II. 契约层只放 DTO 与纯函数

`contracts/**` 禁止文件、进程、网络、线程与 `asyncio` 导入；`pathlib` 只作类型注解；
时间、id、熵必须由调用方注入。契约层的用量预算只降不升。

理由：契约要在脚本、SDK、Web、测试替身中复用，任何 IO 都会把它绑死到某个宿主。

### III. 单一组装根与单一所有者

`bootstrap` 是唯一组装根；路径只来自 `core/layout`，配置只来自 `core/settings`。
禁止 `config.get("x") or {}` + `isinstance` 兜底；缺字段必须在装配期失败并指出字段名。
前端只消费事件与命令契约，不持有 `AgentLoop`。

理由：组装逻辑分散会让“依赖了什么”不可审计，也无法在测试中隔离。

### IV. 基线可执行，棘轮只降不升（NON-NEGOTIABLE）

文件体积（新文件 ≤800 行）、模块环、`agent/turn` 跨阶段边、契约纯度都是棘轮：
只允许下降或删除。需求必须登记在 `architecture/harness_baseline.toml`，
并有不存在的断言即视为缺陷。禁止通过抬基线、放宽断言或跳过测试让门禁变绿。

理由：30 万行规模下文档必然漂移，只有可执行判据能阻止回退。

### V. 失败必须可见，等待必须有出口

禁止静默吞异常：输入源、后台线程、事件泵的失败必须终止前台或产生可观察告警
（例如 `ErrorClassified`、`ContextWarning`）。所有等待——审批、外部事件、子进程、
模型流——必须有超时、取消或上游死亡传播。副作用结果未知时标记 `unknown` 并进入对账，
不得自动重试。

理由：把失败变成挂起比失败本身更昂贵；把未知当成成功会造成二次写入。

## 基线与验证门禁

| 改动类型 | 最小门禁 |
|---|---|
| 单文件逻辑 / UI 文案 / 局部重构 | 该模块测试 + `python -m mypy` |
| 新增或移动模块、批量改 import | `pytest --collect-only -q` → 架构测试 → `mypy` |
| 触碰 `contracts/`、`agent/turn`、facade、`architecture/*.toml` | 架构 + 契约纯度 + 阶段 + 门面审计 + 相关子集 |
| 交付 / 发版 / 大重构 | 全量 `pytest` + `python -m build` |

基线改动（`architecture/harness_baseline.toml`）必须与
`specs/001-harness-baseline/traceability.md` 在同一提交更新。

## 开发流程

1. 先改 `spec.md`（行为），再改代码；不接受“先实现后补文档”。
2. 一个提交一个主题；信息写“为什么改 + 验证了什么”。
3. 结构性改动先用 `git worktree` 对照基线，禁止用 `git stash` 判断“是不是我弄坏的”。
4. 文档与代码不一致视为缺陷，纳入提交前检查。
5. 新增能力必须标注 P0/P1/P2；P0 才进入基线套件。

## Governance

- 本宪法优先于其他实践文档；修正案需在同一提交内更新本文件、`AGENTS.md` 与相关门禁。
- 每条原则都必须有可执行检查；没有检查的原则视为未生效。
- 版本语义：破坏原则或收紧门禁 → MAJOR；新增原则/门禁 → MINOR；措辞修订 → PATCH。

**Version**: 1.0.0 | **Ratified**: 2026-12-04 | **Last Amended**: 2026-12-04
