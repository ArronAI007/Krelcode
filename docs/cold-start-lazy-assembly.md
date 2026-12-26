# 冷启动惰性装配设计（Cold-Start Lazy Assembly）

本文是一份**设计文档**，目标是把 Krelcode 对话路径的冷启动成本（当前实测
`import krelcode.scheduling.bootstrap.main` ≈ 5–6s、拉起 **920** 个 `krelcode` 模块）降到可接受
范围，同时不破坏分层依赖、契约纯度、装配根唯一与兼容门面政策。

## 1. 目标与基线

度量口径来自已提交的离线基准（`src/krelcode/scheduling/benchmarks/interaction_latency.py`、
基线 `benchmarks/baselines/interaction_latency.json`）：

| 指标 | 本机实测 | 说明 |
|---|---|---|
| `fast_path_ms` | **~50–70ms** | `--version` 快速路径（`entrypoints.cli`），已可接受 |
| `full_cli_import_ms` | **~4.9–6.2s** | 对话路径（`bootstrap.main` → 组合图） |
| `app_facade_import_ms` | ~5.0s | `krelcode.app` 兼容门面（静态 re-export 整图） |
| `loaded_modules` | **920** | 对话路径导入的 `krelcode` 模块数 |
| 快速路径加载模块数 | 3 | 仅 `krelcode`、`entrypoints` 等极少模块 |

目标（建议按阶段验收，不要求一次达成）：

- P0：`loaded_modules` 下降 ≥15%（920 → ≤780），`full_cli_import_ms` 无上升；
- P1：`loaded_modules` 下降 ≥30%（≤640），`full_cli_import_ms` 下降 ≥25%；
- 门槛沿用 `krelcode benchmark latency --gate`（`loaded_modules` 已加入 ratio 门禁）。

## 2. 实测画像（`python -X importtime`，对话路径）

按 `self` 时间汇总到二级包（总 self ≈ 4.73s）：

| 包 | self 时间 | 占比 |
|---|---|---|
| `krelcode.contracts` | **2.09s** | 44% |
| `krelcode.decision.agent` | 0.62s | 13% |
| 标准库/第三方 | 0.38s | 8% |
| `krelcode.core` | 0.31s | 7% |
| `krelcode.state.session` | 0.27s | 6% |
| `krelcode.scheduling.bootstrap` | 0.10s | 2% |
| 其余（tools/knowledge/ui/subagent/runtime/llm…） | 每个 <0.1s | — |

单模块 self 时间前列（示例）：

| 模块 | self |
|---|---|
| `contracts.delegation_core` | 166ms |
| `core.events` | 110ms |
| `contracts.release_lifecycle` | 102ms |
| `agent.turn.entry.runtime_adapter` | 65ms |
| `contracts.evaluation_bundle` / `contracts.budget` / `core.settings` | 48–56ms 各 |

**判断**：没有单点热点；成本来自"920 个模块 × 平均 5ms"的规模效应，**最大来源是
`contracts`（44%）被对话路径间接全量拉起**。

## 3. 根因

1. **契约层被当运行时数据全量导入**：`agent/turn/entry/loop.py` 及其下游
   （`contracts.evidence_lifecycle`、`contracts.acceptance`、`contracts.runtime_task`、
   `contracts.tool`、`contracts.environment`、`contracts.task_lifecycle` 等枢纽）
   串起了约 168 个 `contracts` 模块，其中很多只在类型注解或个别分支使用。
2. **组合图全量 eager 装配**：`bootstrap/application.py` 与
   `application_stages/*` 在模块顶层导入完整子图（agent/runtime/session/ui/plugins/
   knowledge/browser/subagent…），即使某次运行并不启用对应子系统。
3. **兼容门面不能做惰性转发**（已否决的尝试）：把 `krelcode.app` 改成 PEP 562 惰性
   门面可把该门面导入从 5s 降到约 150ms，但被两道门禁拒绝：
   - `architecture/compatibility.py`（reexport-only 政策：只允许静态导入 / `__all__` /
     `__getattr__(name): return getattr(_impl, name)`，且必须静态 re-export 声明的新路径）；
   - `ruff F822`（`__all__` 中的名字必须静态定义）。
   因此本设计**不改门面政策**，从组合阶段与契约导入下手。

## 4. 约束（不得违反）

| 约束 | 对方案的要求 |
|---|---|
| 分层依赖白名单（`tests/test_architecture.py`） | 不新增跨包边；惰性导入不得引入环 |
| 契约层只放 DTO + 纯函数（`tests/test_contracts_purity.py`） | 不把 IO/时钟带入 contracts |
| 单一组装根（宪法原则 III） | 惰性装配仍在 `bootstrap` 统一注入；不得让下游自取服务 |
| 文件 ≤800 行、复杂度棘轮 `[complexity]` | **优化应以删除/合并/惰性化为主，不新增模块**；若必须新增需先腾额度 |
| 兼容门面政策 | 不改 `app.py` 门面形态；不改 `architecture/compatibility_facades.toml` 的静态 re-export 要求 |
| 失败可见 | 惰性加载失败必须抛出可见错误，不得回退成空实现或静默跳过 |
| 默认体验 | 不改变默认工具面/权限/审批/Sandbox 行为；冷启动优化对用户语义透明 |

## 5. 方案选项

### 方案 A：注解专用导入审计（P0，低风险）

把**只用于类型注解**的导入移入 `if TYPE_CHECKING:`（仓库普遍已有
`from __future__ import annotations`，注解不在运行期求值）。

- 落点：`contracts/**`、`agent/turn/**` 的顶层 import 审计；优先处理枢纽模块
  （`tool`, `evidence_lifecycle`, `acceptance`, `runtime_task`, `task_lifecycle`,
  `environment`）。
- 工具支撑：用 AST + 现有门禁（mypy、ruff、架构测试）检查；可写一次性审计脚本但
  **不新增常驻模块**（挂到 `scripts/` 或直接人工 PR）。
- 风险：若某处运行期真的访问了被移走的符号，会在运行时报 `NameError`——用
  `mypy`（已覆盖全仓）与针对性测试兜底；每个模块改动后跑 `pytest --collect-only`、
  `tests/test_architecture.py`、`tests/test_contracts_purity.py` 与相关模块测试。
- 预期收益：最大；不新增模块，甚至可合并冗余契约文件（同时降低复杂度棘轮计数）。

### 方案 B：合并/下沉契约枢纽（P0/P1）

- 将仅被少数模块需要的契约合并进既有模块，或删除"纯转发层"；减少模块数可
  下调 `[complexity]` 基线（棘轮只降）。
- 注意：不得靠"再导出层"拆/合模块（宪法：不得加转发层）；共享类型下沉到单一模块。
- 风险：中；需 AST 依赖检查与架构测试确认无新环。

### 方案 C：组合阶段惰性装配（P1）

- `bootstrap/application.py` / `application_stages/*` 中，把**只在特定模式/配置下
  使用的子系统**（webui、channel、knowledge、browser、daemon、部分 plugins/MCP）
  从模块顶层导入改为装配函数内按需导入或按配置跳过构造。
- 前提：`build_application_context` 已解析配置，可按 `settings` 决定构建哪些段；
  未启用段的端口注入 `None`/`unavailable` 并保持既有失败语义。
- 风险：中高；必须逐段核对 `AgentContract` 预检、`runtime_snapshot` 的
  unavailable 语义、`/status` 与 Web live status 的降级提示。
- 验收：禁用某子系统时 `/status` 应明确显示 unavailable 而不是静默 0（现有约定）。

### 方案 D（已否决）：惰性兼容门面 / 动态 import 转发

被 reexport-only 门面政策与 `ruff F822` 拒绝；不改政策。

## 6. 实施阶段与验收

> **路线修订（2026-12-23 实证）**：方案 A「批量注解导入搬迁」已实测无收益并回退，
> 见 §9。P0 改为"按配置跳过/延迟导入可选子系统"的可测量单点改造。

| 阶段 | 内容 | 验收门槛 |
|---|---|---|
| P0 | 在 `bootstrap/application_stages/*` 选 1–2 个可选子系统（候选：knowledge、browser、daemon/channel）按配置跳过导入与构造；单点验证后再推广 | 单个子系统让 `loaded_modules` 实质下降（如 920 → ≤900），`full_cli_import_ms` 不升；`/status` 降级语义不变 |
| P0-b | 合并冗余契约枢纽，下调 `[complexity]` 基线 | 计数 ≤ 新基线；`check_architecture_ratchet.py` 无增长 |
| P1 | `bootstrap` 组合阶段全面按配置惰性导入可选子系统 | `loaded_modules` ≤640；`full_cli_import_ms` 下降 ≥25% |
| 持续 | 每次改动跑 `krelcode benchmark latency --gate ...` | 门禁通过，基线只降不升 |

每次提交的验证最小集（见 `AGENTS.md` §1）：受影响测试 +
`tests/test_architecture.py` + `tests/test_contracts_purity.py` + `mypy` + `ruff`，
结构性改动加 `pytest --collect-only -q` 与 `check_architecture_ratchet.py --base-ref HEAD`。

## 7. 已落地的观测基础

- `benchmarks/baselines/interaction_latency.json` 已含 `loaded_modules`（当前 920），
  `--gate` 在模块数超过 `基线 × ratio` 时 fail-closed；
- `fast_path_ms` / `app_facade_import_ms` / `full_cli_import_ms` 分离，避免再被
  兼容门面的数字掩盖真实路径；
- 基线刷新命令见 `benchmarks/baselines/README.md`。

## 8. 非目标

- 不改 `krelcode.app` 兼容门面形态与 `architecture/compatibility_facades.toml` 政策；
- 不改变默认工具面、权限/审批/Sandbox 行为与 turn 语义；
- 不为了让指标下降而删除能力或把失败静默降级；
- 不新增常驻生产模块（受 `[complexity]` 棘轮约束）。


## 9. 实证记录（方案 A 首轮试验，已回退）

- **试验**：用一次性 AST 脚本筛选 `contracts/**` 中"仅用于注解、未被 `__all__` 导出、
  且未被其他 `src/` 模块从本模块导入"的项目导入，共命中 **270 处 / 71 个文件**，
  批量移入 `if TYPE_CHECKING:`。
- **结果 1（零收益）**：`loaded_modules` 仍为 **920**，`full_cli_import_ms` 无变化。
  原因：这些被移走的目标模块仍被启动路径上的其他运行期导入直接加载，
  减少的只是契约模块之间的传递边，不是装载集合。
- **结果 2（误伤再导出）**：`tests/test_action_approvals.py` 仍从
  `krelcode.contracts.acceptance` 导入 `AcceptanceContract`，而审计只扫了 `src/`，
  没有把 `tests/`、`scripts/`、`benchmarks/` 的再导出使用纳入检查，导致收集期
  `ImportError`。全部改动已 `git checkout` 回退。
- **结论与修正**：
  1. 不以"批量搬迁注解导入"作为冷启动手段——先测收益，再决定是否推广；
  2. 真正有效的是**减少启动路径的装载集合**：按配置跳过/延迟可选子系统的导入与构造
     （P0 新路线），或合并/删除模块（同时下调 `[complexity]`）；
  3. 若日后仍要做注解导入审计，必须把 `tests/`、`scripts/`、`benchmarks/` 的
     `from X import name` 纳入"是否被再导出"检查，并逐文件跑全量收集与测试。


## 10. 实证记录（修订后 P0 的可达上限，2026-12-23）

对"按配置跳过可选子系统"做可行性核对，结论是**单靠它达不到原定 P0 门槛**：

- 实测启动路径中可选子系统占比很小（按 self 时间）：`knowledge` 约 87ms、
  `plugins` 约 60ms 级、`browser` 约 5–50ms 级，合计约 **120–200ms**
  （总启动 self ≈ 4.7s，仅 ~3–4%）；
- 且它们**默认都启用**：`[browser].enabled` 默认 true、knowledge 无条件构造
  （`src/krelcode/scheduling/bootstrap/composition/runtime.py` 的 `LocalKnowledgeBase` +
  `KnowledgeSearchTool`）、plugins 默认加载；没有"默认关闭可直接跳过"的整块子系统；
- 真正的大头是核心层本身：`contracts` 2.09s（44%）、`agent` 0.62s（13%）、
  `core` 0.31s、`session` 0.27s，合计约 70%，且被 `AgentLoop` / 最终上下文装配
  真实使用。

因此：

1. 原定 P0 指标「`loaded_modules` 920 → ≤780（-15%）」通过"可选子系统惰性化"
   无法达成（上限约 -3~4%）；
2. 要达到有意义的改进，只能做**核心层装载集合**的架构级改造（例如按需拆解
   `contracts` 枢纽、把 `bootstrap/application.py` 的整图构造分段延迟到真正运行
   模式），代价与风险显著高于普通优化，建议单独立项并在立项时重新评估是否值得；
3. 当前保留的成果是：可复现的度量（`fast_path_ms` / `full_cli_import_ms` /
   `loaded_modules` + gate）、门面政策边界记录、两次实证结论（方案 A 无效、
   可选子系统跳过不足）。

短期建议：**暂停冷启动专项**，把已建立的基准门禁用于防止冷启动回退；
若未来启动时间成为用户痛点（例如 >5s 且影响 CLI 体验），再按本文件第 5 节
的方案 C 做架构级立项。
