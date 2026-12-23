# 冷启动惰性装配设计（Cold-Start Lazy Assembly）

本文是一份**设计文档**，目标是把 Krelcode 对话路径的冷启动成本（当前实测
`import krelcode.bootstrap.main` ≈ 5–6s、拉起 **920** 个 `krelcode` 模块）降到可接受
范围，同时不破坏分层依赖、契约纯度、装配根唯一与兼容门面政策。

## 1. 目标与基线

度量口径来自已提交的离线基准（`src/krelcode/benchmarks/interaction_latency.py`、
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
| `krelcode.agent` | 0.62s | 13% |
| 标准库/第三方 | 0.38s | 8% |
| `krelcode.core` | 0.31s | 7% |
| `krelcode.session` | 0.27s | 6% |
| `krelcode.bootstrap` | 0.10s | 2% |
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

| 阶段 | 内容 | 验收门槛 |
|---|---|---|
| P0-a | 审计 `contracts/**` 与 `agent/turn/**` 的注解专用导入并移入 `TYPE_CHECKING` | `loaded_modules` 920 → ≤780；`full_cli_import_ms` 不升；架构/纯度/全量相关测试通过 |
| P0-b | 合并冗余契约枢纽，下调 `[complexity]` 基线 | 计数 ≤ 新基线；`check_architecture_ratchet.py` 无增长 |
| P1 | `bootstrap` 组合阶段按配置惰性导入可选子系统 | `loaded_modules` ≤640；`full_cli_import_ms` 下降 ≥25%；`/status` 降级语义不变 |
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
