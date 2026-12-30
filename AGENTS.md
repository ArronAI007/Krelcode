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

### 2.1 重试与预算（强制）

- **先分类再重试**：只重试尚未向调用方产出内容、且被错误分类判定为可重试的瞬态错误；
  确定性错误、已 committed 响应和预算耗尽必须直接失败；上下文超限先压缩，不重试模型。
- **退避有界且反惊群**：使用指数退避 + full jitter；遵守 `Retry-After`、硬上限和调用 deadline；
  `Retry-After` 占主导时在其上叠加有界抖动，并在共享配额/健康组件上按 provider 错峰预约重试槽位，
  避免多代理同步唤醒再次触发限流；不得无限等待，随机源必须可注入以便测试。
- **重试次数硬上限**：任何操作（LLM 调用、任务/节点、子代理、后台作业等）最多重试
  10 次；配置超过上限必须截断或拒绝，不得通过配置绕过。
- **重试预算来自总预算**：从总 token 预算划拨 10%-15%（默认 12%）作为重试/降级专用预算；
  主执行预算与重试预算分别记账，跨 step 共享同一 turn 账本，不得重复发放。
- **预算耗尽即止损**：重试/fallback 前必须按保守估算扣减重试 token 预算；耗尽后禁止继续
  重试或降级，必须以可见错误终止；attempts、cost、deadline 等限制同时生效。
- **恢复次数有界**：主循环 step 与物理 LLM attempt 分离；上下文溢出、输出截断等恢复路径
  必须有明确上限，不得形成无界重试循环。
- **资源压力统一闭环**：上下文或预算达到 `resource_pressure_ratio`（默认 0.70，低优先级/
  后台 0.50）时进入统一评估，按 microcompact → structured compact → 重新评估 → L1
  模型降级 → L2 功能降级 → L3 人工确认 → L4 stale cache → partial/fail_closed 有界升级；
  每次决策发出 `ResourcePressureDecided`，上下文/预算阈值统一来自 `Settings`。
- **离线批处理边界**：provider-native batch 通道只接受无流式、无工具、无副作用、可延迟的
  后台纯请求（显式 `scheduling_class=background` / `priority=low` / `background=True`；
  拒绝 interactive 与过近 deadline）；禁止把多个 agent 的相似 prompt 拼成一条对话补全。
  每个 item 独立保留 custom_id、预算/任务归因、失败状态和幂等语义；批任务状态必须可恢复
  轮询，部分失败只重试失败 item；前台交互请求永不进入 batch 等待。

### 2.2 幂等与副作用（强制）

- **结果未知不得直接重试**：网络抖动、请求超时、连接中断或无法确认响应结果时，先视为
  “结果未知”，不得默认失败并自动重复请求。
- **有副作用操作必须幂等或先核对**：重试仅在“请求携带稳定幂等键并由服务端去重”或
  “重试前通过权威查询确认操作未完成/已完成”两者至少满足其一时允许；同一逻辑操作的
  重试必须复用同一幂等键，不能每次重试生成新标识。
- **未声明即可重放视为不安全**：副作用工具/操作必须显式声明幂等能力、可重放性或幂等键
  参数；未声明时按不可重放处理，不做自动重试。
- **未知状态要进入对账**：无法确认副作用是否发生时必须标记 `unknown` 并进入核对、等待
  或人工处理流程，禁止静默重试，也不得把未知当成成功或失败。
- **测试覆盖**：修改副作用、重试或恢复逻辑时必须覆盖网络超时、重复幂等键去重、重试前
  状态核对和 `unknown` 对账路径。
- **三层幂等贯通**：业务 `RuntimeTask.idempotency_key` 必须向下传递到
  `TurnRuntimeState.current_idempotency_key`、`GatewayContext.idempotency_key`、
  `ToolContext.idempotency_key`、`ActionRequest.idempotency_key` 和
  `SideEffectIdentity`；同一逻辑操作重试复用同一 key，物理 attempt 另用 attempt_id，
  相同 key 不同 payload 必须冲突拒绝；LLM 请求 key 组合业务 key 与 request_id，工具/副作用
  身份组合业务 key 与逻辑 operation/args digest，不得跨 step 或跨业务操作复用同一幂等语义。

### 2.3 分层错误处理（L1-L5，强制）

- 错误必须归入 `ErrorLayer`：L1 工具 / L2 步骤 / L3 循环 / L4 工作流 / L5 系统；
  由 `contracts/recovery.py` 的 `failure_owner` / `ErrorEnvelope` 决定唯一 owner 层与动作；
- **单一重试所有者**：下层只报告事实，不静默重试上层拥有的错误；跨层升级必须保留
  `cause_chain`、清空 `retryable` 并携带 attempt/retry budget/deadline/correlation；
- **副作用优先于重试**：`side_effect_state` 为 committed/unknown 时禁止自动重试
  （unknown 转人工核对，committed 还需按领域规则升级/补偿）；
- L1 自动重试仅允许显式纯只读/幂等且无 tool side effect、无审批 grant 的瞬时失败
  （timeout/connection/rate_limited），写操作、用户交互和确定性错误一律交上层处理；
- L5 全局事故状态（normal/degraded/draining/manual/recovering/fail_closed）只能按
  `incident_transition_allowed` 的有序路径升级/恢复；draining/manual/recovering/fail_closed
  拒绝新任务准入，manual/recovering/fail_closed 抑制自动重试，禁止从 manual/fail_closed
  直接跳回 normal。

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
[ ] 有副作用操作具备幂等键或重试前核对，结果未知时标记 unknown 并进入对账，不静默重试
[ ] 重试有界且可观测：最多 10 次、重试预算不超过总 token 预算的 10%-15%，耗尽后显式终止
[ ] 文档（CONFIG.md / ARCHITECTURE.md / docs/*）与行为同步
[ ] 新增 docs/*.md 已从 README.md「文档」列表可达
```

### 2.4 Saga 补偿编排（强制）

- 多步骤长事务必须通过 `SagaCoordinator`（`scheduling/runtime/execution/durable_recovery.py`）
  编排：步骤状态与日志持久化到 `store`（`InMemorySagaStore` / `LocalSagaStore` 原子 JSON），
  崩溃后可按已完成步骤 resume，禁止重复执行已完成步骤；
- 失败自动进入 `COMPENSATING` 并仅对已完成步骤逆序执行补偿，补偿支持显式重试上限；
  部分补偿失败必须保留 `COMPENSATION_FAILED` 与失败日志，不得伪报已补偿；
- 取消（`cancel`）同样按逆序补偿已完成步骤，无已完成步骤时进入 `CANCELLED`；
- 每步/每补偿具有稳定 `idempotency_key` / `compensation_idempotency_key`，补偿处理器
  必须可被安全重试，禁止用随机键掩盖失败；
- 测试必须覆盖成功日志、失败逆序补偿与重试、补偿失败 fail-closed、崩溃 resume、取消。
- 终态统一走 `persist_terminal_checkpoint` → 状态写入 → 终态事件 → task/environment
  资源释放；部分完成使用 `TaskStateChanged(state="partial", metadata.partial=true)` 并保留
  unfinished manifest；失败默认保留工作区/容器现场（策略可显式关闭）。
- 运行时会话在 `RunFailed` / `RunCancelled` 终态事件上自动对已 COMMITTED 且显式 opt-in
  的副作用执行逆序补偿（文件写入/编辑通过操作前 pre-image 与内部 `restore_file` 恢复）；
  UNKNOWN/PENDING 仍转人工核对；任务补偿结果投影到 `LocalSagaStore(layout.runtime_sagas)`。
- 工具注册强制补偿契约：`ToolRegistry.register` 要求所有 `side_effect.kind != NONE` 的工具
  在注册时声明 `compensation_tool` 与 `compensation_idempotent=True`；无安全自动补偿的
  工具默认使用幂等的 fail-closed `request_human_compensation`；补偿顺序必须逆序
  （后执行先补偿），补偿失败标记 `COMPENSATION_FAILED` 并发出
  `compensation_human_intervention_required` / `SideEffectConfirmationRequired` 要求人工介入，
  禁止自动重试已失败补偿。
