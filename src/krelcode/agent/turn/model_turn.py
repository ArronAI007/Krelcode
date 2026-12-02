"""Model-turn execution for the agent runtime.

The model executor resolves the current tool catalogue, asks the context
coordinator for one exact request, streams provider events, starts tools as
soon as their arguments are complete, and returns a completed turn result.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, cast

from krelcode.core.events import (
    LLMResponseReceived,
    LLMStreamDelta,
    LLMThinkingDelta,
)
from krelcode.core.messages import Message
from krelcode.contracts.tool_execution import ToolExecutionResult
from krelcode.llm.base import (
    FINISH_LENGTH,
    FINISH_TOOLS,
    PreparedLLMProvider,
    StreamFinished,
    TextDelta,
    ThinkingDelta,
    ToolCallReady,
    supports_keyword_argument,
)
from krelcode.agent.turn.context_turn import ContextTurnCoordinator
from krelcode.agent.turn.dependencies import AgentDependencies
from krelcode.agent.turn.runtime_ports import ModelTurnHostPort
from krelcode.agent.turn.tool_turn import ToolBatchExecutor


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
                elif isinstance(event, ToolCallReady):
                    executor.register(event.index, event.tool_call)
                elif isinstance(event, StreamFinished):
                    finished = event
            if finished is None:
                raise RuntimeError("LLMProvider 未产出 StreamFinished")

            final_calls = list(finished.message.tool_calls or [])
            executor.register_final(final_calls)

            host.history.append(finished.message)
            usage = dict(finished.usage)
            host._token_total += usage.get("total_tokens") or (
                usage.get("input_tokens", 0) + usage.get("output_tokens", 0))
            runtime_execution_id = str(
                getattr(host, "current_runtime_execution_id", "")
                or getattr(host, "current_task_id", "")
                or ""
            )
            business_task_id = str(
                getattr(host, "current_business_task_id", "") or "")
            call_id = str(
                getattr(host, "current_call_id", "") or "")
            await host._emit(LLMResponseReceived(
                finished.message,
                usage,
                call_id=call_id,
                task_id=business_task_id,
                business_task_id=business_task_id,
                runtime_execution_id=runtime_execution_id,
                turn_id=str(
                    getattr(host, "_current_turn_id", "") or ""),
                step=max(0, int(step)),
            ))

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
        except BaseException:
            await executor.abort()
            raise


__all__ = [
    "LLMTurnResult",
    "ModelTurnExecutor",
    "finish_reason_failure",
]
