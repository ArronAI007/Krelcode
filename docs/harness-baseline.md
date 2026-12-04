# Coding Agent Harness 基线架构

本文件是 **harness 基线** 的对外入口。它定义"一个最小可运行的 coding agent 应该长什么样"，
用于两件事：

1. 新实现（任何语言）按它落地，避免从零试错；
2. 已有实现（Krelcode）按它审计，防止演进中悄悄破线。

完整的需求、决策与排期在 [`specs/001-harness-baseline/`](../specs/001-harness-baseline/spec.md)；
Krelcode 的现状映射与差距在 [`plan.md`](../specs/001-harness-baseline/plan.md) 的"实现映射与差距"。

## 1. 最小闭环

```
用户意图 → 装配上下文 → 模型推理 → 工具执行（含审批）→ 结果回填 → 再推理 → 终止
```

任何实现只要能完成这条闭环，并且**每一步都可解释、副作用可控**，就是一个可用的 harness。
其余能力（沙箱矩阵、MCP、子代理、长期记忆、多前端）都是增量，不是前提。

## 2. 分层与依赖方向

```
入口/前端   CLI · TUI · WebUI · SDK · channel    只消费事件流
组装根      bootstrap                            唯一装配者
用例/会话   session                              会话、命令、恢复
回合        agent/turn  assemble → model → tool → replay
能力        llm · tools · safety · runtime
内核/契约   core（事件/消息/token/layout/settings） · contracts（DTO + 纯函数）
```

硬规则：

- 只允许向下依赖；`contracts` 只依赖 `core` 且无 IO。
- `agent` 与 `runtime` 互不 import；`tools` 不 import `agent`/`session`；`safety` 不 import `tools`。
- 只有 `bootstrap` 同时认识两侧；前端不持有 loop。
- 路径只来自 `core/layout`，配置只来自 `core/settings`。

## 3. P0 能力清单

| 领域 | P0 必须 |
|---|---|
| 回合 | 单飞；四阶段；四类预算（步数/token/墙钟/费用）；取消是显式状态；工具错误回填 |
| 上下文 | 片段化 + 稳定度分层；确定性装配；静态前缀稳定；大输出落盘；来源失败隔离 |
| 工具 | 统一声明（含权限等级）；read/write/edit/run/grep/glob；超时与输出上限；开始/结束事件 |
| 安全 | 默认拒绝；审批含摘要与影响面；单次授权原子消费；等待可取消/超时；凭据不进上下文 |
| 模型 | 统一事件流；能力自描述；统一重试；用量可读 |
| 会话 | append-only 事件 + 检查点；恢复回到最后确认点；未确认副作用待对账；格式版本化 |
| 事件 | 唯一可观察真相；8 个家族；trace 关联；订阅者隔离；可回放渲染 |
| 治理 | 依赖白名单；体积/环/阶段棘轮；P0 需求 → 模块 → 测试 的可执行追溯 |

P0 判定标准：`quickstart.md` 的 12 步验证前 7 步通过，且基线套件 ≤60s。

## 4. 明确的非目标（P0）

- 沙箱后端矩阵（Seatbelt / Landlock / 容器）——只需可插拔 + 工作区边界
- MCP / 技能 / 插件生态——只需"与内置工具同构"的扩展点
- 子代理、团队编排、长期记忆、Web 控制台
- 多租户、计费、企业策略下发

这些能力在参考架构里预留端口，但不进入最小实现。

## 5. 关键不变量（不可协商）

1. **未授权副作用发生次数为 0**，单次授权被复用次数为 0。
   已知差异：headless 写入按 workspace-write 语义放行，登记为 `SEC-001`。
2. **所有等待都有出口**：审批、外部事件、子进程、模型流必须有超时或上游死亡传播。
3. **结果未知优先于重试**：副作用可能已发生时不自动重试，进入对账。
4. **事件不可变**，订阅者异常不得影响主链。
5. **契约层无 IO**，阶段间只传声明式数据。
6. **基线只降不升**：体积、环、跨阶段边都不能靠抬基线解决。

## 6. 如何验证

```bash
# 1. 离线最小闭环（无需 API key）
scripts/harness_smoke.sh

# 等价的手工命令
krelcode --mock --workspace /tmp/harness-demo -m "读取 calc.py 并总结"

# 2. 基线清单自检（清单与 spec 是否一致、路径是否失效）
python -m pytest -q tests/test_harness_baseline.py

# 3. 已有闭环测试
python -m pytest -q tests/test_e2e_files.py tests/test_e2e_shell.py tests/test_agent_loop.py

# 4. 结构性门禁
python -m pytest -q tests/test_architecture.py tests/test_contracts_purity.py \
  tests/test_turn_phases.py tests/test_compatibility_facades.py
```

12 步完整验证见 [`quickstart.md`](../specs/001-harness-baseline/quickstart.md)。

## 7. 演进方式

- 新能力先改 `spec.md`（行为）再改代码；不接受"先实现后补文档"。
- 每条 P0 需求登记在 `architecture/harness_baseline.toml`，由
  `tests/test_harness_baseline.py` 校验清单本身（需求集合、路径、状态）。
  断言补全与追溯见 `tasks.md` 的 US1–US6 阶段。
- 体积/环/阶段基线只允许下降；确需新增必须同提交解释原因。
- 术语（阶段、角色、状态）只允许有一个来源；四阶段目录与五阶段事件的固定映射见
  [`docs/request-lifecycle.md`](request-lifecycle.md) §3，由 `tests/test_harness_baseline.py` 校验。

## 8. 术语

| 术语 | 含义 |
|---|---|
| turn | 一次用户意图到终止的完整推进 |
| phase | turn 内的四个阶段：assemble / model / tool / replay |
| grant | 一次审批产生的授权；单次语义默认开启 |
| checkpoint | 已确认的会话状态快照，恢复只回到这里 |
| reconcile | 未确认副作用的待对账清单 |
| baseline suite | 验证 P0 能力的测试子集，目标 ≤60s |

## 9. 文档地图

| 文档 | 作用 |
|---|---|
| [`spec.md`](../specs/001-harness-baseline/spec.md) | 需求、用户故事、成功标准 |
| [`plan.md`](../specs/001-harness-baseline/plan.md) | 参考架构、Krelcode 映射与差距、分期 |
| [`contracts/`](../specs/001-harness-baseline/contracts/turn-loop.md) | 四阶段、端口、事件、工具与审批契约 |
| [`data-model.md`](../specs/001-harness-baseline/data-model.md) | 实体、不变量、校验规则 |
| [`traceability.md`](../specs/001-harness-baseline/traceability.md) | FR → 模块 → 测试 → 状态 |
| [`quickstart.md`](../specs/001-harness-baseline/quickstart.md) | 12 步验证与命令 |
| [`tasks.md`](../specs/001-harness-baseline/tasks.md) | 落地任务与排期 |
