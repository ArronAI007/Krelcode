"""Assign W3C-shaped span identities to agent events at emission time.

Why here: consumers (OTel exporters, the Web trace view, external SDKs) should
be able to build the call tree directly from events instead of replaying
Krelcode's projection algorithm. The binder is execution state, so it lives in
``core`` and is owned by one ``AgentLoop``.

Tree shape per run::

    run (root, parent="")
    ├── turn  (TaskStateChanged running)
    │   ├── step
    │   │   ├── model
    │   │   ├── tool
    │   │   └── approval (child of the tool span)
    │   └── step
    └── run finished (same root span)

Events that already carry ``trace_id``/``span_id`` (for example from a remote
caller) are never overwritten; only empty fields are filled.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Dict, Iterator

from .events import (
    AgentEvent,
    ApprovalRequested,
    ApprovalResolved,
    LLMAttemptCompleted,
    LLMResponseReceived,
    LLMStreamDelta,
    LLMThinkingDelta,
    ModelRouteSelected,
    RunCancelled,
    RunFailed,
    RunFinished,
    RunStarted,
    StepStarted,
    TaskStateChanged,
    ToolCallCompleted,
    ToolCallStarted,
)
from .trace_ids import new_span_id, new_trace_seed

MODEL_EVENTS = (
    LLMStreamDelta,
    LLMThinkingDelta,
    LLMResponseReceived,
    LLMAttemptCompleted,
    ModelRouteSelected,
)
TERMINAL_EVENTS = (RunFinished, RunFailed, RunCancelled)

@dataclass(frozen=True)
class ExecutionTraceContext:
    """Current execution identity available to side-channel projections."""

    trace_id: str = ""
    span_id: str = ""
    parent_span_id: str = ""
    turn_id: str = ""
    step: int = 0
    session_id: str = ""
    run_id: str = ""
    task_id: str = ""
    agent_id: str = ""
    principal_id: str = ""
    source: str = ""


_CURRENT_EXECUTION_TRACE: ContextVar[ExecutionTraceContext] = ContextVar(
    "krelcode_execution_trace_context", default=ExecutionTraceContext())


def current_execution_trace_context() -> ExecutionTraceContext:
    return _CURRENT_EXECUTION_TRACE.get()


def set_execution_trace_context(**fields: object) -> ExecutionTraceContext:
    current = current_execution_trace_context()
    values = {
        "trace_id": current.trace_id,
        "span_id": current.span_id,
        "parent_span_id": current.parent_span_id,
        "turn_id": current.turn_id,
        "step": current.step,
        "session_id": current.session_id,
        "run_id": current.run_id,
        "task_id": current.task_id,
        "agent_id": current.agent_id,
        "principal_id": current.principal_id,
        "source": current.source,
        **{key: value for key, value in fields.items() if value is not None},
    }
    context = ExecutionTraceContext(
        trace_id=str(values["trace_id"] or ""),
        span_id=str(values["span_id"] or ""),
        parent_span_id=str(values["parent_span_id"] or ""),
        turn_id=str(values["turn_id"] or ""),
        step=max(0, int(str(values["step"] or 0))),
        session_id=str(values["session_id"] or ""),
        run_id=str(values["run_id"] or ""),
        task_id=str(values["task_id"] or ""),
        agent_id=str(values["agent_id"] or ""),
        principal_id=str(values["principal_id"] or ""),
        source=str(values["source"] or ""),
    )
    _CURRENT_EXECUTION_TRACE.set(context)
    return context


@contextmanager
def execution_trace_context(
    context: ExecutionTraceContext | None = None,
    **fields: object,
) -> Iterator[ExecutionTraceContext]:
    """Set current execution identity for the enclosed side-channel work."""
    token = _CURRENT_EXECUTION_TRACE.set(
        context if context is not None else ExecutionTraceContext())
    try:
        if fields:
            yield set_execution_trace_context(**fields)
        else:
            yield current_execution_trace_context()
    finally:
        _CURRENT_EXECUTION_TRACE.reset(token)


__all__ = [
    "ExecutionTraceContext",
    "TraceSpanBinder",
    "current_execution_trace_context",
    "execution_trace_context",
    "set_execution_trace_context",
]


class TraceSpanBinder:
    """Per-loop span allocator. Not thread-safe; one owner per turn engine."""

    def __init__(self) -> None:
        self._trace_id = ""
        self._root = ""
        self._root_parent = ""
        self._turn = ""
        self._step = ""
        self._model = ""
        self._tools: Dict[str, str] = {}
        self._current_tool = ""

    # -- context ----------------------------------------------------------
    def bind_context(self, trace: object) -> None:
        """Adopt an externally supplied trace context as the root span."""
        trace_id = str(getattr(trace, "trace_id", "") or "")
        if trace_id:
            self._trace_id = trace_id
        span_id = str(getattr(trace, "span_id", "") or "")
        if span_id:
            self._root = span_id
        parent = str(getattr(trace, "parent_span_id", "") or "")
        if parent:
            self._root_parent = parent

    @property
    def trace_id(self) -> str:
        return self._trace_id

    # -- binding ----------------------------------------------------------
    def bind(self, event: AgentEvent) -> AgentEvent:
        if event.trace_id:
            self._trace_id = event.trace_id
        trace_id = event.trace_id or self._trace_id or self._new_trace()
        span_id, parent_span_id = self._locate(event)
        return replace(
            event,
            trace_id=event.trace_id or trace_id,
            span_id=event.span_id or span_id,
            parent_span_id=event.parent_span_id or parent_span_id,
        )

    def _new_trace(self) -> str:
        self._trace_id = new_trace_seed(16)
        return self._trace_id

    def _root_span(self) -> str:
        if not self._root:
            self._root = new_span_id()
        return self._root

    def _locate(self, event: AgentEvent) -> tuple[str, str]:
        if isinstance(event, RunStarted):
            root = self._root_span()
            self._turn = new_span_id()
            self._step = self._model = self._current_tool = ""
            self._tools.clear()
            return root, self._root_parent

        if isinstance(event, TERMINAL_EVENTS):
            return self._root_span(), self._root_parent

        if isinstance(event, TaskStateChanged):
            if not self._turn:
                self._turn = new_span_id()
            return self._turn, self._root_span()

        if isinstance(event, StepStarted):
            self._step = new_span_id()
            self._model = self._current_tool = ""
            self._tools.clear()
            return self._step, self._turn or self._root_span()

        if isinstance(event, MODEL_EVENTS):
            if not self._model:
                self._model = new_span_id()
            return self._model, self._step or self._turn or self._root_span()

        if isinstance(event, ToolCallStarted):
            span = new_span_id()
            call_id = str(event.tool_call.id or "")
            self._tools[call_id] = span
            self._current_tool = call_id
            return span, self._step or self._turn or self._root_span()

        if isinstance(event, ToolCallCompleted):
            call_id = str(event.tool_call.id or "")
            existing = self._tools.get(call_id)
            span = existing if existing is not None else new_span_id()
            if existing is None:
                self._tools[call_id] = span
            if self._current_tool == call_id:
                self._current_tool = ""
            return span, self._step or self._turn or self._root_span()

        if isinstance(event, (ApprovalRequested, ApprovalResolved)):
            call_id = (
                str(event.tool_call.id or "")
                if isinstance(event, ApprovalRequested)
                else str(event.tool_call_id or "")
            )
            span = (
                self._tools.get(call_id)
                or self._active_span()
                or self._step
                or self._turn
                or self._root_span()
            )
            return span, self._step or self._turn or self._root_span()

        span = self._active_span()
        return span, self._parent_of(span)

    def _active_span(self) -> str:
        if self._current_tool and self._current_tool in self._tools:
            return self._tools[self._current_tool]
        return (
            self._model
            or self._step
            or self._turn
            or self._root_span()
        )

    def _parent_of(self, span: str) -> str:
        if span == self._turn:
            return self._root_span()
        if span == self._step:
            return self._turn or self._root_span()
        if span == self._model:
            return self._step or self._turn or self._root_span()
        if span in self._tools.values():
            return self._step or self._turn or self._root_span()
        return self._root_span()
