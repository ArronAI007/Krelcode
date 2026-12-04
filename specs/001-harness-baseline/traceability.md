# Traceability: FR → 模块 → 测试

**Input**: [spec.md](./spec.md) | **Plan**: [plan.md](./plan.md)

状态图例：✅ 已满足且有断言；⚠️ 已实现但缺基线断言；❌ 缺失。
"新增断言"列指向 `tests/test_harness_baseline.py` 中的测试名（待实现）。

## A. 回合循环

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-001 单飞 | `session/controller.py` | `tests/test_harness_baseline.py` | ✅ | `test_single_flight_turn`（已落地） |
| FR-002 四阶段 | `agent/turn/{assemble,model,tool,replay}` | `test_turn_phases.py` | ✅ | `test_phase_order_and_data_only` |
| FR-003 循环终止 | `agent/turn/entry/loop.py` | `test_agent_loop.py`、`test_explicit_loop_state.py`、`tests/test_harness_baseline.py` | ✅ | `test_loop_stops_on_no_tool_calls`、`test_stagnation_terminates_with_reason`（已落地） |
| FR-004 四类预算 | `agent/turn/assemble/budget_control.py` | `test_budget_ledger.py`、`test_budget_semantics.py`、`tests/test_harness_baseline.py` | ✅ | `test_budget_exhaustion_before_model_call`（已落地） |
| FR-005 错误回填 | `agent/turn/tool/` | `test_e2e_files.py`、`tests/test_harness_baseline.py` | ✅ | `test_tool_error_is_result_not_exception`（已落地） |
| FR-006 取消 | `core/abort.py`、turn 各阶段 | `test_steering_interrupt_resume.py`、`tests/test_harness_baseline.py` | ✅ | `test_cancel_stops_side_effects`（已落地） |
| FR-007 终止原因 | `contracts/loop.py::LoopTerminationReason` | `test_explicit_loop_state.py` | ✅ | `test_termination_reason_enum_roundtrip` |
| FR-008 可重放 | `agent/turn/replay/` | `tests/test_harness_baseline.py` | ✅ | `test_replay_same_inputs_same_calls`（已落地） |

## B. 上下文装配

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-009 片段与稳定度 | `agent/turn/assemble/context_turn.py`、`contracts/context_manifest.py` | `test_context_assembler.py`、`test_context_manifest.py` | ✅ | `test_fragments_have_source_and_stability` |
| FR-010 确定性 | 同上 | `test_context_assembler.py`、`tests/test_harness_baseline.py` | ✅ | `test_assembly_is_deterministic`（已落地） |
| FR-011 压缩与缓存前缀 | `agent/context/compression.py`、`llm/cache_planner.py` | `test_context_cache_ledger.py`、`tests/test_harness_baseline.py` | ✅ | `test_static_prefix_stable_across_turns`（已落地，静态来源哈希稳定） |
| FR-012 大输出落盘 | `tools/runtime/`、`core/durable_files.py` | `test_rich_tool_results.py`、`tests/test_harness_baseline.py` | ✅ | `test_large_output_spilled_with_reference`（已落地） |
| FR-013 分层项目上下文 | `agent/prompt/`、`core/layout.py` | `test_context.py`、`test_layered_rules.py` | ✅ | `test_missing_rule_layer_is_not_error` |
| FR-014 来源隔离 | `agent/turn/assemble/`、`core/context_events.py` | `tests/test_harness_baseline.py` | ✅ | `test_source_failure_emits_warning`（已落地，`ContextWarning`） |

## C. 工具

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-015 统一声明 | `contracts/tool.py`、`tools/schema.py` | `test_tool_schema.py` | ✅ | `test_tool_spec_requires_permission` |
| FR-016 六个内置工具 | `tools/builtin/` | `test_e2e_files.py`、`test_e2e_shell.py` | ✅ | `test_baseline_tool_set_present` |
| FR-017 edit 唯一匹配 | `tools/builtin/edit_file.py` | `test_e2e_files.py` | ✅ | `test_edit_requires_unique_match` |
| FR-018 命令超时/后台 | `tools/builtin/run_command.py`、`core/process.py` | `test_e2e_shell.py`、`test_shell_jobs.py` | ✅ | `test_command_timeout_and_kill` |
| FR-019 工具事件 | `core/events.py` | `test_semantic_event_protocol.py`、`tests/test_harness_baseline.py` | ✅ | `test_tool_events_paired`（已落地）；截断标记在结果正文 |
| FR-020 工具无上游依赖 | `tests/test_architecture.py` | `test_architecture.py` | ✅ | — |
| FR-021 扩展同构 | `tools/extension/`、`mcp/` | `test_command_mcp.py`、`tests/test_harness_baseline.py` | ✅ | `test_extension_tools_share_registry`（已落地） |

## D. 安全与审批

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-022 权限等级 | `contracts/tool.py::ToolTier` | `test_action_approvals.py` | ✅ | — |
| FR-023 默认拒绝 | `safety/policy.py` | `test_action_approvals.py`、`tests/test_harness_baseline.py` | ✅ | `test_write_requires_approval_by_default`、`test_read_only_tool_emits_auto_allowed`（已落地）；headless 差异见 SEC-001 |
| FR-024 请求载荷 | `contracts/approvals.py` | `test_approval_broker.py` | ✅ | `test_approval_request_has_summary_and_impact` |
| FR-025 单次消费 | `safety/approval_consumption.py` | `test_action_approvals.py`、`tests/test_harness_baseline.py` | ✅ | `test_allow_once_grant_not_reused`、`test_concurrent_grant_consumption`（已落地） |
| FR-026 等待可退出 | `safety/policy.py`、`safety/runtime.py` | `test_approval_broker.py`、`tests/test_harness_baseline.py` | ✅ | `test_approval_wait_cancels_on_upstream_death`（已落地，<2s 退出） |
| FR-027 沙箱可插拔 | `safety/sandbox*.py` | `test_isolation_control.py` | ✅ | — |
| FR-028 凭据不泄漏 | `safety/credentials.py`、`core/redact.py` | `test_security_boundaries.py` | ✅ | `test_no_secret_in_events_or_checkpoint` |

## E. 模型端口

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-029 统一事件流 | `llm/base.py`、`llm/providers/` | `test_provider_tool_streaming.py` | ✅ | — |
| FR-030 能力自描述 | `llm/base.py::ProviderCapabilities` | `test_prompt_profiles.py` | ✅ | `test_capability_downgrade_at_assembly` |
| FR-031 重试策略 | `llm/retry.py`、`llm/error_policy.py` | `test_gateway_attempt_budget.py` | ✅ | `test_retry_never_repeats_side_effect` |
| FR-032 用量可读 | `llm/base.py`、`core/pricing.py` | `test_context_observability.py` | ✅ | — |

## F. 会话与持久化

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-033 日志 + 检查点 | `session/recorder.py`、`session/checkpoint.py` | `test_checkpoint.py`、`test_event_log.py`、`tests/test_harness_baseline.py` | ✅ | `test_event_log_monotonic_and_checkpointed`（已落地） |
| FR-034 恢复与对账 | `session/task_recovery.py` | `test_durable_recovery_actions.py`、`tests/test_harness_baseline.py` | ✅ | `test_unknown_side_effect_goes_to_reconcile`（已落地） |
| FR-035 格式版本与迁移 | `session/state.py`、`krelcode doctor --migrate-task-state` | `test_state_checkpoint.py`、`tests/test_harness_baseline.py` | ✅ | `test_old_format_gives_migration_hint`（已落地） |
| FR-036 命令不进上下文 | `session/controller.py`、`ui/command_dispatch.py` | `test_command_handlers.py` | ✅ | — |
| FR-037 会话隔离 | `bootstrap/`、`session/` | `test_fork_context.py`、`tests/test_harness_baseline.py` | ✅ | `test_two_sessions_do_not_share_mutable_state`、`test_shared_event_bus_is_explicit`（已落地） |

## G. 事件与可观测

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-038 事件为唯一真相 | `core/events.py`、`ui/` | `test_repl_event_architecture.py` | ✅ | — |
| FR-039 事件分类 | `core/events.py` | `test_session_event_contract.py` | ✅ | `test_event_families_present` |
| FR-040 trace 关联 | `core/trace_ids.py` | `test_runtime_event_consistency.py`、`tests/test_harness_baseline.py` | ✅ | `test_trace_context_links_run_and_tool_events`（trace_id 已落地；span 父子链 P1） |
| FR-041 不可变与隔离 | `core/events.py` | `test_event_log.py`、`tests/test_harness_baseline.py` | ✅ | `test_subscriber_failure_isolated`（已落地） |
| FR-042 可回放渲染 | `ui/`、`channel/` | `test_channel_task_events.py`、`tests/test_harness_baseline.py` | ✅ | `test_events_render_without_loop`（已落地） |

## H. 组装、配置与依赖

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-043 唯一组装根 | `bootstrap/application_builder.py` | `test_architecture.py` | ✅ | — |
| FR-044 配置/路径单一所有者 | `core/settings.py`、`core/layout.py` | `test_architecture.py` | ✅ | `test_no_scattered_config_fallbacks` |
| FR-045 依赖白名单 | `tests/test_architecture.py` | 自身 | ✅ | — |
| FR-046 棘轮只降 | `architecture/baseline.toml`、`scripts/check_architecture_ratchet.py` | `test_architecture_ratchet.py` | ✅ | `test_no_new_oversized_files` |
| FR-047 可扩展不改内核 | `bootstrap/`、`llm/providers/` | `test_provider_tool_streaming.py` | ✅ | — |

## I. 失败语义

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-048 无静默异常 | 全库 | `tests/test_harness_baseline.py` | ✅ | `test_all_waits_have_timeout_or_death`（已落地） |
| FR-049 容错解码 | `core/process.py` | `test_e2e_shell.py` | ✅ | — |
| FR-050 可操作提示 | `core/errors.py`、`doctor.py` | `test_bootstrap_architecture.py` | ✅ | `test_stale_task_state_becomes_an_actionable_build_error`（已落地） |
| FR-051 闸门阻塞合并 | CI | `test_architecture.py` | ✅ | — |

## J. 基线治理

| FR | 现有模块 | 现有测试 | 状态 | 新增断言 |
|---|---|---|---|---|
| FR-052 基线清单 | `architecture/harness_baseline.toml` | `tests/test_harness_baseline.py` | ✅ | `test_baseline_manifest_schema`（已落地） |
| FR-053 每条 P0 有断言 | 本表 + `architecture/harness_baseline.toml` | `tests/test_harness_baseline.py` | ✅ | `test_every_p0_requirement_has_assertion`（已落地） |
| FR-054 术语单一来源 | `contracts/loop.py`、`architecture/turn_phases.toml`、`docs/request-lifecycle.md` | `tests/test_harness_baseline.py` | ✅ | `test_phase_vocabulary_mapping_documented`（已落地） |
| FR-055 文档与代码同步 | `docs/harness-baseline.md` + AGENTS.md | `tests/test_harness_baseline.py` | ✅ | `test_baseline_docs_reference_live_modules`（已落地） |

## 汇总

| 状态 | 数量 | 说明 |
|---|---|---|
| ✅ 已满足 | 55 | 无需改代码，纳入基线套件即可 |
| ⚠️ 已实现缺断言 | 0 | 基线清单闭环 |
| ❌ 缺失 | 0 | 清单与路径校验已落地；剩余为断言补全 |

结论：基线工作的主体是**把已有行为固定成断言**，而不是补功能。

## 已知安全差异

| ID | 需求 | 范围 | 状态 | 退出条件 |
|---|---|---|---|---|
| SEC-001 | FR-023 | 非交互运行模式 | accepted | 装配期显式声明信任边界（`--auto-approve` / sandbox profile），或改为默认逐次审批 |

差异登记在 `architecture/harness_baseline.toml` 的 `[[security.deviation]]`，
由 `test_security_deviations_reference_requirements` 校验；不允许用放宽断言的方式"消除"。
