# AGENTS.md — Krelcode 仓库工作规则

本文件是这个仓库的**操作契约**，任何 agent（Krelcode 自身、Codex、Claude Code 等）在本仓库
工作时都必须遵守。规则只写"必须做/不许做"和可执行的验证方式；设计原因见
[`ARCHITECTURE.md`](ARCHITECTURE.md)、[`docs/request-lifecycle.md`](docs/request-lifecycle.md)（端到端链路与定位表）与 [`docs/architecture-maintenance.md`](docs/architecture-maintenance.md)（改动手法）。

## 0. 快速导览

```
src/krelcode/core/          零上行依赖的内核（事件、消息、token、进程、布局、设置）
src/krelcode/contracts/     DTO + 纯函数（只允许依赖 core）
src/krelcode/decision/llm/           模型端口与 provider 适配器（只允许依赖 core）
src/krelcode/execution/tools/         工具实现与注册表（不得依赖 agent / session）
src/krelcode/execution/safety/        审批、沙箱、凭据、egress（不得依赖 tools）
src/krelcode/decision/agent/turn/    一次 turn 的四阶段（装配 → 模型 → 工具 → 回填）
                            四阶段目录 ↔ `LoopPhase` 五阶段的映射见 docs/request-lifecycle.md §3
src/krelcode/scheduling/runtime/       生产运行时（任务、环境、沙箱、调度）
src/krelcode/state/session/       会话状态、命令、记忆
src/krelcode/scheduling/bootstrap/     唯一的组装根（允许知道一切）
src/krelcode/interfaces/ui/  webui/  channel/   并列前端
architecture/*.toml         机器可读基线（体积、环、依赖白名单、阶段、门面）
tests/                      pytest；架构与纯度闸门也在其中
```

分层依赖白名单是硬约束，权威定义在 `tests/test_architecture.py`
（`PACKAGE_ALLOWED_DEPENDENCIES` / `ROOT_MODULE_ALLOWED_DEPENDENCIES`）。

## 0.1 平台支持范围

- 受支持：macOS、Linux。Windows 已移除支持：不进入 CI、不接受 Windows-only 修复、
  新增测试不得引入 `pty`/`fcntl`/`AF_UNIX` 等 POSIX-only 导入而不做平台守卫。
- `entrypoints` 在 Windows 上会直接返回 2 并给出提示；库层不再承诺 Windows 行为。
- CI 配置属于本机材料：`.github/` 被 `.gitignore` 排除，workflows 不入库、
  GitHub 上不会自动运行；依赖 workflow 文件的测试在文件缺失时 skip。
  验证一律以 §1 的本地命令为准，不要假设远端 CI 会兜底。

## 1. 验证策略（按改动范围，默认不要全量）

**日常改动只跑受影响的测试 + `mypy`。全量 `pytest` 只用于交付、发版或大规模重构**（约 8–9 分钟）。

| 改动类型 | 最小门禁 |
|---|---|
| 单文件逻辑 / UI 文案 / 局部重构 | 该模块的测试文件 + `python -m mypy` |
| 新增或移动模块、批量改 import | `pytest --collect-only -q`（必须 0 error）→ 架构测试 → `mypy` |
| 触碰 `contracts/`、`agent/turn`、facade 清单、`architecture/*.toml` | 架构测试 + 契约纯度 + 门面审计 + 相关子集 |
| 交付 / 发版 / 大重构 | 下面的完整门禁 |

```bash
# 常用（受影响的模块）
python -m pytest -q tests/test_<模块>.py
python -m mypy
python -m ruff check src scripts tests

# 结构性改动
python -m pytest --collect-only -q
python -m pytest -q tests/test_architecture.py tests/test_contracts_purity.py \
    tests/test_turn_phases.py tests/test_compatibility_facades.py
python scripts/check_architecture_ratchet.py --base-ref HEAD
python scripts/check_compatibility_facades.py

# 仅在交付时
python -m pytest -q
python -m build
```

拿不准影响面时，先用 `pytest --collect-only -q -k <关键词>` 确认选择器覆盖了目标，再跑。

多端（TypeScript SDK / `editors/`）不在默认离线门禁内；改动它们或交付前需要时运行
`bash scripts/check_frontends.sh`（需 Node >= 22.6 / npm，见 BUILD.md §6）。

判断"是不是我弄坏的"：用 `git worktree add /tmp/base <基准提交>` 对照，
**不要用 `git stash`**（改动已提交时 stash 为空，会误判成"基线也失败"）。

## 2. 不许破坏的硬约束

1. **文件 ≤ 800 行**。`architecture/baseline.toml` 里的上限**只允许下降**；
   超了就按职责拆分，不要抬基线（`check_architecture_ratchet.py` 会拒绝）。
2. **契约层只放 DTO 与纯函数**：`contracts/**` 禁止文件/进程/网络/线程/`asyncio` 导入与
   IO 调用；`pathlib` 只作类型注解；`time`/`uuid`/`hashlib` 有**用量预算，只降不升**
   （见 `tests/test_contracts_purity.py`）。时间、id、熵由调用方注入。
3. **`agent/turn` 每个模块必须在 `architecture/turn_phases.toml` 声明阶段**
   （`assemble` / `model` / `tool` / `replay` / `entry`），跨阶段 import 边只降不升。
4. **不要靠"再导出"拆模块**：把导入方直接指向新模块；共享类型下沉到第三个模块。
   转发层会把拆分想消除的环重新引回来。
5. **兼容门面**：新代码只 import 规范路径；退休门面时映射必须来自门面自身的
   `from X import name`，不能信 `new_imports`（存在同名符号遮蔽）。
6. **布局与配置有唯一所有者**：`.krelcode/**` 路径只能来自 `core/layout.py`；
   配置只能来自 `core/settings.py`（`Settings.from_config`），不要再写
   `config.get("x") or {}` + `isinstance` 兜底。
7. **审批链 unforgiving**：单次授权必须被消费（`ApprovalGrant.single_use`）；
   没有持久化 store 时用进程内实现，不允许静默放行或永久拒绝。

### 2.1 重试逻辑与重试预算（强制）

**错误分类与重试前提**

- 所有 LLM 重试必须先经统一错误分类（`decision/llm/error_policy.py`；网关为
  `scheduling/gateway/llm_recovery.py`），禁止 provider 层或调用方绕过分类自行无限重试。
- 只有 `retryable=True` 且**响应尚未 committed** 的瞬态错误（429/408/409/425/5xx、
  超时/网络异常）允许重试；401/403/400/参数错误等确定性错误不得重试；
  `context_length` 不重试模型，转 `COMPACT_CONTEXT`（主循环微压缩 + 结构化压缩，最多
  恢复一次）；`budget_exhausted` 必须直接失败。
- 一旦已向调用方产出任何事件（首个 token、工具调用参数增量等），**禁止重试或
  fallback**，不得重放已提交响应、工具调用或副作用。
- 主循环 `step` 与物理 LLM attempt 必须分离：网关内部 retry/fallback 不增加主循环
  step；主循环的 overflow/length 恢复各自保持独立上限（当前各最多一次），不得形成
  无界恢复循环。

**退避与抖动**

- 重试必须使用指数退避 + full jitter：
  `cap = min(base * backoff^attempt, max_delay)`，
  `delay = cap * clamp(U(0, 1))`；随机源必须可注入，测试注入确定值
  （如 `jitter=lambda: 1.0`）避免 flaky。
- `Retry-After` 语义为 `delay = max(jittered_delay, retry_after)`；超过硬上限
  （`RETRY_AFTER_HARD_CAP` / `max_retry_after_seconds`，默认 120s）时必须直接
  降级或终止，不得无限等待。
- 等待前必须检查整次调用的 deadline；等待会越过 deadline 时不得 sleep，必须
  fallback/降级或终止。

**重试预算（总 token 预算的 10%-15%）**

- `TaskBudget` 必须把总 token 预算拆成主执行预算与重试专用预算：
  `retry_token_ratio` 默认 `0.12`，合法范围 `0.10-0.15`（超出范围 clamp）；
  `retry_token_reserve = round(max_tokens * ratio)`，
  `execution_token_limit = max_tokens - retry_token_reserve`。
- `BudgetLedger` 必须分别维护主执行 token 限额/用量与
  `retry_token_limit` / `retry_tokens_used`；重试 token 不是主执行预算之外的无限额度，
  主执行也不能透支重试预留。
- 重试预算的唯一账本是 `LLMCallBudget.retry_tokens_remaining` 与
  `GatewayContext.metadata["retry_token_budget"]`（每 turn 的 `BudgetLedger`）。
  每个非首次物理 attempt（同目标重试、fallback/降级、跨 candidate）在发出请求前
  必须按保守估算 `estimated_input_tokens + estimated_output_tokens` 扣减；usage
  未知时不得按 0 处理。
- 重试预算不足时禁止继续 retry/fallback，必须以
  `LLMGatewayBudgetExhausted`（reason 包含 `LLM retry token budget exhausted`）
  显式失败/终止；预算仍足够时按策略允许 fallback 降级。失败必须进入事件、指标或
  诊断，不得静默吞掉。
- attempts（`max_total_attempts` / `max_attempts_per_target`）、cost、deadline 和
  `Retry-After` 是次级硬上限，与 token 重试预算同时检查；任一耗尽都不得继续尝试。
- 跨 step 的重试预算必须共享同一个 per-turn `BudgetLedger`，不得每次模型调用重新
  发放 10%-15%；`max_tokens` 未设置时 token 重试预算不受限，但 attempts/deadline/
  cost 仍必须生效。
- 修改重试或预算逻辑必须同步更新并运行相关测试：
  `tests/test_retry_token_budget.py`、`tests/test_llm_retry.py`、
  `tests/test_step36_realworld.py`、`tests/test_gateway_reliability.py`、
  `tests/test_budget_ledger.py`；新增行为至少覆盖错误分类、committed 不重试、
  指数退避 + full jitter、Retry-After/deadline、预算切分与耗尽后的 fallback/终止。

## 3. 编码约束

- **不要用 `# type: ignore` / `cast` 掩盖类型错误**。先修类型本身
  （`**dict[str, str]` → `TypedDict`、协议缺成员就补、classmethod 用 TypeVar 泛型化）。
  mixin 依赖宿主属性时用文件顶部 `# mypy: disable-error-code="..."` 并在 docstring 写明宿主。
- **异常不许静默吞掉**：输入源、后台线程、事件泵的失败必须终止前台；
  "等待外部输入/事件"的循环必须能因上游死亡而退出（否则 CI 挂起而不是失败）。
- **风格与 lint**：UTF-8/LF、Python 4 空格与双引号、JS/JSON/TOML 2 空格（见
  `.editorconfig`）；行宽目标 100，`E501` 不强制。门禁只跑 `python -m ruff check`
  （`E9/F63/F7/F82` 致命规则，覆盖 `src/ scripts/ tests/`）；`ruff format` 与
  `E/F/I` 全量清理是独立任务，不要顺手 reformat 无关文件。
- **子进程输出用 `text=True, errors="replace"`**，避免解码异常掩盖真正的报错。
- **shell 脚本里全角标点不要紧贴 `$var`**（`$profile（` 会被 bash 并入变量名，`set -u` 直接中止）。
- **测试替身要满足被替换的契约**（`get_terminal_size` 的替身必须接受 `*args, **kwargs`）。
- 新增中文注释/文档保持与现有风格一致；代码标识符用英文。

## 4. 提交约定

- 一个提交一个主题；信息写**为什么改 + 验证了什么**（不要只写"fix"）。
- 交付前确认工作区干净；`.agents/`、`.specify/` 是本机脚手架，已在 `.gitignore` 中。
- 修改基线/清单（`architecture/*.toml`）必须在同一提交里解释原因。

## 5. 提交前自检清单

```text
[ ] 改动的模块测试通过，mypy 0 error，ruff 致命规则通过
[ ] 结构性改动：pytest --collect-only 0 error
[ ] 没有抬体积基线、没有新增跨阶段边、没有新增契约层 IO
[ ] 新模块已在 turn_phases.toml / 依赖白名单中声明
[ ] 异常路径不会把失败变成挂起
[ ] 重试遵守错误分类/committed/指数退避+full jitter/Retry-After/deadline；重试预算切分按总 token 的 10%-15%（默认 12%）且耗尽可见终止
[ ] 文档（CONFIG.md / ARCHITECTURE.md / docs/*）与行为同步
[ ] 新增 docs/*.md 已从 README.md「文档」列表可达
```
