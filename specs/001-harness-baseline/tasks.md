---
description: "Task list for 001-harness-baseline"
---

# Tasks: Coding Agent Harness 基线参考架构

**Input**: 设计文档来自 `/specs/001-harness-baseline/`

**Prerequisites**: [plan.md](./plan.md)（必需）、[spec.md](./spec.md)（必需）、[research.md](./research.md)、[data-model.md](./data-model.md)、[contracts/](./contracts/)、[traceability.md](./traceability.md)

**Tests**: 本规格以"把已有行为固定成断言"为主体，所以测试任务就是交付物本身。

**组织方式**: 按用户故事分组；每个故事可独立验证。P0 = US1 + US2。

**基线约束（每个任务都必须遵守）**:

- 不改生产分层、不新增跨阶段边、不抬体积基线
- 契约层（`contracts/`）不引入 IO
- 新增测试只使用离线替身，不联网
- 一个任务一个提交，提交信息写"为什么 + 验证了什么"

---

## Phase 1: Setup

**目的**: 把规格变成仓库里的可执行骨架

- [x] T001 用本仓库的硬约束填充 `.specify/memory/constitution.md`（分层白名单、契约纯度、阶段声明、体积棘轮、无静默异常），替换全部占位符
- [x] T002 [P] 新建 `docs/harness-baseline.md`：从 `spec.md` 摘要 P0 能力清单与 12 步验证，作为对外入口（不复制整份规格）
- [x] T003 [P] 在 `README.md` 的架构章节加入指向 `docs/harness-baseline.md` 与 `specs/001-harness-baseline/` 的链接

---

## Phase 2: Foundational（阻塞所有故事）

**目的**: 机器可读清单 + 一致性测试加载器 + 术语单一来源

- [x] T004 定义 `architecture/harness_baseline.toml` 的 schema：`[meta]`、`[domains]`、`[[requirement]]`（id/priority/domain/status/modules/tests/assertions），登记全部 55 条 FR
- [x] T005 实现 `tests/test_harness_baseline.py` 的加载与校验：ID/断言名唯一、需求集合与 spec 双向一致、路径存在且不越界、P0 必须声明现有测试或待补断言、领域覆盖与 P0 下限（校验清单本身，不执行业务）
- [x] T006 [P] 在 `docs/request-lifecycle.md` §3 增加"四阶段目录 ↔ 五阶段事件"映射表（依据 `research.md` D1）
- [x] T007 [P] 更新 `AGENTS.md` §0 与 `architecture/turn_phases.toml` 顶部注释，指向同一张映射表，删除重复的阶段描述
- [x] T008 [P] 在 `ARCHITECTURE.md` 顶部加入章节索引（当前 487 行无导航），并标注哪些章节属于 P0 基线
- [x] T009 增加 `test_phase_vocabulary_mapping_documented`：断言映射表存在且四/五阶段名与 `contracts/loop.py`、`turn_phases.toml` 一致

**Checkpoint**: 清单可加载、术语有单一来源、文档入口存在

---

## Phase 3: User Story 1 - 端到端完成一次代码改动 (P1) 🎯 MVP

**Goal**: 用离线替身证明 `read → edit → run` 闭环成立，且失败/取消/停滞都有显式终态

**Independent Test**: `python -m pytest -q tests/test_harness_baseline.py -k us1`

### Tests

- [x] T010 [P] [US1] `test_loop_stops_on_no_tool_calls`：模型纯文本回复即终止，不再调用工具
- [x] T011 [P] [US1] `test_tool_error_is_result_not_exception`：不存在路径读取失败后循环继续，下一轮可改读正确路径
- [x] T012 [P] [US1] `test_stagnation_terminates_with_reason`：连续 3 次同一失败工具后以停滞原因终止（复用 `--repeat-failure-limit` 语义）
- [x] T013 [P] [US1] `test_cancel_stops_side_effects`：取消后不再发起模型调用，写入工具未执行
- [x] T014 [P] [US1] `test_budget_exhaustion_before_model_call`：token 预算耗尽时不得再出现 `model` 事件

### Implementation

- [x] T015 [US1] 在 `tests/test_harness_baseline.py` 中抽出共享夹具：临时工作区、脚本化 provider、真实文件工具、事件收集器（放在文件内，不新建包）
- [x] T016 [US1] 新增 `scripts/harness_smoke.sh`：用 `krelcode --mock --workspace <tmp> -m ...` 跑一次真实入口冒烟，退出码非 0 即失败
- [x] T017 [US1] 把 `tests/test_e2e_files.py` 的闭环场景登记到 `architecture/harness_baseline.toml`（不复制测试，只引用）

**Checkpoint**: US1 独立通过；`krelcode --mock` 冒烟可跑

---

## Phase 4: User Story 2 - 有副作用的动作必须先获授权 (P1) 🎯 MVP

**Goal**: 默认拒绝、单次授权、等待可退出，三条都有断言

**Independent Test**: `python -m pytest -q tests/test_harness_baseline.py -k us2`

### Tests

- [x] T018 [P] [US2] `test_write_requires_approval_by_default`：未批准前文件系统不变，且存在 `ApprovalRequested`
- [x] T019 [P] [US2] `test_allow_once_grant_not_reused`：第二次同动作仍进入审批
- [x] T020 [P] [US2] `test_concurrent_grant_consumption`：并发 `reserve` 恰好一个成功（直接测试 `safety/approval_consumption.py`）
- [x] T021 [P] [US2] `test_approval_wait_cancels_on_upstream_death`：上游终止后等待在超时内返回 `cancelled`
- [x] T022 [P] [US2] `test_read_only_tool_emits_auto_allowed`：只读动作不弹审批但必须留下事件

### Implementation

- [x] T023 [US2] 若 T021 暴露等待无出口，修 `safety/policy.py` / `safety/runtime.py` 的等待路径 —— 实测 `broker.close()` 后 <2s 返回拒绝，无需改生产代码
- [x] T024 [US2] 在 `architecture/harness_baseline.toml` 的 `[security]` 段登记三条不变量 + SEC-001 差异（含 scope 与退出条件），并由 `test_security_deviations_reference_requirements` 校验

**Checkpoint**: US2 独立通过；安全不变量有断言

---

## Phase 5: User Story 3 - 每一步都可解释、可回放 (P2)

**Goal**: 事件配对、订阅者隔离、无 loop 渲染

### Tests

- [x] T025 [P] [US3] `test_tool_events_paired`：每个 `ToolCallStarted` 有对应 `ToolCallCompleted`，含状态与耗时
- [x] T026 [P] [US3] `test_subscriber_failure_isolated`：订阅者抛错后主链继续，出现 `SubscriberFailed`
- [x] T027 [P] [US3] `test_events_render_without_loop`：只用事件序列重建一次任务文本，不实例化 loop
- [x] T028 [P] [US3] `test_trace_links_span_run_turn_tool`：run/turn/tool 事件共享 `trace_id` 且 `parent_span_id` 链完整

### Implementation

- [x] T029 [US3] T026 暴露订阅者异常会打断主链：已改为默认隔离 + 有界失败记录（`failure_count`/`failures`）+ 补发 `ErrorClassified(subscriber_failed)`；保留 `EventBus(strict=True)` 供测试尽早暴露
- [x] T030 [US3] 在 `docs/agent-observability.md` 增加"事件到渲染"的最小字段表，与 `contracts/events.md` 对齐

---

## Phase 6: User Story 4 - 上下文在预算内可控 (P2)

### Tests

- [x] T031 [P] [US4] `test_assembly_is_deterministic`：同一输入两次装配得到相同片段序列与哈希
- [x] T032 [P] [US4] `test_static_prefix_stable_across_turns`：相邻两轮 `static` 前缀哈希一致（来源未变时）
- [x] T033 [P] [US4] `test_large_output_spilled_with_reference`：超阈值输出落盘，上下文中含可读取引用
- [x] T034 [P] [US4] `test_source_failure_emits_warning`：单源抛错不阻断，产生 `ContextWarning`

### Implementation

- [x] T035 [US4] 在 `docs/context-and-memory.md` 顶部补"P0 子集"标注：哪些装配特性属于基线，哪些是增强
- [x] T036 [US4] T034 暴露的是"隔离了但不可观察"：装配层已隔离来源异常，但没有事件。新增 `ContextWarning` 并在 `context_turn` 补发（异常正文只保留类型，避免泄密）

---

## Phase 7: User Story 5 - 进程中断后可恢复 (P2)

### Tests

- [x] T037 [P] [US5] `test_event_log_monotonic_and_checkpointed`：事件序号连续，检查点 `upto_seq` 指向已存在事件
- [x] T038 [P] [US5] `test_unknown_side_effect_goes_to_reconcile`：`unknown` 工具结果进入检查点待对账清单，不自动重放
- [x] T039 [P] [US5] `test_old_format_gives_migration_hint`：旧格式启动时给出可执行迁移提示（非 traceback）

### Implementation

- [x] T040 [US5] 在 `docs/request-lifecycle.md` 增加一页"恢复与对账"时序，链接 `session/task_recovery.py`
- [x] T041 [US5] 在 `traceability.md` 标注 FR-034 的对账清单字段来源（`data-model.md::Checkpoint.pending_side_effects`）

---

## Phase 8: User Story 6 - 可替换而不改内核 (P3)

### Tests

- [x] T042 [P] [US6] `test_new_provider_adapter_without_kernel_change`：用一个 20 行假 adapter 跑通 US1，断言只新增 1 个文件
- [x] T043 [P] [US6] `test_capability_downgrade_at_assembly`：不支持工具调用的 provider 在装配期降级并提示
- [x] T044 [P] [US6] `test_extension_tools_share_registry`：扩展工具与内置工具走同一注册表与权限声明

### Implementation

- [x] T045 [US6] 在 `docs/architecture-maintenance.md` 增加"新增 provider / 工具 / 前端"的检查清单，链接 `contracts/ports.md`

---

## Phase 8.5: P1 补充 - 会话隔离（FR-037）

**Goal**: 证明两个并发会话不共享可变单例，共享资源必须显式注入。

**Independent Test**: `python -m pytest -q tests/test_harness_baseline.py -k two_sessions`

- [x] T051 [P] [US6] `test_two_sessions_do_not_share_mutable_state`：并发两轮后历史、事件、注册表、工作上下文、预算账本均不共享；`test_shared_event_bus_is_explicit`：共享总线只能由调用方显式注入

**Checkpoint**: FR-037 转 `satisfied`，基线清单 55/55

---

## Phase 9: Polish

- [x] T046 [P] `test_every_p0_requirement_has_assertion`：遍历清单，P0 条目必须有存在的测试函数名
- [x] T047 [P] `test_baseline_docs_reference_live_modules`：清单中模块路径必须存在；文档中引用的路径必须存在
- [x] T048 [P] 在 `.github/workflows` 增加基线套件 job（≤60s），与全量 pytest 分离
- [x] T049 在 `architecture/baseline.toml` 的注释中登记超限文件下降顺序（`entry/runtime.py` → `bootstrap/application_stages/core.py` → `runtime/execution/task_runtime.py`），不修改上限
- [x] T050 运行 `python -m pytest --collect-only -q`、`python -m mypy`、基线套件，确认 0 error 并记录耗时

---

## Dependencies

### Phase 依赖

- Setup（T001–T003）无依赖
- Foundational（T004–T009）依赖 Setup；**阻塞所有用户故事**
- US1 / US2 / US3 / US4 / US5 / US6 依赖 Foundational
- Polish（T046–T050）依赖所有纳入本期的故事

### 故事依赖

| 故事 | 依赖 | 说明 |
|---|---|---|
| US1 | Foundational | 无其他故事依赖 |
| US2 | Foundational | 与 US1 并行；审批断言用独立夹具 |
| US3 | US1 | 事件序列需要一次完整 turn |
| US4 | US1 | 上下文断言需要模型调用与工具输出 |
| US5 | US1 | 恢复断言需要检查点 |
| US6 | US1 | 替换断言复用 US1 闭环 |

### 并行机会

- T002/T003、T006/T007/T008 可并行
- US1 的 T010–T014 全部标记 `[P]`，可并行编写
- US2 的 T018–T022 全部标记 `[P]`
- US3/US4/US5 的测试任务互不共享文件，可在 US1 完成后并行

---

## Implementation Strategy

### MVP（P0）

1. Setup + Foundational（T001–T009）
2. US1（T010–T017）
3. US2（T018–T024）
4. **STOP**：跑基线套件 + `krelcode --mock` 冒烟，确认 12 步验证前 7 步通过

### 增量

5. US3 → 事件可解释
6. US4 → 上下文可控
7. US5 → 可恢复
8. US6 → 可替换
9. Polish → 追溯与 CI

### 任务规模

| 指标 | 数值 |
|---|---|
| 总任务数 | 50 |
| P0（Setup + Foundational + US1 + US2） | 24 |
| 用户故事任务 | 36 |
| 允许改生产代码的任务 | T023、T029、T036（仅在断言暴露真实缺陷时） |
| 预计改动的生产文件 | 0–3 个 |

### 风险与回退

- 若 T021/T034 暴露的是设计缺陷而非测试缺口，先提 spec 变更，不在本任务内扩大改动。
- 若基线套件超过 60s，先拆 `-k us1/us2` 子集，禁止引入缓存或跳过断言。
- 若清单与实现不一致，修清单前先确认实现行为是否真的满足契约；不得为了让测试变绿而放宽契约。
