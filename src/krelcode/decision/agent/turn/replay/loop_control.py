"""State-machine callbacks shared by AgentLoop and tool execution."""

from __future__ import annotations

from typing import Optional, Protocol

from krelcode.contracts.loop import (
    LoopPhase,
    Observation,
    VerificationGap,
    WaitCondition,
    WaitKind,
)
from krelcode.core.events import ErrorOccurred, ProgressUpdated, QueryPhaseChanged, TaskStateChanged
from krelcode.core.events import AgentEvent
from krelcode.core.messages import Message, ToolCall
from krelcode.core.prompt_injection import filter_agent_output
from .loop_state import AgentLoopStateMachine


class LoopControlHost(Protocol):
    @property
    def loop_state(self) -> Optional[AgentLoopStateMachine]: ...

    @loop_state.setter
    def loop_state(self, value: Optional[AgentLoopStateMachine]) -> None: ...

    @property
    def observations(self) -> list[Observation]: ...

    @property
    def last_observation(self) -> Optional[Observation]: ...

    @last_observation.setter
    def last_observation(self, value: Optional[Observation]) -> None: ...

    _current_turn_id: str

    @property
    def current_task_id(self) -> str: ...

    @property
    def history(self) -> list[Message]: ...

    async def _emit(self, event: AgentEvent) -> None: ...


async def bind_loop_state(
    host: LoopControlHost,
    state: AgentLoopStateMachine,
) -> None:
    host.loop_state = state


async def before_tool_execution(
    host: LoopControlHost,
    tool_call: ToolCall,
) -> None:
    state = host.loop_state
    if state is None:
        return
    if state.phase in {LoopPhase.MODEL, LoopPhase.OBSERVE}:
        await state.transition(
            LoopPhase.ACT,
            f"executing {tool_call.name}",
            step=state.step,
        )
        await host._emit(QueryPhaseChanged(
            "act", f"执行工具 {tool_call.name}"))


async def record_observation(
    host: LoopControlHost,
    observation: Observation,
) -> None:
    if not any(
        item.observation_id == observation.observation_id
        for item in host.observations
    ):
        host.observations.append(observation)
    host.last_observation = observation
    state = host.loop_state
    if state is None:
        return
    if state.phase is LoopPhase.ACT:
        await state.observe(observation)
        await host._emit(QueryPhaseChanged(
            "observe", observation.summary))
    else:
        await state.record(observation)


async def enter_waiting(
    host: LoopControlHost,
    condition: WaitCondition,
) -> None:
    state = host.loop_state
    if state is None:
        return
    await state.wait(condition)
    await host._emit(QueryPhaseChanged(
        "waiting",
        condition.reason or WaitKind(condition.kind).value,
    ))
    await host._emit(TaskStateChanged(
        task_id=host.current_task_id,
        state="waiting",
        previous_state="running",
        reason=condition.reason,
        wait_kind=WaitKind(condition.kind).value,
        resume_token=condition.resume_token or condition.request_id,
        turn_id=host._current_turn_id,
    ))
    await host._emit(ProgressUpdated(
        stage="waiting",
        milestone=WaitKind(condition.kind).value,
        message=condition.reason,
        metadata={
            "request_id": condition.request_id,
            "resume_token": condition.resume_token,
        },
    ))


async def resume_waiting(
    host: LoopControlHost,
    request_id: str,
) -> None:
    state = host.loop_state
    if state is None or state.phase is not LoopPhase.WAITING:
        return
    await state.resume(f"wait condition resolved: {request_id}")
    await host._emit(QueryPhaseChanged(
        state.phase.value, "wait condition resolved"))
    await host._emit(TaskStateChanged(
        task_id=host.current_task_id,
        state="running",
        previous_state="waiting",
        reason="wait condition resolved",
        turn_id=host._current_turn_id,
    ))


async def record_verification_gaps(
    host: LoopControlHost,
    gaps: tuple[VerificationGap, ...],
    attempt: int,
    *,
    working_context: object,
) -> None:
    lines = [
        "[Verification Gap]",
        "The previous completion claim did not pass acceptance.",
    ]
    upsert = getattr(working_context, "upsert", None)
    for index, gap in enumerate(gaps, 1):
        observation = Observation(
            observation_id=(
                f"obs-verification-{host._current_turn_id}-{attempt}-{index}"),
            turn_id=host._current_turn_id,
            source="system",
            kind="verification.gap",
            status="error",
            summary=gap.message,
            data=gap.as_record(),
            trust="trusted",
        )
        await record_observation(host, observation)
        if callable(upsert):
            upsert(
                "verification_gap",
                gap.message,
                id=f"verification:{attempt}:{index}",
                source="verification",
                metadata={
                    "criterion": gap.criterion,
                    "code": gap.code,
                    "observation_id": observation.observation_id,
                },
            )
        lines.append(
            f"- {gap.criterion}: {gap.message}"
            + (f" Next: {gap.suggested_action}"
               if gap.suggested_action else "")
        )
    host.history.append(Message.user("\n".join(lines)))


async def record_turn_error(
    host: LoopControlHost,
    text: str,
    source: str,
    *,
    working_context: object,
) -> None:
    record_error = getattr(working_context, "record_error", None)
    if callable(record_error):
        record_error(text, source=source)
    if (
        host.history
        and host.history[-1].role == "assistant"
        and not host.history[-1].tool_calls
    ):
        partial = (host.history[-1].content or "").strip()
        host.history[-1].content = (
            f"{partial}\n\n[krelcode] {text}"
            if partial else f"[krelcode] {text}"
        )
    else:
        host.history.append(Message.assistant(text))
    await host._emit(ErrorOccurred(text, source))


class _FinalOutputHost(Protocol):
    async def _emit(self, event: AgentEvent) -> None: ...


async def filter_final_output(host: _FinalOutputHost, text: str) -> str:
    """Redact sentinel/system-prompt/secret leaks before terminal events."""
    plan = getattr(host, "last_prompt_plan", None)
    prompt = str(getattr(plan, "system_text", "") or "")
    canary = str(getattr(host, "session_canary", "") or "")
    guarded = filter_agent_output(text, system_prompt=prompt, canary=canary)
    if guarded.redacted:
        await host._emit(ErrorOccurred(
            "output_guard:" + ",".join(guarded.signals), "output_guard"))
    return guarded.text


__all__ = [
    "LoopControlHost",
    "before_tool_execution",
    "bind_loop_state",
    "enter_waiting",
    "record_observation",
    "record_turn_error",
    "record_verification_gaps",
    "resume_waiting",
]
