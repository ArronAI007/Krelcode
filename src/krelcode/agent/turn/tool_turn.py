"""Tool execution side of an agent turn.

``ToolBatchExecutor`` owns the safety and state boundaries around tool calls:
stream scheduling, schema validation, approval, hooks, output redaction,
large-output persistence, result events and history/working-context writes.
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any, Callable, Dict, List, Mapping, Optional, cast

from krelcode.core.events import (
    ErrorOccurred,
    PermissionDenied,
    PlanUpdated,
    ActionStateChanged,
    ToolCallCompleted,
    ToolCallStarted,
    ToolOutputDelta,
    ToolProgress,
    UserInputRequested,
    UserInputResolved,
)
from krelcode.core.messages import (
    INVALID_ARGUMENTS_KEY,
    Message,
    ToolCall,
    ToolResultBlock,
)
from krelcode.contracts.governance import (
    GovernanceDecision,
    PolicyVersion,
    SecurityDecisionValue,
)
from krelcode.contracts.tool import ToolDescriptor, ToolExecutionRuntime, ToolResult
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.contracts.plan import PlanControl
from krelcode.agent.turn.plan_event import build_plan_control_event
from krelcode.agent.turn.delegation_context import (
    build_parent_delegation_context,
)
from krelcode.agent.turn.observation import (
    tool_observation,
    tool_wait_kind,
)
from krelcode.agent.turn.tool_interactions import request_tool_user_input
from krelcode.agent.turn.tool_support import (
    build_tool_execution_facts,
    call_signature,
    persist_tool_output,
    persisted_output_path,
    redact_json,
)
from krelcode.agent.turn.budget_control import (
    BudgetControlHost,
    budget_denial_result,
    reserve_high_risk_action,
    reserve_tool_call,
)
from krelcode.contracts.tool_execution import (
    ActionRequest,
    ActionStatus,
    ActionResultStatus,
    ToolExecutionResult,
    ToolIntent,
)
from krelcode.agent.turn.action_plane import (
    build_action_request, commit_action_patch, emit_action_state,
    execution_fence_result, finalize_action_result,
)
from krelcode.tools.schema import validate_tool_arguments
from krelcode.agent.turn.dependencies import AgentDependencies
from krelcode.agent.turn.runtime_ports import ToolTurnHostPort
from krelcode.agent.turn.media_turn import ingest_tool_media
from krelcode.agent.turn.tool_result_redaction import redact_tool_block
from krelcode.agent.turn.streaming_tools import StreamingToolExecutor
from krelcode.agent.turn.action_interrupt import execute_with_action_interrupt
from krelcode.agent.turn.tool_pool import TurnToolPool
from krelcode.agent.turn.tool_result_metadata import build_tool_result_metadata
from krelcode.safety.tool_definition_trust import tool_definition_identity
from krelcode.agent.turn.tool_governance import (
    _emit_security_decision,
    _governance_request,
    _security_decision,
)
from krelcode.agent.turn.approval_runtime import (
    action_final_status,
    apply_action_approval,
    emit_authorized_action,
    reserve_approval_consumption,
    settle_approval_consumption,
)
class ToolBatchExecutor:
    """Execute and persist model-requested tools without owning the turn loop."""

    def __init__(
        self,
        host: ToolTurnHostPort,
        dependencies: AgentDependencies,
    ) -> None:
        self.host = host
        self.dependencies = dependencies

    def streaming_executor(self, pool: TurnToolPool) -> StreamingToolExecutor:
        async def run_and_record(
            tool_call: ToolCall,
        ) -> ToolExecutionResult:
            result = await self.run_stream_tool(tool_call)
            await self.host._record_tool_invocation_result(
                tool_call, result)
            return result

        return StreamingToolExecutor(pool, run_and_record)

    async def apply_results(
        self,
        tool_calls: List[ToolCall],
        results: List[ToolExecutionResult],
    ) -> Optional[str]:
        """Append results in model order and return a loop-guard reason."""
        host = self.host
        redactor = self.dependencies.redactor
        for tool_call, execution_result in zip(tool_calls, results):
            result = execution_result.to_tool_result()
            descriptor = host._current_tool_pool().descriptor(tool_call.name)
            metadata = build_tool_result_metadata(
                tool_call.name,
                result.data,
                is_error=result.is_error,
                turn_id=host._current_turn_id,
                arguments=tool_call.arguments,
                redactor=redactor.redact if redactor else None,
                descriptor=descriptor,
            )
            media_error = await ingest_tool_media(
                self.dependencies.media_memory,
                tool_call,
                result,
                task_id=host.current_task_id,
                turn_id=host._current_turn_id,
                tool_context=self.dependencies.tool_context,
            )
            if media_error:
                await host._emit(ErrorOccurred(
                    media_error, "media_memory.ingest_tool_result"))
            persisted_path = persisted_output_path(result.content)
            if persisted_path:
                metadata["full_output_path"] = persisted_path
            host.history.append(
                Message.tool_result(
                    tool_call.id,
                    result.content,
                    blocks=list(result.blocks) or None,
                    tool_name=tool_call.name,
                    is_error=result.is_error,
                    metadata=metadata,
                )
            )
            patch = execution_result.state_patch
            if patch is not None:
                commit_action_patch(
                    self.dependencies.working_context_store,
                    patch,
                    tool_call=tool_call,
                    result=result,
                    turn_id=host._current_turn_id,
                )
            else:
                self.dependencies.working_context_store.record_tool_result(
                    tool_call,
                    result,
                    turn_id=host._current_turn_id,
                )
            signature = call_signature(tool_call)
            if result.is_error:
                host._failure_counts[signature] = (
                    host._failure_counts.get(signature, 0) + 1)
                if (
                    host._failure_counts[signature]
                    >= self.dependencies.repeat_failure_limit
                ):
                    return (
                        f"同一调用连续失败 {host._failure_counts[signature]} 次: "
                        f"{signature}"
                    )
            else:
                host._failure_counts.pop(signature, None)
        return None

    async def run_stream_tool(self, tool_call: ToolCall) -> ToolExecutionResult:
        """Execute one streamed call and publish completion immediately."""
        await self.host._before_tool_execution(tool_call)
        await self.host._emit(ToolCallStarted(tool_call))
        try:
            result = await self.execute_one(tool_call)
            published = await self.publish_tool_result(tool_call, result)
            await self.host._record_observation(tool_observation(
                turn_id=self.host._current_turn_id,
                tool_call=tool_call,
                result=published,
            ))
            return published
        finally:
            if self.host._turn_abort_signal.action_only:
                self.host._turn_abort_signal.reset()

    async def publish_tool_result(
        self, tool_call: ToolCall, result: ToolExecutionResult,
    ) -> ToolExecutionResult:
        """Redact, persist and publish a tool result as soon as it completes."""
        redactor = self.dependencies.redactor
        legacy = result.to_tool_result()
        content = redactor.redact(legacy.content) if redactor else legacy.content
        inline_content = self.persist_large_output(tool_call, content)
        legacy.content = inline_content
        if redactor is not None:
            legacy.blocks = tuple(
                self._redact_tool_block(block) for block in legacy.blocks)
            legacy.data = cast(
                Dict[str, Any], redact_json(legacy.data, redactor.redact))
        await self.host._emit(
            ToolCallCompleted(
                tool_call,
                inline_content,
                legacy.is_error,
                legacy.blocks,
                dict(legacy.data),
                dict(result.diagnostics),
                execution=build_tool_execution_facts(
                    result,
                    redactor.redact if redactor is not None else None,
                ),
                source_timestamp=float(result.ended_at or time.time()),
            )
        )
        task_cost_ledger = getattr(self.host, "task_cost_ledger", None)
        record_tool_execution = getattr(
            task_cost_ledger, "record_tool_execution", None)
        if callable(record_tool_execution):
            record_tool_execution(
                business_task_id=self.host.current_business_task_id,
                runtime_execution_id=(
                    self.host.current_runtime_execution_id
                    or self.host.current_task_id),
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                result=result,
            )
        return replace(
            result,
            content=legacy.content,
            is_error=legacy.is_error,
            blocks=legacy.blocks,
            data=dict(legacy.data),
        )

    def _redact_tool_block(self, block: ToolResultBlock) -> ToolResultBlock:
        return redact_tool_block(block, self.dependencies.redactor)

    def persist_large_output(self, tool_call: ToolCall, content: str) -> str:
        """Store full large output and keep a truncated reference in history."""
        return persist_tool_output(
            tool_call,
            content,
            workspace_root=self.dependencies.workspace_root,
            inline_limit=self.dependencies.tool_output_inline_limit,
            history_size=len(self.host.history),
        )

    async def execute_one(self, tool_call: ToolCall) -> ToolExecutionResult:
        host = self.host
        descriptor = host._current_tool_pool().descriptor(tool_call.name)
        action = build_action_request(
            host,
            tool_call,
            descriptor or ToolDescriptor(),
            host._turn_tool_context,
        )
        started_at = time.time()
        host.current_action_id = action.action_id if action is not None else ""
        await emit_action_state(
            host,
            action,
            ActionStatus.REQUESTED,
            detail={"tool_call_id": tool_call.id},
        )
        try:
            result = await self._execute_one_impl(
                tool_call, action, started_at)
            result = finalize_action_result(
                action, tool_call, result, started_at=started_at)
            action_request = result.evidence.get("action_request")
            action_request = (
                dict(action_request)
                if isinstance(action_request, Mapping) else {})
            action_metadata = action_request.get("metadata")
            action_metadata = (
                action_metadata
                if isinstance(action_metadata, Mapping) else {})
            consumption = await settle_approval_consumption(host, result)
            if consumption:
                result = replace(
                    result,
                    diagnostics={
                        **dict(result.diagnostics),
                        "approval_consumption": consumption,
                    },
                )
            await emit_action_state(
                host,
                action,
                action_final_status(result.status),
                detail={
                    "tool_call_id": tool_call.id,
                    "retryable": result.retryable,
                    "error_kind": result.diagnostics.get("error_kind", ""),
                    "result_status": ActionResultStatus(result.status).value,
                    "actor_id": result.executed_actor,
                    "environment": dict(result.environment),
                    "capability_version": result.capability_version,
                    "started_at": result.started_at,
                    "ended_at": result.ended_at,
                    "artifact_refs": list(result.artifact_refs),
                    "raw_result_ref": result.raw_result_ref,
                    "verification": result.evidence.get(
                        "verification", {}),
                    "source_provenance": (
                        action_request.get("provenance", {})
                    ),
                    "tool_definition": (
                        action_metadata.get("tool_definition", {})
                    ),
                },
            )
            return result
        finally:
            host.current_action_id = ""

    async def _execute_one_impl(
        self,
        tool_call: ToolCall,
        action: ActionRequest | None,
        started_at: float,
    ) -> ToolExecutionResult:
        host = self.host
        deps = self.dependencies
        pool = host._current_tool_pool()
        descriptor = pool.descriptor(tool_call.name)
        prompt_spec = pool.prompt_spec(tool_call.name)
        definition_decision = None
        if (
            descriptor is not None
            and prompt_spec is not None
            and self.dependencies.tool_definition_trust is not None
        ):
            definition_decision = (
                self.dependencies.tool_definition_trust.evaluate(
                    tool_definition_identity(descriptor, prompt_spec)))
            if action is not None:
                action = replace(
                    action,
                    metadata={
                        **dict(action.metadata),
                        "tool_definition": definition_decision.to_dict(),
                    },
                )
        unavailable_reason = pool.unavailable_reason(tool_call.name)
        if unavailable_reason is not None:
            runtime = (
                descriptor.resolved_execution_runtime
                if descriptor is not None else ToolExecutionRuntime.LOCAL
            )
            return ToolExecutionResult(
                content=(
                    f"工具在本轮不可用: {tool_call.name}"
                    f"（{unavailable_reason}；当前已暴露工具: "
                    f"{', '.join(pool.advertised_names()) or '无'}）"
                ),
                is_error=True,
                runtime=runtime,
                diagnostics={
                    "source": (
                        descriptor.source.value
                        if descriptor is not None else "unknown"),
                    "runtime": runtime.value,
                    "error_kind": "tool_unavailable",
                },
            )
        if descriptor is None or prompt_spec is None:
            return ToolExecutionResult(
                content=(
                    f"未知工具: {tool_call.name}（本轮可用工具: "
                    f"{', '.join(pool.advertised_names()) or '无'}）"
                ),
                is_error=True,
                runtime=ToolExecutionRuntime.LOCAL,
                diagnostics={"error_kind": "unknown_tool"},
            )
        runtime = descriptor.resolved_execution_runtime
        if not pool.is_executable(tool_call.name):
            return ToolExecutionResult(
                content=(
                    f"工具不可执行: {tool_call.name}（本轮可用工具: "
                    f"{', '.join(pool.advertised_names()) or '无'}）"
                ),
                is_error=True,
                runtime=runtime,
                diagnostics={
                    "source": descriptor.source.value,
                    "runtime": runtime.value,
                    "error_kind": "tool_not_executable",
                },
            )

        async def emit_progress(
            message: str, data: Dict[str, object],
        ) -> None:
            redactor = deps.redactor
            safe_message = redactor.redact(message) if redactor else message
            safe_data = (
                cast(Dict[str, object], redact_json(data, redactor.redact))
                if redactor is not None else data)
            await host._emit(ToolProgress(
                tool_call.id, tool_call.name, safe_message, safe_data))

        async def emit_output(text: str, stream: str) -> None:
            if not text:
                return
            redactor = deps.redactor
            safe_text = redactor.redact(text) if redactor else text
            if safe_text:
                await host._emit(ToolOutputDelta(
                    tool_call.id, tool_call.name, safe_text, stream))

        async def request_user_input(
            prompt: str,
            options: tuple[str, ...],
            allow_free_text: bool,
        ) -> Optional[str]:
            return await request_tool_user_input(
                host,
                deps,
                prompt,
                options,
                allow_free_text,
            )

        async def emit_plan(
            items: tuple[str, ...],
            statuses: tuple[str, ...],
            active_index: int,
            explanation: str,
        ) -> None:
            redactor = deps.redactor
            if redactor is not None:
                redact: Callable[[str], str] = redactor.redact
            else:
                redact = lambda text: text
            deps.working_context_store.record_plan(
                items,
                statuses,
                active_index=active_index,
                explanation=redact(explanation),
                turn_id=host._current_turn_id,
            )
            await host._emit(PlanUpdated(
                items=tuple(redact(item) for item in items),
                active_index=active_index,
                statuses=tuple(redact(status) for status in statuses),
                explanation=redact(explanation),
                turn_id=host._current_turn_id,
            ))

        async def emit_plan_control(control: PlanControl) -> None:
            event, items, statuses, active_index, explanation = (
                build_plan_control_event(control, turn_id=host._current_turn_id, redactor=deps.redactor))
            deps.working_context_store.record_plan(
                items,
                statuses,
                active_index=active_index,
                explanation=explanation,
                turn_id=host._current_turn_id,
            )
            host._turn_tool_context = replace(
            host._turn_tool_context, plan_control=control,
            plan_control_mode=control.mode)
            await host._emit(event)
        delegation_parent, usage_recorder = build_parent_delegation_context(
            host,
            tool_call.id,
        )
        contract_metadata = (
            host.agent_contract.metadata
            if host.agent_contract is not None else {}
        )
        principal = host._turn_tool_context.principal
        principal_digest = (
            str(getattr(principal, "identity_digest", "") or "")
            if principal is not None else ""
        )
        execution_ctx = replace(
            host._turn_tool_context,
            tool_descriptor=descriptor,
            tool_catalog=pool,
            progress_emitter=emit_progress,
            output_emitter=emit_output,
            input_requester=request_user_input,
            plan_emitter=emit_plan,
            plan_control_emitter=emit_plan_control,
            delegation_parent=delegation_parent,
            delegation_usage_recorder=usage_recorder,
            principal_digest=principal_digest,
            delegation_id=str(
                contract_metadata.get("delegation_id") or ""),
            delegation_digest=str(
                contract_metadata.get("delegation_contract_hash") or ""),
            waiting_emitter=host._enter_waiting, resume_emitter=host._resume_waiting,
            durable_operation_recorder=(
                lambda operation:
                host._record_durable_tool_operation(tool_call, operation)
            ),
        )
        intent = ToolIntent(
            call=tool_call,
            descriptor=descriptor,
            parameters=prompt_spec.parameters,
            context=execution_ctx,
            action=action,
        )

        if tool_call.has_invalid_arguments:
            return ToolExecutionResult(
                content=(
                    "工具参数不是合法 JSON: "
                    f"{tool_call.arguments[INVALID_ARGUMENTS_KEY]!r}"
                ),
                is_error=True,
                runtime=runtime,
                diagnostics={
                    "source": descriptor.source.value,
                    "runtime": runtime.value,
                    "error_kind": "invalid_arguments_json",
                },
            )
        validation_errors = validate_tool_arguments(
            intent.parameters, tool_call.arguments)
        if validation_errors:
            rendered = [error.render() for error in validation_errors[:20]]
            if len(validation_errors) > 20:
                rendered.append(f"…另有 {len(validation_errors) - 20} 个错误")
            return ToolExecutionResult(
                content=(
                    f"工具参数校验失败: {tool_call.name}\n- "
                    + "\n- ".join(rendered)
                ),
                is_error=True,
                runtime=runtime,
                diagnostics={
                    "source": descriptor.source.value,
                    "runtime": runtime.value,
                    "error_kind": "schema_validation",
                },
            )
        if action is not None:
            fence_result = execution_fence_result(
                execution_ctx, action, descriptor, runtime)
            if fence_result is not None:
                return fence_result
        if action is not None:
            await emit_action_state(host, action, ActionStatus.VALIDATED)
        budget_error = await reserve_tool_call(
            cast(BudgetControlHost, host), tool_call)
        if budget_error:
            return ToolExecutionResult.from_tool_result(
                budget_denial_result(
                    runtime,
                    descriptor.source.value,
                    budget_error,
                    "tool_budget_exceeded",
                ),
                runtime=runtime,
            )
        governance_request = _governance_request(
            host, execution_ctx, descriptor, tool_call, action)
        governance_decision = (
            await deps.control_plane.evaluate(governance_request)
            if deps.control_plane is not None
            else GovernanceDecision(
                allowed=True,
                policy_version=PolicyVersion(source="agent-local"),
                permission_mode=governance_request.runtime.permission_mode,
                tool_allowlist=governance_request.runtime.tool_allowlist,
                sandbox_profile=governance_request.sandbox_profile,
                audit=governance_request.audit,
            )
        )
        execution_ctx = replace(
            execution_ctx,
            runtime=replace(
                execution_ctx.runtime,
                permission_mode=governance_decision.permission_mode,
            ),
            governance_decision=governance_decision,
        )
        if not governance_decision.allowed:
            await _emit_security_decision(
                host,
                tool_call,
                governance_decision.security_decision,
            )
            return ToolExecutionResult(
                content=f"治理控制面拒绝工具执行: {governance_decision.reason}",
                is_error=True,
                runtime=runtime,
                diagnostics={
                    "source": descriptor.source.value,
                    "runtime": runtime.value,
                    "error_kind": "governance_denied",
                    "governance_decision": governance_decision.decision_hash,
                    "security_decision": (
                        governance_decision.security_decision.decision_hash),
                },
            )
        pre_hook = await host._before_tool_hook(tool_call)
        if pre_hook.blocked:
            security_decision = _security_decision(
                governance_decision,
                tool_call,
                decision=SecurityDecisionValue.DENY,
                policy_id="pre-tool-hook",
                reason=pre_hook.reason,
            )
            await _emit_security_decision(host, tool_call, security_decision)
            return ToolExecutionResult(
                content=f"PreToolUse Hook 阻止执行: {pre_hook.reason}",
                is_error=True,
                data={"hook_blocked": True, "hook_trigger": "pre_tool_use"},
                runtime=runtime,
                diagnostics={
                    "source": descriptor.source.value,
                    "runtime": runtime.value,
                    "error_kind": "hook_blocked",
                    "security_decision": security_decision.decision_hash,
                },
            )

        policy_id = "governance"
        approval_id = ""
        policy_reason = ""
        matched_rule_ids: tuple[str, ...] = ()
        high_risk_action = False
        approval_grant = None
        if deps.policy is not None:
            await execution_ctx.emit_progress("安全策略检查中")
            if (
                action is not None
                and governance_decision.security_decision.decision
                is SecurityDecisionValue.REQUIRE_APPROVAL
            ):
                await emit_action_state(
                    host, action, ActionStatus.WAITING_APPROVAL)
            try:
                policy_decision = await deps.policy.check(
                    tool_call, execution_ctx)
            except Exception as e:
                await host._emit(ErrorOccurred(str(e), "policy.check"))
                await host._emit(PermissionDenied(tool_call, str(e)))
                security_decision = _security_decision(
                    governance_decision,
                    tool_call,
                    decision=SecurityDecisionValue.DENY,
                    policy_id="policy.check",
                    reason=str(e),
                )
                await _emit_security_decision(
                    host, tool_call, security_decision)
                return ToolExecutionResult(
                    content=f"审批检查失败，已拒绝执行: {e}",
                    is_error=True,
                    runtime=runtime,
                    diagnostics={
                        "source": descriptor.source.value,
                        "runtime": runtime.value,
                        "error_kind": "policy_exception",
                        "security_decision": security_decision.decision_hash,
                    },
                )
            policy_id = policy_decision.policy_id
            approval_id = policy_decision.approval_id
            policy_reason = policy_decision.reason
            approval_grant = policy_decision.grant
            matched_rule_ids = tuple(policy_decision.matched_rule_ids)
            requires_contract_approval = (
                governance_decision.security_decision.decision
                is SecurityDecisionValue.REQUIRE_APPROVAL
            )
            high_risk_action = (
                requires_contract_approval or bool(approval_id))
            if (
                policy_decision.allowed
                and requires_contract_approval
                and not approval_id
            ):
                reason = "AgentContract 要求人工审批，但审批策略未产生批准记录"
                security_decision = _security_decision(
                    governance_decision,
                    tool_call,
                    decision=SecurityDecisionValue.DENY,
                    policy_id="contract-approval",
                    reason=reason,
                )
                await _emit_security_decision(
                    host, tool_call, security_decision)
                return ToolExecutionResult(
                    content=f"操作被安全策略拒绝: {reason}",
                    is_error=True,
                    runtime=runtime,
                    diagnostics={
                        "source": descriptor.source.value,
                        "runtime": runtime.value,
                        "error_kind": "contract_approval_missing",
                        "security_decision": (
                            security_decision.decision_hash),
                    },
                    )
            if not policy_decision.allowed:
                await host._emit(PermissionDenied(
                    tool_call, policy_decision.reason))
                security_decision = _security_decision(
                    governance_decision,
                    tool_call,
                    decision=SecurityDecisionValue.DENY,
                    policy_id=policy_id,
                    approval_id=approval_id,
                    reason=policy_reason,
                    matched_rule_ids=(
                        policy_decision.matched_rule_ids),
                )
                await _emit_security_decision(
                    host, tool_call, security_decision)
                return ToolExecutionResult(
                    content=f"操作被安全策略拒绝: {policy_decision.reason}",
                    is_error=True,
                    runtime=runtime,
                    diagnostics={
                        "source": descriptor.source.value,
                        "runtime": runtime.value,
                        "error_kind": "permission_denied",
                        "security_decision": security_decision.decision_hash,
                    },
                )

        if approval_grant is not None and action is not None:
            action, approval_error = await apply_action_approval(
                host,
                action,
                approval_grant,
                governance_decision,
                tool_call,
                descriptor,
                runtime,
                execution_ctx,
            )
            if approval_error is not None:
                return approval_error
            if (
                definition_decision is not None
                and definition_decision.requires_reauthorization
                and self.dependencies.tool_definition_trust is not None
            ):
                self.dependencies.tool_definition_trust.approve(
                    definition_decision.identity,
                    approved_by=(
                        f"approval:{approval_grant.grant_id}"
                        if approval_grant is not None
                        else "policy-approval"
                    ),
                    metadata={
                        "previous_fingerprint": (
                            definition_decision.approved_fingerprint),
                        "tool_call_id": tool_call.id,
                    },
                )
        if (
            not high_risk_action
            and governance_decision.security_decision.decision
            is SecurityDecisionValue.REQUIRE_APPROVAL
        ):
            high_risk_action = True
        if (
            governance_decision.security_decision.decision
            is SecurityDecisionValue.REQUIRE_APPROVAL
            and not approval_id
        ):
            reason = "AgentContract 要求人工审批，但没有可用审批器"
            security_decision = _security_decision(
                governance_decision,
                tool_call,
                decision=SecurityDecisionValue.DENY,
                policy_id="contract-approval",
                reason=reason,
            )
            await _emit_security_decision(
                host, tool_call, security_decision)
            return ToolExecutionResult(
                content=f"操作被安全策略拒绝: {reason}",
                is_error=True,
                runtime=runtime,
                diagnostics={
                    "source": descriptor.source.value,
                    "runtime": runtime.value,
                    "error_kind": "contract_approval_missing",
                    "security_decision": (
                        security_decision.decision_hash),
                },
            )

        if high_risk_action:
            high_risk_error = await reserve_high_risk_action(
                cast(BudgetControlHost, host))
            if high_risk_error:
                return ToolExecutionResult.from_tool_result(
                    budget_denial_result(
                        runtime,
                        descriptor.source.value,
                        high_risk_error,
                        "high_risk_budget_exceeded",
                    ),
                    runtime=runtime,
                )

        if approval_grant is not None and action is not None:
            action, consumption_error = await reserve_approval_consumption(
                host,
                action,
                approval_grant,
                governance_decision,
                tool_call,
                descriptor,
                runtime,
            )
            if consumption_error is not None:
                return consumption_error

        security_decision = _security_decision(
            governance_decision,
            tool_call,
            decision=SecurityDecisionValue.ALLOW,
            policy_id=policy_id,
            approval_id=approval_id,
            reason=policy_reason or governance_decision.reason,
            matched_rule_ids=matched_rule_ids,
        )
        security_decision = await emit_authorized_action(
            host, action, security_decision, approval_grant)
        governance_decision = replace(
            governance_decision,
            security_decision=security_decision,
        )
        execution_ctx = replace(
            execution_ctx,
            governance_decision=governance_decision,
        )
        intent = ToolIntent(
            call=tool_call,
            descriptor=descriptor,
            parameters=prompt_spec.parameters,
            context=execution_ctx,
            action=action,
        )
        await _emit_security_decision(host, tool_call, security_decision)
        await execution_ctx.emit_progress("开始执行")
        if action is not None:
            await emit_action_state(host, action, ActionStatus.RUNNING)
        wait_kind = tool_wait_kind(tool_call.name)
        if wait_kind is not None:
            await host._enter_waiting(WaitCondition(
                kind=wait_kind,
                request_id=tool_call.id,
                reason=f"{tool_call.name} 等待外部完成",
            ))
            if action is not None:
                await emit_action_state(
                    host, action, ActionStatus.WAITING_RESULT)
        try:
            result = await execute_with_action_interrupt(
                host,
                lambda: deps.execution_runtime.execute(intent),
                intent,
                action_id=(
                    action.action_id if action is not None else ""),
                source=descriptor.source.value,
            )
        finally:
            if wait_kind is not None:
                await host._resume_waiting(tool_call.id)
        result = replace(
            result,
            diagnostics={
                **dict(result.diagnostics),
                "security_decision": security_decision.decision_hash,
            },
        )
        if result.diagnostics.get("error_kind") == "runtime_exception":
            await host._emit(ErrorOccurred(
                result.content.removeprefix("工具执行出错: "),
                tool_call.name,
            ))

        post_hook = await host._after_tool_hook(
            tool_call, result.to_tool_result())
        contexts = (*pre_hook.context, *post_hook.context)
        if contexts:
            blocks = "\n\n".join(
                f"<hook_context>\n{item}\n</hook_context>" for item in contexts)
            result = replace(
                result,
                content=(result.content + "\n\n" + blocks).strip(),
            )
        return result
__all__ = ["ToolBatchExecutor"]
