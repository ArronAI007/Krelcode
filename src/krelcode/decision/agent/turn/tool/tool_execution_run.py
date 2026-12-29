"""Authorized tool wait/execute/post-hook mechanics."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from krelcode.contracts.governance import SecurityDecision
from krelcode.contracts.loop import WaitCondition
from krelcode.contracts.tool import (
    SideEffectKind,
    ToolContext,
    ToolDescriptor,
)
from krelcode.contracts.tool_execution import (
    ActionRequest,
    ActionResultStatus,
    ActionStatus,
    ToolExecutionResult,
    ToolIntent,
)
from krelcode.core.events import ErrorOccurred
from krelcode.core.hooks import HookResult
from krelcode.core.messages import ToolCall
from krelcode.decision.agent.turn.assemble.dependencies import AgentDependencies
from krelcode.decision.agent.turn.assemble.runtime_ports import ToolTurnHostPort
from krelcode.decision.agent.turn.replay.observation import tool_wait_kind
from krelcode.decision.agent.turn.tool.action_interrupt import execute_with_action_interrupt
from krelcode.decision.agent.turn.tool.action_plane import emit_action_state

L1_TOOL_MAX_ATTEMPTS = 2  # one bounded retry for transient read-only failures
L1_TOOL_RETRY_DELAY_SECONDS = 0.05
_NON_RETRYABLE_TOOLS = frozenset({
    "ask_user", "request_user_input", "spawn_agent", "wait_agent",
    "agent_send", "agent_cancel", "job_start", "job_kill",
    "update_plan", "exit_plan_mode",
})
_TRANSIENT_TOOL_ERROR_KINDS = frozenset({
    "timeout", "connection_error", "rate_limited",
})
_TRANSIENT_EXCEPTION_TYPES = frozenset({
    "TimeoutError", "ConnectionError", "OSError", "URLError",
})


def _l1_retry_allowed(
    descriptor: ToolDescriptor,
    action: ActionRequest | None,
    tool_name: str = "",
) -> bool:
    """Only explicitly pure/read-only tools may be retried at L1.

    Side-effectful, committed/unknown, approval-bound and user-interaction
    tools must return the failure to the step/loop layer instead of replaying.
    """
    if not descriptor.read_only:
        return False
    if str(tool_name or "") in _NON_RETRYABLE_TOOLS:
        return False
    contract = descriptor.side_effect
    if SideEffectKind(contract.kind) is not SideEffectKind.NONE:
        return False
    if not (contract.replay_safe and contract.idempotent):
        return False
    if action is not None and (
        action.requires_approval
        or action.approval_grant_id
        or action.approval_consumption_id
    ):
        return False
    return True


def _transient_tool_result(result: ToolExecutionResult) -> bool:
    if not result.is_error or result.side_effect_observed:
        return False
    if result.status is ActionResultStatus.UNKNOWN:
        return False
    diagnostics = result.diagnostics
    if diagnostics.get("retryable") is True:
        return True
    kind = str(diagnostics.get("error_kind") or "")
    if kind in _TRANSIENT_TOOL_ERROR_KINDS:
        return True
    if kind == "runtime_exception":
        return str(
            diagnostics.get("exception_type") or ""
        ) in _TRANSIENT_EXCEPTION_TYPES
    return False


async def _execute_l1_tool(
    host: ToolTurnHostPort,
    dependencies: AgentDependencies,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    action: ActionRequest | None,
    intent: ToolIntent,
    max_attempts: int | None = None,
) -> ToolExecutionResult:
    allowed = _l1_retry_allowed(descriptor, action, tool_call.name)
    limit = (
        max(1, int(max_attempts))
        if max_attempts is not None
        else (L1_TOOL_MAX_ATTEMPTS if allowed else 1)
    )
    attempt = 0
    while True:
        attempt += 1
        result = await execute_with_action_interrupt(
            host,
            lambda: dependencies.execution_runtime.execute(intent),
            intent,
            action_id=(action.action_id if action is not None else ""),
            source=descriptor.source.value,
        )
        if not (
            _transient_tool_result(result)
            and attempt < limit
        ):
            updated = replace(
                result,
                diagnostics={
                    **dict(result.diagnostics),
                    "l1_retry_attempts": attempt,
                    "l1_retry_limit": limit,
                    "l1_retried": attempt > 1,
                },
            )
            if updated.is_error:
                updated = replace(
                    updated,
                    diagnostics={
                        **dict(updated.diagnostics),
                        "error_layer": "l1_tool",
                    },
                )
            return updated
        await asyncio.sleep(L1_TOOL_RETRY_DELAY_SECONDS)


async def run_tool_intent(
    host: ToolTurnHostPort,
    dependencies: AgentDependencies,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    action: ActionRequest | None,
    execution_ctx: ToolContext,
    intent: ToolIntent,
    pre_hook: HookResult,
    security_decision: SecurityDecision,
) -> ToolExecutionResult:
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
        result = await _execute_l1_tool(
            host,
            dependencies,
            tool_call,
            descriptor,
            action,
            intent,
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


__all__ = [
    "L1_TOOL_MAX_ATTEMPTS",
    "L1_TOOL_RETRY_DELAY_SECONDS",
    "run_tool_intent",
]
