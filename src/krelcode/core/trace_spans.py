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

import asyncio
import functools
import inspect
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Sequence, Tuple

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
    "trace_block",
    "trace_capture",
    "trace_active",
    "traced",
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


# -- Opt-in lightweight instrumentation for SDK/extensions ---------------------------
# No global monkey-patching: callers provide a sink (or wrap with trace_capture).
# Outside an active sink, trace_block/traced are a near no-op.

TraceSink = Callable[[Mapping[str, object]], None]
_TRACE_SINK: ContextVar[Optional[TraceSink]] = ContextVar(
    "krelcode_trace_sink", default=None)
_TRACE_BLOCK_STACK: ContextVar[Tuple[str, ...]] = ContextVar(
    "krelcode_trace_block_stack", default=())
_TRACE_LAST_ERROR: ContextVar[str] = ContextVar(
    "krelcode_trace_last_error", default="")


def trace_active() -> bool:
    return _TRACE_SINK.get() is not None


def trace_last_error() -> str:
    return _TRACE_LAST_ERROR.get()


@contextmanager
def trace_capture(sink: Optional[TraceSink]) -> Iterator[None]:
    """Bind an optional sink for the enclosed SDK/extension work."""
    token = _TRACE_SINK.set(sink)
    stack_token = _TRACE_BLOCK_STACK.set(())
    try:
        yield
    finally:
        _TRACE_SINK.reset(token)
        _TRACE_BLOCK_STACK.reset(stack_token)


def _safe_trace_value(
    value: Any,
    *,
    depth: int = 0,
    max_items: int = 50,
    max_repr: int = 200,
    redact: Optional[Callable[[str], str]] = None,
) -> Any:
    if depth > 4:
        return "<depth>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        text = redact(value) if redact is not None else value
        return text[:max_repr] + ("…" if len(text) > max_repr else "")
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items:
                out["…"] = f"{len(value) - max_items} more"
                break
            key_text = str(key)
            lowered = key_text.lower()
            if any(marker in lowered for marker in (
                    "password", "secret", "token", "api_key", "apikey",
                    "authorization", "credential")):
                out[key_text] = "***REDACTED***"
            else:
                out[key_text] = _safe_trace_value(
                    item, depth=depth + 1, max_items=max_items,
                    max_repr=max_repr, redact=redact)
        return out
    if isinstance(value, (list, tuple)):
        return [
            _safe_trace_value(
                item, depth=depth + 1, max_items=max_items,
                max_repr=max_repr, redact=redact)
            for item in list(value)[:max_items]
        ]
    text = repr(value)
    if redact is not None:
        text = redact(text)
    return text[:max_repr] + ("…" if len(text) > max_repr else "")


def _emit_trace_record(record: Mapping[str, object]) -> None:
    sink = _TRACE_SINK.get()
    if sink is None:
        return
    try:
        sink(dict(record))
        _TRACE_LAST_ERROR.set("")
    except Exception as exc:
        _TRACE_LAST_ERROR.set(f"{type(exc).__name__}: {exc}")


@contextmanager
def trace_block(
    name: str,
    *,
    payload: Optional[Mapping[str, object]] = None,
    actor: str = "",
    kind: str = "function",
    redact: Optional[Callable[[str], str]] = None,
    max_items: int = 50,
    max_repr: int = 200,
) -> Iterator[str]:
    """Record one bounded span around a code block when a sink is active."""
    sink = _TRACE_SINK.get()
    if sink is None:
        yield ""
        return
    span_id = new_span_id()
    stack = _TRACE_BLOCK_STACK.get()
    parent = stack[-1] if stack else current_execution_trace_context().span_id
    token = _TRACE_BLOCK_STACK.set(stack + (span_id,))
    started = time.perf_counter()
    safe_payload = _safe_trace_value(
        dict(payload or {}), max_items=max_items, max_repr=max_repr,
        redact=redact)
    _emit_trace_record({
        "type": "span.start", "kind": kind, "name": str(name),
        "actor": str(actor), "span_id": span_id, "parent_span_id": parent,
        "timestamp": time.time(), "payload": safe_payload,
    })
    status = "ok"
    error = ""
    try:
        yield span_id
    except Exception as exc:
        status = "error"
        error = f"{type(exc).__name__}: {str(exc)[:300]}"
        raise
    finally:
        _emit_trace_record({
            "type": "span.end", "kind": kind, "name": str(name),
            "actor": str(actor), "span_id": span_id,
            "parent_span_id": parent, "timestamp": time.time(),
            "status": status, "error": error,
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
        })
        _TRACE_BLOCK_STACK.reset(token)


def traced(
    name: Optional[str] = None,
    *,
    capture_args: bool = True,
    capture_return: bool = False,
    redact: Optional[Callable[[str], str]] = None,
    max_items: int = 50,
    max_repr: int = 200,
    actor: str = "",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator with bounded argument/return capture and no-op when inactive."""
    def decorate(func: Callable[..., Any]) -> Callable[..., Any]:
        span_name = name or f"{func.__module__}.{func.__qualname__}"
        signature = inspect.signature(func)

        def build_payload(args: Sequence[Any], kwargs: Mapping[str, Any]) -> dict[str, object]:
            if not capture_args:
                return {}
            try:
                bound = signature.bind_partial(*args, **kwargs)
                values: Mapping[str, Any] = dict(bound.arguments)
            except TypeError:
                values = {"args": tuple(args), "kwargs": dict(kwargs)}
            return {
                "args": _safe_trace_value(
                    values, max_items=max_items, max_repr=max_repr, redact=redact)
            }

        if asyncio.iscoroutinefunction(func):
            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                if not trace_active():
                    return await func(*args, **kwargs)
                payload = build_payload(args, kwargs)
                with trace_block(span_name, payload=payload, actor=actor,
                                 redact=redact, max_items=max_items,
                                 max_repr=max_repr):
                    result = await func(*args, **kwargs)
                    if capture_return and trace_active():
                        _emit_trace_record({
                            "type": "span.value", "name": span_name,
                            "value": _safe_trace_value(
                                result, max_items=max_items,
                                max_repr=max_repr, redact=redact),
                        })
                    return result
            return async_wrapper

        @functools.wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            if not trace_active():
                return func(*args, **kwargs)
            payload = build_payload(args, kwargs)
            with trace_block(span_name, payload=payload, actor=actor,
                             redact=redact, max_items=max_items,
                             max_repr=max_repr):
                result = func(*args, **kwargs)
                if capture_return and trace_active():
                    _emit_trace_record({
                        "type": "span.value", "name": span_name,
                        "value": _safe_trace_value(
                            result, max_items=max_items,
                            max_repr=max_repr, redact=redact),
                    })
                return result
        return sync_wrapper
    return decorate
