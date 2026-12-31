"""Model-turn execution for the agent runtime.

The model executor resolves the current tool catalogue, asks the context
coordinator for one exact request, streams provider events, starts tools as
soon as their arguments are complete, and returns a completed turn result.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Mapping, Optional, cast

from krelcode.core.events import (
    LLMAttemptCompleted,
    LLMResponseReceived,
    LLMStreamDelta,
    LLMThinkingDelta,
    LLMToolCallArgumentsDelta,
    LLMToolCallStartedDelta,
)
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_diagnostics import attempt_failure_origin
from krelcode.core.context_events import ContextWarning
from krelcode.core.messages import Message, ToolCall
from krelcode.contracts.tool_execution import ToolExecutionResult
from krelcode.contracts.model_phase import (
    ModelPhaseRecord,
    ModelPhaseStatus,
    model_message_payload,
    model_request_digest,
)
from krelcode.contracts.tool_invocation import (
    ModelToolDispatch,
    ToolInvocationRecord,
    ToolInvocationStatus,
    tool_descriptor_digest,
    tool_execution_result_from_mapping,
)
from krelcode.decision.llm.base import FINISH_LENGTH, FINISH_TOOLS, PreparedLLMProvider, StreamFinished, TextDelta, ThinkingDelta, ToolCallArgumentsDelta as ProviderToolCallArgumentsDelta, ToolCallReady, ToolCallStartedDelta as ProviderToolCallStartedDelta, supports_keyword_argument
from krelcode.decision.agent.turn.assemble.context_turn import ContextTurnCoordinator
from krelcode.decision.agent.turn.assemble.dependencies import AgentDependencies
from krelcode.decision.agent.turn.assemble.runtime_ports import ModelTurnHostPort
from krelcode.decision.agent.turn.tool.tool_turn import ToolBatchExecutor
from krelcode.decision.agent.turn.tool.tool_pool import TurnToolPool


@dataclass(frozen=True)
class LLMTurnResult:
    """One model response plus completed tool results, not yet in history."""

    message: Message
    tool_results: List[ToolExecutionResult]
    finish_reason: Optional[str] = None
    usage: dict[str, int] = field(default_factory=dict)


def finish_reason_failure(
    finish_reason: Optional[str], *, has_tool_calls: bool,
) -> Optional[str]:
    """Convert an abnormal finish reason into a visible terminal error."""
    if finish_reason == FINISH_LENGTH:
        return (
            "模型响应达到输出长度上限，回答或工具参数可能不完整，本轮已中止。"
            "请缩小请求范围或提高模型 max_tokens 后重试。")
    if finish_reason == FINISH_TOOLS and not has_tool_calls:
        return "Provider 返回 finish_reason=tool_calls 但没有工具调用，协议不一致。"
    if finish_reason not in (None, "stop", FINISH_TOOLS, FINISH_LENGTH):
        return (
            f"Provider 以非正常原因结束响应: {finish_reason}。"
            "本轮结果可能被安全策略、内容过滤或上游服务截断。")
    return None


class ModelTurnExecutor:
    """Stream one provider response and bridge it to streamed tool execution."""

    def __init__(
        self,
        host: ModelTurnHostPort,
        dependencies: AgentDependencies,
        context: ContextTurnCoordinator,
        tools: ToolBatchExecutor,
    ) -> None:
        self.host = host
        self.dependencies = dependencies
        self.context = context
        self.tools = tools

    async def run(self, step: int) -> LLMTurnResult:
        host = self.host
        deps = self.dependencies
        capabilities = getattr(deps.llm, "capabilities", None)
        tool_pool = host._current_tool_pool()
        pending_dispatch = await host.load_pending_tool_dispatch(step)
        if pending_dispatch is not None:
            return await self._resume_tool_dispatch(
                pending_dispatch,
                tool_pool=tool_pool,
            )
        if capabilities is not None and not capabilities.supports_tools:
            tool_pool.clear_advertised()
            prompt_specs = []
            specs = []
        else:
            prompt_specs = tool_pool.prompt_specs()
            specs = tool_pool.tool_specs()
        tools = specs or None

        request = await self.context.prepare_model_request(
            step=step,
            prompt_specs=prompt_specs,
            specs=specs,
            tools=tools,
        )
        host._apply_model_routing_context(step)
        provider_name = str(getattr(deps.llm, "name", "") or "")
        model_name = str(getattr(deps.llm, "model", "") or "")
        turn_id = str(getattr(host, "_current_turn_id", "") or "")
        task_id = str(getattr(host, "current_task_id", "") or "")
        request_id = f"{turn_id}:model:{step}"
        gateway_call_id = _gateway_call_id(deps.llm, fallback=request_id)
        seen_attempts = _attempt_keys(_gateway_attempts(deps.llm))
        request_digest = model_request_digest(
            request.messages,
            tools,
            provider=provider_name,
            model=model_name,
        )
        await host.record_model_phase(ModelPhaseRecord(
            task_id=task_id,
            turn_id=turn_id,
            phase=ModelPhaseStatus.REQUEST_PREPARED,
            step=step,
            request_id=request_id,
            provider=provider_name,
            model=model_name,
            request_digest=request_digest,
            metadata={
                "prepared_request": request.prepared is not None,
            },
        ))
        finished: Optional[StreamFinished] = None
        executor = self.tools.streaming_executor(tool_pool)
        if request.prepared is not None:
            provider = cast(PreparedLLMProvider, deps.llm)
            stream = provider.stream_prepared(request.prepared)
        else:
            capabilities = getattr(deps.llm, "capabilities", None)
            if (
                host.last_provider_messages is not None
                and getattr(
                    capabilities, "supports_evidence_channel", False)
                and supports_keyword_argument(deps.llm.stream, "evidence")
            ):
                stream = deps.llm.stream(
                    request.messages,
                    tools,
                    evidence=host.last_provider_messages.evidence_channel,
                )
            else:
                stream = deps.llm.stream(request.messages, tools)
        try:
            async for event in stream:
                if isinstance(event, TextDelta):
                    await host._emit(LLMStreamDelta(event.text))
                elif isinstance(event, ThinkingDelta):
                    await host._emit(LLMThinkingDelta(event.text))
                elif isinstance(event, ProviderToolCallStartedDelta):
                    await host._emit(LLMToolCallStartedDelta(
                        index=event.index,
                        call_id=event.id,
                        name=event.name,
                    ))
                elif isinstance(event, ProviderToolCallArgumentsDelta):
                    await host._emit(LLMToolCallArgumentsDelta(
                        index=event.index,
                        partial_json=event.partial_json,
                    ))
                elif isinstance(event, ToolCallReady):
                    executor.register(event.index, event.tool_call)
                elif isinstance(event, StreamFinished):
                    finished = event
            if finished is None:
                raise RuntimeError("LLMProvider 未产出 StreamFinished")

            final_calls = list(finished.message.tool_calls or [])
            tool_invocations = tuple(
                _tool_invocation(
                    tool_call,
                    tool_pool=tool_pool,
                    parent_task_id=task_id,
                    turn_id=turn_id,
                    step=step,
                )
                for tool_call in final_calls
            )

            host.history.append(finished.message)
            response_payload = model_message_payload(finished.message)
            response_digest = model_request_digest(
                [finished.message],
                None,
                provider=provider_name,
                model=model_name,
            )
            await host.record_model_phase(ModelPhaseRecord(
                task_id=task_id,
                turn_id=turn_id,
                phase=ModelPhaseStatus.RESPONSE_COMMITTED,
                step=step,
                request_id=request_id,
                provider=provider_name,
                model=model_name,
                request_digest=request_digest,
                response_digest=response_digest,
                response=response_payload,
                usage=dict(finished.usage),
                tool_invocations=tool_invocations,
                finish_reason=finished.finish_reason or "",
            ))
            usage = dict(finished.usage)
            coordinator = getattr(host, "context_coordinator", None)
            record_usage = getattr(coordinator, "record_usage", None)
            if callable(record_usage):
                record_usage(usage)
            take_warning = getattr(coordinator, "take_estimate_warning", None)
            warning = take_warning() if callable(take_warning) else None
            if warning:
                # 估算持续偏低是可见事实：不阻断本轮，但必须出现在事件流里
                await host._emit(ContextWarning(
                    source="token_estimate", error=str(warning)))
            host._token_total += usage.get("total_tokens") or (
                usage.get("input_tokens", 0) + usage.get("output_tokens", 0))
            runtime_execution_id = str(
                getattr(host, "current_runtime_execution_id", "")
                or getattr(host, "current_task_id", "")
                or ""
            )
            business_task_id = str(
                getattr(host, "current_business_task_id", "") or "")
            call_id = gateway_call_id
            final_attempt_id = await self._emit_attempts(
                call_id=call_id,
                seen=seen_attempts,
            )
            await host._emit(LLMResponseReceived(
                finished.message,
                usage,
                call_id=call_id,
                attempt_id=final_attempt_id,
                task_id=business_task_id,
                business_task_id=business_task_id,
                runtime_execution_id=runtime_execution_id,
                turn_id=str(
                    getattr(host, "_current_turn_id", "") or ""),
                step=max(0, int(step)),
                provider=provider_name,
                model=model_name,
                request_messages=tuple(request.messages),
                request_tools=tuple(
                    item for item in (tools or ())
                    if isinstance(item, Mapping)
                ),
            ))
            # Writes stay deferred until the assistant message and response
            # event are committed. A later failure in this block must not
            # leave an executed side effect without history.
            executor.register_final(final_calls)

            results = (
                await executor.wait_results(len(final_calls))
                if final_calls else []
            )
            return LLMTurnResult(
                message=finished.message,
                tool_results=results,
                finish_reason=finished.finish_reason,
                usage=usage,
            )
        except BaseException as exc:
            await self._emit_attempts(
                call_id=gateway_call_id,
                seen=seen_attempts,
            )
            await executor.abort()
            try:
                await host.record_model_phase(ModelPhaseRecord(
                    task_id=task_id,
                    turn_id=turn_id,
                    phase=ModelPhaseStatus.FAILED,
                    step=step,
                    request_id=request_id,
                    provider=provider_name,
                    model=model_name,
                    request_digest=request_digest,
                    error=f"{type(exc).__name__}: {exc}",
                    recovery_action=str(
                        getattr(exc, "recovery_action", "") or ""),
                ))
            except Exception:
                pass
            raise

    async def _emit_attempts(
        self,
        *,
        call_id: str,
        seen: set[str],
    ) -> str:
        final_attempt_id = ""
        for attempt in _gateway_attempts(self.dependencies.llm):
            key = _attempt_key(attempt)
            if not key or key in seen:
                continue
            seen.add(key)
            observed_call_id = attempt.call_id or attempt.correlation.call_id
            if call_id and observed_call_id and observed_call_id != call_id:
                continue
            final_attempt_id = attempt.attempt_id
            await self.host._emit(LLMAttemptCompleted(
                call_id=observed_call_id or call_id,
                attempt_id=attempt.attempt_id,
                attempt_index=attempt.attempt_index,
                provider=attempt.provider,
                model=attempt.model,
                requested_model=attempt.requested_model,
                outcome=attempt.outcome,
                started_at=attempt.started_at,
                finished_at=attempt.finished_at,
                first_token_at=attempt.first_token_at,
                normal_finished_at=attempt.normal_finished_at,
                ttft_ms=attempt.ttft_ms,
                total_duration_ms=attempt.total_duration_ms,
                logical_model=attempt.logical_model,
                model_version=attempt.model_version,
                endpoint_id=attempt.endpoint_id,
                route_decision_id=attempt.route_decision_id,
                route_tier=attempt.route_tier,
                switch_reason=attempt.switch_reason,
                usage_source=attempt.usage_source,
                settlement_status=attempt.settlement_status,
                input_tokens=attempt.input_tokens,
                output_tokens=attempt.output_tokens,
                cache_read_tokens=attempt.cache_read_tokens,
                cache_creation_tokens=attempt.cache_creation_tokens,
                actual_cost_usd=attempt.actual_cost_usd,
                price_version=attempt.price_version,
                provider_request_id=attempt.provider_request_id,
                upstream_http_status=attempt.upstream_http_status,
                failure_origin=attempt_failure_origin(attempt).value,
                agent_id=attempt.correlation.agent_id,
                task_id=attempt.correlation.task_id,
                task_type=attempt.task_family,
                error_type=attempt.error_type,
                error_kind=attempt.error_kind,
                recovery_action=attempt.recovery_action,
                termination=attempt.termination,
                committed=attempt.committed,
                execution_uncertain=attempt.execution_uncertain,
                step_id=attempt.step_id,
                source_timestamp=(
                    attempt.finished_at
                    or attempt.started_at
                    or 0.0
                ),
            ))
        return final_attempt_id

    async def _resume_tool_dispatch(
        self,
        dispatch: ModelToolDispatch,
        *,
        tool_pool: TurnToolPool,
    ) -> LLMTurnResult:
        raw_calls = dispatch.response.get("tool_calls")
        calls = tuple(
            ToolCall(
                str(item.get("id") or ""),
                str(item.get("name") or ""),
                dict(item.get("arguments") or {}),
            )
            for item in (
                raw_calls if isinstance(raw_calls, list) else ())
            if isinstance(item, Mapping)
        )
        message = Message.assistant(
            str(dispatch.response.get("content") or "") or None,
            list(calls),
        )
        if not self._history_has_dispatch(message):
            self.host.history.append(message)

        results: dict[str, ToolExecutionResult] = {}
        runnable: list[tuple[int, ToolCall]] = []
        for index, invocation in enumerate(dispatch.invocations):
            invocation_status = ToolInvocationStatus(invocation.status)
            if invocation_status is ToolInvocationStatus.UNKNOWN:
                result = _interrupted_result(invocation)
                results[invocation.tool_call_id] = result
                await self.host._record_tool_invocation_result(
                    ToolCall(
                        invocation.tool_call_id,
                        invocation.tool_name,
                        dict(invocation.arguments),
                    ),
                    result,
                )
                continue
            if invocation_status.terminal:
                result = tool_execution_result_from_mapping(
                    invocation.result
                ) if invocation.result else _interrupted_result(invocation)
                results[invocation.tool_call_id] = result
                continue
            descriptor_for = getattr(tool_pool, "descriptor", None)
            descriptor = (
                descriptor_for(invocation.tool_name)
                if callable(descriptor_for) else None)
            current_replay_safe = bool(getattr(
                getattr(descriptor, "side_effect", None),
                "replay_safe",
                False,
            ))
            replayable = (
                invocation.read_only
                or not invocation.side_effect_kind
                or invocation.side_effect_kind == "none"
                or (invocation.replay_safe and current_replay_safe)
            )
            call = next((
                item for item in calls
                if item.id == invocation.tool_call_id
            ), None)
            if not replayable or call is None:
                result = _interrupted_result(invocation)
                results[invocation.tool_call_id] = result
                await self.host._record_tool_invocation_result(call or ToolCall(
                    invocation.tool_call_id,
                    invocation.tool_name,
                    dict(invocation.arguments),
                ), result)
                continue
            runnable.append((index, call))

        if runnable:
            executor = self.tools.streaming_executor(tool_pool)
            for local_index, (_, call) in enumerate(runnable):
                executor.register(local_index, call)
            executed = await executor.wait_results(len(runnable))
            for (_, call), result in zip(runnable, executed):
                results[call.id] = result

        ordered = [
            results[item.tool_call_id]
            for item in dispatch.invocations
            if item.tool_call_id in results
        ]
        return LLMTurnResult(
            message=message,
            tool_results=ordered,
            finish_reason=dispatch.finish_reason or "tool_calls",
            usage={},
        )

    def _history_has_dispatch(self, message: Message) -> bool:
        history = self.host.history
        if not history:
            return False
        previous = history[-1]
        if previous.role != message.role:
            return False
        previous_calls = tuple(
            item.id for item in (previous.tool_calls or ()))
        current_calls = tuple(
            item.id for item in (message.tool_calls or ()))
        return (
            previous.content == message.content
            and previous_calls == current_calls
        )


def _interrupted_result(
    invocation: ToolInvocationRecord,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        content=(
            "工具执行在进程中断时未确认。"
            f"调用 {invocation.tool_name}/{invocation.tool_call_id} "
            "需要核实外部状态后再继续。"
        ),
        is_error=True,
        status="unknown",
        error_category="resume_requires_confirmation",
        diagnostics={
            "error_kind": "interrupted_invocation",
            "invocation_id": invocation.invocation_id,
            "replay_safe": invocation.replay_safe,
        },
    )


def _tool_invocation(
    tool_call: object,
    *,
    tool_pool: object,
    parent_task_id: str,
    turn_id: str,
    step: int,
) -> ToolInvocationRecord:
    call_id = str(getattr(tool_call, "id", "") or "")
    tool_name = str(getattr(tool_call, "name", "") or "")
    arguments = getattr(tool_call, "arguments", {})
    descriptor_for = getattr(tool_pool, "descriptor", None)
    descriptor = (
        descriptor_for(tool_name) if callable(descriptor_for) else None)
    side_effect = getattr(descriptor, "side_effect", None)
    side_effect_kind = getattr(side_effect, "kind", "")
    if hasattr(side_effect_kind, "value"):
        side_effect_kind = side_effect_kind.value
    return ToolInvocationRecord(
        invocation_id=(
            f"{parent_task_id}:{turn_id}:{step}:tool:{call_id}"),
        parent_task_id=parent_task_id,
        turn_id=turn_id,
        step=step,
        tool_call_id=call_id,
        tool_name=tool_name,
        arguments=(
            dict(arguments) if isinstance(arguments, Mapping) else {}),
        descriptor_version=(
            str(descriptor.version) if descriptor is not None else ""),
        descriptor_digest=(
            tool_descriptor_digest(descriptor, tool_name)
            if descriptor is not None else ""),
        read_only=bool(
            getattr(descriptor, "read_only", False)),
        replay_safe=bool(getattr(side_effect, "replay_safe", False)),
        side_effect_kind=str(side_effect_kind or ""),
    )


def _gateway_attempts(llm: object) -> tuple[GatewayAttemptMetrics, ...]:
    metrics = getattr(llm, "metrics", None)
    attempts = getattr(metrics, "attempts", ())
    if not isinstance(attempts, (list, tuple)):
        return ()
    return tuple(
        item for item in attempts
        if isinstance(item, GatewayAttemptMetrics)
    )


def _attempt_key(attempt: GatewayAttemptMetrics) -> str:
    return str(attempt.attempt_id or attempt.call_id or "").strip()


def _attempt_keys(
    attempts: tuple[GatewayAttemptMetrics, ...],
) -> set[str]:
    return {
        key for item in attempts
        if (key := _attempt_key(item))
    }


def _gateway_call_id(llm: object, *, fallback: str) -> str:
    context = getattr(llm, "context", None)
    metadata = getattr(context, "metadata", None)
    if isinstance(metadata, Mapping):
        call_id = str(metadata.get("call_id") or "").strip()
        if call_id:
            return call_id
    request_id = str(getattr(context, "request_id", "") or "").strip()
    return request_id or fallback


__all__ = [
    "LLMTurnResult",
    "ModelTurnExecutor",
    "finish_reason_failure",
]
