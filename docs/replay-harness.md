# Trace → Test：Krelcode Agent 回放测试 Harness

`scheduling/benchmarks/replay_harness.py`（核心）与 `replay_cli.py`（CLI）把真实失败/
成功轨迹转成可重复、无外部依赖的回放测试 fixture，并接入回归门禁。它是**离线
benchmark/评测层**：不进入 `decision/agent/turn` 主循环，不执行真实工具调用，不访问
网络/数据库/第三方 API。

## 四类能力

### 1. Trace 脱敏与裁剪

`build_replay_fixture(events, ...)`：

- 事件轨迹经白名单字段投影 + `redact_obvious_secrets` 脱敏 + 有界裁剪；
- 递归清理工具参数/结果/metadata/final_output/metrics 中的 secret 字段和常见凭据模式；
- 输出 `redaction_report`（脱敏字段数、截断字段数、`leak_scan=passed`）与
  `truncation_report`（事件/action/文本裁剪上限与丢弃数）；
- 生成后执行递归泄漏扫描，发现残留 secret 模式或 secret key 直接拒绝生成
  （`secret_leak`）；
- 使用已有 `trace_replay.assess_replay_safety()` 检测副作用：`committed/unknown/pending`
  默认拒绝生成（`replay_unsafe`）；只有显式 `allow_unsafe_replay=True` 才允许，
  且 fixture 会保留 `replay_safe=false` 供门禁识别；
- 不声称回放与原执行等价：fixture 明确携带 `derived/lossy/non-authoritative` provenance。

### 2. 工具 Mock

`derive_actions_and_mocks()` 从 trace 的 `tool_call_started/tool_call_completed` 派生：

- `actions`: 脱敏后的工具名、参数、`arguments_digest`、调用序号；
- `tool_mocks`: `ToolMockSpec` 固定响应，支持 `success/error/timeout_before_execution/
  timeout_after_execution`、`side_effect_status`（`none/simulated/committed/unknown`）；
- `ReplayToolRegistry` 按 `(tool_name, args_digest, occurrence)` 严格匹配；出现未声明工具、
  参数不匹配或缺少 mock 时返回 `unexpected_tool_call` 并让硬门禁失败；
- 任何 mock 结果都标记 `mocked=true`、`external_system_called=false`。

### 3. 结果断言

硬断言（authoritative，决定 `passed`）：

- `expected_tool_sequence` / `required_tools` / `forbidden_tools` / `max_tool_calls`
- 预算：`max_tokens`、`max_cost`、`max_steps`、`max_retries`（指标缺失时 fail-closed）
- `final_output_schema`（零依赖 JSON Schema 子集：type/required/properties/items/enum/
  const/minimum/maximum/additionalProperties）
- `forbid_side_effects` + `allowed_side_effect_statuses`
- `forbid_secret_leak`（观测结果/final_output 泄漏扫描）

语义断言（derived，非权威）：

- `ReplayHarness(semantic_judge=...)` 接受可注入 Judge provider（`score(packet)`）；
- 输出 `semantic={provider, score, passed, rationale, authoritative:false, blocking:false}`；
- 语义错误只记录在 `semantic.error`，**永远不修改硬断言结果**，也不能阻断/放行硬门禁。

### 4. 回归门禁

- `save_replay_fixture()` 将 fixture 保存到
  `.krelcode/observability/replay-fixtures/<fixture_id>.json`（0600，原子写入，
  `fixture_digest` 防篡改）；
- 失败报告可通过 `promote_replay_failure()` 提升为
  `RegressionCase`（默认 `original_failure`；带 `metadata.safety/adversarial` 时为
  `safety_adversarial`），并可用 `save_replay_regression_case()` 写入
  `.krelcode/observability/replay-regressions/`；
- `run_replay_gate()` / `benchmark replay --run-all --gate` 执行全部已保存 fixtures：
  任意历史 fixture 硬断言失败（或 fixture 被篡改/不安全）都会让 gate 失败并返回退出码 2。

## CLI

```bash
# 1) 从真实/脱敏事件文件生成 fixture 并保存
krelcode benchmark replay --events events.json --fixture-id fix-login \
  --save-fixture --json

# 2) 回放单个 fixture；失败时提升为回归用例
krelcode benchmark replay --fixture .krelcode/observability/replay-fixtures/fix-login.json \
  --promote-failure --save-fixture --json --gate

# 3) 回放全部历史 fixture（CI / 发布门禁）
krelcode benchmark replay --run-all --gate --json

# 4) 查看已保存 fixtures
krelcode benchmark replay --list --json
```

- `--events` 支持 JSON 数组、JSON object（含 `events`）与 JSONL；
- `--gate` 失败退出码 2；非 gate 模式失败退出码 1；
- 默认不修改调用方 workspace：只有 `--save-fixture` 才写入 fixture/回归文件。

## 边界与限制

- 回放只执行 mock 工具，不重放真实外部服务、文件系统副作用或第三方 API；
- 未覆盖完整任务快照/依赖版本时，fixture 不是原执行的等价复现；
- 带 `committed/unknown` 副作用证据的轨迹默认拒绝；`--allow-unsafe-replay` 仅用于
  明确审计的隔离评测；
- LLM Judge 语义评分不是发布硬门禁；安全/审批/副作用/预算必须由确定性断言把关；
- 新工具/MCP/插件/审批/网络/安全逻辑变更时，应补对应回放 fixture 与
  `SAFETY_ADVERSARIAL`/`ORIGINAL_FAILURE` 回归用例。
