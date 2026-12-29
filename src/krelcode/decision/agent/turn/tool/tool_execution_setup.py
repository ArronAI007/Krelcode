"""Resolve a tool call and build its redacted execution context."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, Optional, cast, Mapping

from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.tool import (
    ToolContext,
    ToolDescriptor,
    ToolExecutionRuntime,
)
from krelcode.contracts.tool_definition_trust import (
    ToolDefinitionTrustDecision,
)
from krelcode.contracts.tool_execution import (
    ActionRequest,
    ToolExecutionResult,
    ToolIntent,
)
from krelcode.core.events import (
    PlanUpdated,
    ToolOutputDelta,
    ToolProgress,
)
from krelcode.core.messages import ToolCall
from krelcode.core.redact import StreamingRedactor
from krelcode.contracts.tool_definition_trust import tool_definition_identity
from krelcode.core.tool_prompt import ToolPromptSpec
from krelcode.decision.agent.turn.assemble.dependencies import AgentDependencies
from krelcode.decision.agent.turn.assemble.plan_event import build_plan_control_event
from krelcode.decision.agent.turn.assemble.runtime_ports import ToolTurnHostPort
from krelcode.decision.agent.turn.tool.delegation_context import build_parent_delegation_context
from krelcode.decision.agent.turn.tool.tool_interactions import request_tool_user_input
from krelcode.decision.agent.turn.tool.tool_pool import TurnToolPool
from krelcode.decision.agent.turn.tool.tool_support import redact_json


@dataclass(frozen=True)
class ResolvedTool:
    action: ActionRequest | None
    pool: TurnToolPool
    descriptor: ToolDescriptor
    prompt_spec: ToolPromptSpec
    runtime: ToolExecutionRuntime
    definition_decision: Optional[ToolDefinitionTrustDecision]


def resolve_tool_call(
    tool_call: ToolCall,
    action: ActionRequest | None,
    pool: TurnToolPool,
    dependencies: AgentDependencies,
) -> ResolvedTool | ToolExecutionResult:
    descriptor = pool.descriptor(tool_call.name)
    prompt_spec = pool.prompt_spec(tool_call.name)
    definition_decision = None
    trust = dependencies.tool_definition_trust
    if descriptor is not None and prompt_spec is not None and trust is not None:
        definition_decision = trust.evaluate(
            tool_definition_identity(descriptor, prompt_spec))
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
    return ResolvedTool(
        action=action,
        pool=pool,
        descriptor=descriptor,
        prompt_spec=prompt_spec,
        runtime=runtime,
        definition_decision=definition_decision,
    )


async def build_tool_run_context(
    host: ToolTurnHostPort,
    dependencies: AgentDependencies,
    tool_call: ToolCall,
    resolved: ResolvedTool,
) -> tuple[ToolIntent, ToolContext]:
    action = resolved.action
    descriptor = resolved.descriptor

    async def emit_progress(
        message: str,
        data: Dict[str, object],
    ) -> None:
        redactor = dependencies.redactor
        safe_message = redactor.redact(message) if redactor else message
        safe_data = (
            cast(Dict[str, object], redact_json(data, redactor.redact))
            if redactor is not None else data)
        await host._emit(ToolProgress(
            tool_call.id, tool_call.name, safe_message, safe_data))

    stream_redactor = (
        StreamingRedactor(dependencies.redactor)
        if dependencies.redactor is not None else None
    )

    async def emit_output(text: str, stream: str) -> None:
        if not text:
            return
        safe_text = stream_redactor.feed(text) if stream_redactor else text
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
            dependencies,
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
        redactor = dependencies.redactor
        def redact(text: str) -> str:
            return (redactor.redact(text) or "") if redactor is not None else text

        dependencies.working_context_store.record_plan(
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
            build_plan_control_event(
                control,
                turn_id=host._current_turn_id,
                redactor=dependencies.redactor,
            ))
        dependencies.working_context_store.record_plan(
            items,
            statuses,
            active_index=active_index,
            explanation=explanation,
            turn_id=host._current_turn_id,
        )
        host._turn_tool_context = replace(
            host._turn_tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )
        host.tool_context = replace(
            host.tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )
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
    lease = getattr(host, "_environment_leases", {}).get(
        str(getattr(host, "current_task_id", "") or ""))
    lease_metadata = (
        getattr(lease, "metadata", {}) if lease is not None else {})
    container_session = (
        lease_metadata.get("container_session")
        if isinstance(lease_metadata, Mapping) else None)
    lifecycle = getattr(host, "environment_lifecycle", None)
    container_manager = getattr(lifecycle, "container_sessions", None)
    if container_manager is None:
        pool = getattr(host, "environment_pool", None)
        container_manager = getattr(
            getattr(pool, "lifecycle", None),
            "container_sessions",
            None,
        )
    execution_ctx = replace(
        host._turn_tool_context,
        tool_descriptor=descriptor,
        container_session=(
            container_session
            if isinstance(container_session, Mapping) else None),
        container_session_manager=container_manager,
        idempotency_key=str(
            getattr(host, "current_idempotency_key", "") or ""),
        tool_catalog=resolved.pool,
        progress_emitter=emit_progress,
        output_emitter=emit_output,
        input_requester=request_user_input,
        plan_emitter=emit_plan,
        plan_control_emitter=emit_plan_control,
        delegation_parent=delegation_parent,
        delegation_usage_recorder=usage_recorder,
        principal_digest=principal_digest,
        delegation_id=str(contract_metadata.get("delegation_id") or ""),
        delegation_digest=str(
            contract_metadata.get("delegation_contract_hash") or ""),
        waiting_emitter=host._enter_waiting,
        resume_emitter=host._resume_waiting,
        durable_operation_recorder=(
            lambda operation:
            host._record_durable_tool_operation(tool_call, operation)
        ),
    )
    return ToolIntent(
        call=tool_call,
        descriptor=descriptor,
        parameters=resolved.prompt_spec.parameters,
        context=execution_ctx,
        action=action,
    ), execution_ctx


__all__ = [
    "ResolvedTool",
    "build_tool_run_context",
    "resolve_tool_call",
]
