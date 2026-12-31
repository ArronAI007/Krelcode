"""Applying and publishing tool results back into the turn history."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

import time
from dataclasses import replace
import asyncio
from typing import Any, Dict, List, Mapping, Optional, cast
from krelcode.core.events import ErrorOccurred, ToolCallCompleted, ToolCallStarted
from krelcode.core.messages import Message, ToolCall, ToolResultBlock
from krelcode.decision.agent.turn.replay.observation import tool_observation
from krelcode.decision.agent.turn.tool.tool_support import build_tool_execution_facts, call_signature, persist_tool_output, persisted_output_path, redact_json
from krelcode.contracts.tool_execution import (
    ActionResultStatus,
    ToolExecutionResult,
)
from krelcode.decision.agent.turn.tool.action_plane import commit_action_patch
from krelcode.decision.agent.turn.assemble.media_turn import ingest_tool_media
from krelcode.decision.agent.turn.tool.tool_result_redaction import redact_tool_block
from krelcode.decision.agent.turn.tool.tool_result_metadata import build_tool_result_metadata


class ToolResultApplicationMixin:
        async def apply_results(
            self,
            tool_calls: List[ToolCall],
            results: List[ToolExecutionResult],
        ) -> Optional[str]:
            """Append results in model order and return a loop-guard reason."""
            host = self.host
            redactor = self.dependencies.redactor
            guard_reason = ""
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
                        not guard_reason
                        and host._failure_counts[signature]
                        >= self.dependencies.repeat_failure_limit
                    ):
                        guard_reason = (
                            f"同一调用连续失败 "
                            f"{host._failure_counts[signature]} 次: "
                            f"{signature}"
                        )
                else:
                    host._failure_counts.pop(signature, None)
            # Every tool call in the assistant message must get a matching
            # result before returning the guard.  Returning inside the loop
            # leaves later results unpaired and makes the next model request
            # protocol-invalid for providers such as Anthropic.
            return guard_reason or None


        async def run_stream_tool(self, tool_call: ToolCall) -> ToolExecutionResult:
            """Execute one streamed call and publish completion immediately."""
            await self.host._before_tool_execution(tool_call)
            await self.host._emit(ToolCallStarted(tool_call))
            try:
                try:
                    result = await self.execute_one(tool_call)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # ToolCallStarted was already published. Every started
                    # tool must get a completion (even a failed one), otherwise
                    # the UI and side-effect ledger stay in "running" forever.
                    result = _execution_error_result(exc)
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
            full_content = content
            inline_content = self.persist_large_output(tool_call, content)
            legacy.content = inline_content
            if redactor is not None:
                legacy.blocks = tuple(
                    self._redact_tool_block(block) for block in legacy.blocks)
                legacy.data = cast(
                    Dict[str, Any], redact_json(legacy.data, redactor.redact))
            diagnostics = _result_diagnostics(result, legacy.data)
            await self.host._emit(
                ToolCallCompleted(
                    tool_call,
                    inline_content,
                    legacy.is_error,
                    legacy.blocks,
                    dict(legacy.data),
                    diagnostics,
                    execution=build_tool_execution_facts(
                        result,
                        redactor.redact if redactor is not None else None,
                    ),
                    full_content=full_content,
                    task_id=str(
                        self.host.current_business_task_id
                        or self.host.current_task_id
                        or ""),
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
                diagnostics=diagnostics,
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


def _execution_error_result(exc: Exception) -> ToolExecutionResult:
    """Convert a pre-runtime exception into a paired tool result."""
    return ToolExecutionResult(
        content=(
            "工具执行异常: "
            f"{type(exc).__name__}: {str(exc)[:500]}"
        ),
        is_error=True,
        status=ActionResultStatus.FAILURE,
        diagnostics={
            "source": "tool_executor",
            "error_kind": "execution_exception",
            "exception_type": type(exc).__name__,
        },
    )


def _result_diagnostics(
    result: object,
    data: Mapping[str, object],
) -> Dict[str, Any]:
    diagnostics = dict(getattr(result, "diagnostics", {}) or {})
    if getattr(result, "is_error", False) and not diagnostics.get("error_kind"):
        for flag, kind in (
            ("sandbox_denied", "sandbox_denied"),
            ("capability_grant_denied", "capability_grant_denied"),
            ("credential_broker_missing", "credential_broker_missing"),
            ("credential_broker_error", "credential_broker_error"),
        ):
            if data.get(flag):
                diagnostics["error_kind"] = kind
                break
    return diagnostics
