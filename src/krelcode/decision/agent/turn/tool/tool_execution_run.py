"""Authorized tool wait/execute/post-hook mechanics."""

from __future__ import annotations

from dataclasses import replace

from krelcode.contracts.governance import SecurityDecision
from krelcode.contracts.loop import WaitCondition
from krelcode.contracts.tool import ToolContext, ToolDescriptor
from krelcode.contracts.tool_execution import (
    ActionRequest,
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
        result = await execute_with_action_interrupt(
            host,
            lambda: dependencies.execution_runtime.execute(intent),
            intent,
            action_id=(action.action_id if action is not None else ""),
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


__all__ = ["run_tool_intent"]
