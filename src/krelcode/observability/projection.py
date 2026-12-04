"""Typed AgentEvent -> stable, redacted web-facing EventEnvelope."""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import fields
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence

from krelcode.core.context_usage import ContextUsageSnapshot
from krelcode.core.trace_ids import is_trace_id
from krelcode.core.events import ActionInterrupted, ActionStateChanged, AcceptanceEvaluated, ApprovalResolved, ApprovalRequested, ArtifactLifecycleChanged, DirectiveApplied, EnvironmentLifecycleChanged, ErrorClassified, ErrorOccurred, HookTriggered, InterruptAcknowledged, InterruptRequested, LLMAttemptCompleted, LLMResponseReceived, LLMStreamDelta, LLMThinkingDelta, MiddlewareEvaluated, PermissionDenied, PlanUpdated, ProgressUpdated, QueryPhaseChanged, RecoveryDecided, RunCancelled, RunFinished, RunStarted, SecurityDecisionRecorded, SideEffectConfirmationRequired, ShellJobFinished, ShellJobOutput, ShellJobStarted, StepStarted, TaskStateChanged, SubagentFeedUpdated, SubagentFinished, SubagentSpawned, SubagentStateChanged, ToolCallCompleted, ToolCallStarted, ToolOutputDelta, ToolProgress, UserInputRequested, UserInputResolved, UserSteered, UsageUpdated
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import ContextAssembled, ContextManifestCreated, ContextCheckpointCreated, ContextCompressed, ContextDropped, ContextMicrocompacted, CompactionRehydrated, CompactionValidated, KnowledgeLoaded, MemoryCandidateObserved, MemoryGovernanceChanged, MemoryLoaded, MemoryWritten
from krelcode.core.messages import (
    ImageBlock,
    Message,
    ResourceBlock,
    StructuredBlock,
    TextBlock,
    ToolCall,
)
from krelcode.core.redact import SecretRedactor
from krelcode.contracts.content_capture import ContentCapturePolicy
from krelcode.contracts.trace import CausalRefs, TraceContext, TraceLink

from .models import EventEnvelope, stable_hash

_SNAKE_1 = re.compile(r"(.)([A-Z][a-z]+)")
_SNAKE_2 = re.compile(r"([a-z0-9])([A-Z])")

_KIND_BY_EVENT: tuple[tuple[type[AgentEvent], str], ...] = (
    (RunStarted, "run"),
    (AcceptanceEvaluated, "run"),
    (StepStarted, "step"),
    (TaskStateChanged, "state"),
    (ProgressUpdated, "progress"),
    (LLMStreamDelta, "model"),
    (LLMThinkingDelta, "model"),
    (LLMAttemptCompleted, "model"),
    (LLMResponseReceived, "model"),
    (QueryPhaseChanged, "query"),
    (ToolCallStarted, "tool"),
    (ToolProgress, "tool"),
    (ToolOutputDelta, "tool"),
    (ToolCallCompleted, "tool"),
    (ActionStateChanged, "tool"),
    (InterruptRequested, "interaction"),
    (InterruptAcknowledged, "interaction"),
    (ActionInterrupted, "tool"),
    (HookTriggered, "hook"),
    (MiddlewareEvaluated, "loop"),
    (RecoveryDecided, "loop"),
    (ApprovalRequested, "permission"),
    (ApprovalResolved, "approval"),
    (PermissionDenied, "permission"),
    (SecurityDecisionRecorded, "permission"),
    (SideEffectConfirmationRequired, "permission"),
    (ArtifactLifecycleChanged, "artifact"),
    (EnvironmentLifecycleChanged, "environment"),
    (ContextMicrocompacted, "context"),
    (ContextCompressed, "context"),
    (ContextCheckpointCreated, "context"),
    (CompactionRehydrated, "context"),
    (CompactionValidated, "context"),
    (ContextAssembled, "context"),
    (ContextManifestCreated, "context"),
    (ContextDropped, "context"),
    (MemoryLoaded, "memory"),
    (KnowledgeLoaded, "retrieval"),
    (MemoryCandidateObserved, "memory"),
    (MemoryGovernanceChanged, "memory"),
    (MemoryWritten, "memory"),
    (PlanUpdated, "plan"),
    (DirectiveApplied, "plan"),
    (UserInputRequested, "interaction"),
    (UserInputResolved, "interaction"),
    (ShellJobStarted, "job"),
    (ShellJobOutput, "job"),
    (ShellJobFinished, "job"),
    (SubagentSpawned, "subagent"),
    (SubagentFeedUpdated, "subagent"),
    (SubagentStateChanged, "subagent"),
    (SubagentFinished, "subagent"),
    (UserSteered, "interaction"),
    (RunFinished, "run"),
    (RunCancelled, "run"),
    (ErrorOccurred, "error"),
    (ErrorClassified, "error"),
    (UsageUpdated, "usage"),
)


def _snake_case(value: str) -> str:
    first = _SNAKE_1.sub(r"\1_\2", value)
    return _SNAKE_2.sub(r"\1_\2", first).lower()


def _trace_span_id(value: str) -> str:
    text = str(value or "")
    if len(text) == 16 and all(
        char in "0123456789abcdef" for char in text.lower()
    ):
        return text.lower()
    return stable_hash(text)[:16]


def event_kind(event: AgentEvent) -> str:
    for event_type, kind in _KIND_BY_EVENT:
        if isinstance(event, event_type):
            return kind
    return "event"


def _enum_value(value: object) -> object:
    return value.value if isinstance(value, Enum) else value


def _safe_identifier(value: object) -> str:
    text = str(_enum_value(value) or "").strip()
    return text if len(text) <= 200 else text[:200]


class EventProjector:
    """Project one run's typed events without retaining event bodies."""

    def __init__(
        self,
        run_id: str,
        redactor: SecretRedactor,
        *,
        trace_context: TraceContext | None = None,
        trace_links: Sequence[TraceLink] = (),
        max_string_chars: int = 4_000,
        max_collection_items: int = 100,
        include_text_previews: bool = True,
        capture_policy: ContentCapturePolicy | None = None,
    ) -> None:
        self.run_id = run_id
        self.redactor = redactor
        self.trace_context = trace_context or TraceContext.new_root(seed=run_id)
        self.max_string_chars = max(128, min(int(max_string_chars), 100_000))
        self.max_collection_items = max(1, min(int(max_collection_items), 1_000))
        self.include_text_previews = bool(include_text_previews)
        self.capture_policy = capture_policy or (
            ContentCapturePolicy.profile_defaults("local-debug")
            if include_text_previews else ContentCapturePolicy.profile_defaults(
                "local-default")
        )
        self.trace_links = tuple(trace_links)
        self.session_id = ""
        self.turn_id = ""
        self.step = 0
        self.last_event_id = ""
        self.last_model_event_id = ""
        self.current_model_call_id = ""
        self.current_context_manifest_id = ""
        self.tool_started_events: dict[str, str] = {}
        self.approval_events: dict[str, str] = {}

    def project(self, event: AgentEvent, sequence: int) -> EventEnvelope:
        self._track_identity(event)
        event_id = uuid.uuid4().hex
        payload = self._payload(event)
        span_id, parent_span_id = self._span(event)
        causal = self._causal(event, event_id)
        observed_at = float(event.observed_at or time.time())
        source_timestamp = float(
            event.source_timestamp or observed_at)
        if event.span_id:
            span_id = event.span_id
        if event.parent_span_id:
            parent_span_id = event.parent_span_id
        trace = self._trace_context(span_id, parent_span_id)
        if (
            is_trace_id(event.trace_id)
            and not event.traceparent
            and event.trace_id != trace.trace_id
        ):
            trace = TraceContext(
                trace_id=event.trace_id,
                span_id=trace.span_id,
                parent_span_id=trace.parent_span_id,
                trace_flags=trace.trace_flags,
                trace_state=trace.trace_state,
            )
        # 只有合法的 W3C trace id 才透传；否则沿用本轮 run 的 trace，
        # 事件本身（审计证据）必须保留。
        event_trace_id = (
            str(event.trace_id)
            if is_trace_id(event.trace_id) else trace.trace_id)
        event_traceparent = str(event.traceparent or trace.traceparent)
        envelope = EventEnvelope(
            event_id=event_id,
            run_id=self.run_id,
            sequence=sequence,
            timestamp=observed_at,
            source_timestamp=source_timestamp,
            observed_at=observed_at,
            session_id=self.session_id,
            turn_id=self.turn_id,
            step=self.step,
            span_id=span_id,
            parent_span_id=parent_span_id,
            trace_id=event_trace_id,
            traceparent=event_traceparent,
            trace_state=dict(trace.trace_state),
            parent_event_id=causal.parent_event_id,
            model_call_id=causal.model_call_id,
            attempt_id=causal.attempt_id,
            context_manifest_id=causal.context_manifest_id,
            action_id=causal.action_id,
            approval_id=causal.approval_id,
            artifact_id=causal.artifact_id,
            verifier_id=causal.verifier_id,
            remote_task_id=causal.remote_task_id,
            trace_links=(
                *self.trace_links,
                *_event_trace_links(event),
            ),
            kind=event_kind(event),
            name=_snake_case(type(event).__name__),
            payload=payload,
        )
        self._advance_causality(event, event_id)
        return envelope

    def _track_identity(self, event: AgentEvent) -> None:
        event_session = getattr(event, "session_id", "")
        if isinstance(event_session, str) and event_session:
            self.session_id = event_session
        event_turn = getattr(event, "turn_id", "")
        if isinstance(event_turn, str) and event_turn:
            self.turn_id = event_turn
        if isinstance(event, StepStarted):
            self.step = max(0, int(event.step))

    def _span(self, event: AgentEvent) -> tuple[str, str]:
        if isinstance(event, RunStarted):
            return self.run_id, ""
        if isinstance(event, LLMAttemptCompleted):
            parent = f"step-{self.step}" if self.step else self.run_id
            return event.attempt_id or self.run_id, parent
        if isinstance(event, (ToolCallStarted, ToolCallCompleted)):
            tool_id = _safe_identifier(event.tool_call.id)
            if tool_id:
                return tool_id, (
                    f"step-{self.step}" if self.step else self.run_id)
        if isinstance(event, StepStarted):
            return f"step-{event.step}", self.run_id
        if self.step:
            return f"step-{self.step}", self.run_id
        return self.run_id, ""

    def _trace_context(
        self,
        span_id: str,
        parent_span_id: str,
    ) -> TraceContext:
        return TraceContext(
            trace_id=self.trace_context.trace_id,
            span_id=_trace_span_id(span_id or self.run_id),
            parent_span_id=(
                _trace_span_id(parent_span_id)
                if parent_span_id else ""
            ),
            trace_flags=self.trace_context.trace_flags,
            trace_state=self.trace_context.trace_state,
        )

    def _causal(self, event: AgentEvent, event_id: str) -> CausalRefs:
        parent = self.last_event_id
        action_id = ""
        approval_id = ""
        artifact_id = ""
        remote_task_id = ""
        model_call_id = self.current_model_call_id
        attempt_id = ""
        context_manifest_id = self.current_context_manifest_id
        verifier_id = ""
        if isinstance(event, ContextManifestCreated):
            manifest = event.manifest
            model_call_id = str(
                manifest.get("model_call_id") or model_call_id)
            context_manifest_id = str(
                manifest.get("digest") or context_manifest_id)
        elif isinstance(event, LLMResponseReceived):
            model_call_id = event.call_id or model_call_id or event_id
            attempt_id = event.attempt_id
            parent = self.last_event_id
        elif isinstance(event, LLMAttemptCompleted):
            model_call_id = event.call_id
            attempt_id = event.attempt_id
            parent = self.last_event_id
        elif isinstance(event, ToolCallStarted):
            action_id = event.tool_call.id
            parent = self.last_model_event_id or self.last_event_id
            model_call_id = self.current_model_call_id
        elif isinstance(event, ToolCallCompleted):
            action_id = event.tool_call.id
            parent = self.tool_started_events.get(
                event.tool_call.id, self.last_event_id)
        elif isinstance(event, ActionStateChanged):
            action_id = event.action_id
            parent = self.tool_started_events.get(
                event.action_id, self.last_event_id)
        elif isinstance(event, ApprovalRequested):
            approval_id = event.request_id or event.tool_call.id
            action_id = event.tool_call.id
            parent = self.tool_started_events.get(
                event.tool_call.id, self.last_event_id)
        elif isinstance(event, ApprovalResolved):
            approval_id = event.request_id
            parent = self.approval_events.get(
                event.request_id, self.last_event_id)
        elif isinstance(event, ArtifactLifecycleChanged):
            artifact_id = event.artifact_id
            action_id = event.action_id
        elif isinstance(event, AcceptanceEvaluated):
            verifier_id = str(
                event.acceptance.get("verifier_id")
                or event.acceptance.get("check_id")
                or event_id
            )
        return CausalRefs(
            parent_event_id=parent,
            model_call_id=model_call_id,
            attempt_id=attempt_id,
            context_manifest_id=context_manifest_id,
            action_id=action_id,
            approval_id=approval_id,
            artifact_id=artifact_id,
            verifier_id=verifier_id,
            remote_task_id=remote_task_id,
        )

    def _advance_causality(self, event: AgentEvent, event_id: str) -> None:
        if isinstance(event, ContextManifestCreated):
            manifest = event.manifest
            self.current_model_call_id = str(
                manifest.get("model_call_id") or "")
            self.current_context_manifest_id = str(
                manifest.get("digest") or "")
        elif isinstance(event, LLMResponseReceived):
            self.current_model_call_id = (
                self.current_model_call_id or event_id)
            self.last_model_event_id = event_id
        elif isinstance(event, ToolCallStarted):
            self.tool_started_events[event.tool_call.id] = event_id
        elif isinstance(event, ApprovalRequested):
            request_id = event.request_id or event.tool_call.id
            self.approval_events[request_id] = event_id
        self.last_event_id = event_id

    def _payload(self, event: AgentEvent) -> dict[str, Any]:
        if isinstance(event, RunStarted):
            return {
                "input": self._text(event.user_input, category="prompt"),
                "input_chars": len(event.user_input),
                "application": self._value(
                    event.application, category="paths"),
                "workflow": self._value(event.workflow),
                "task_id": self._text(event.task_id),
                "parent_task_id": self._text(event.parent_task_id),
            }
        if isinstance(event, (LLMStreamDelta, LLMThinkingDelta)):
            return {
                "text": self._text(
                    event.text, category="model_output"),
                "text_chars": len(event.text),
            }
        if isinstance(event, LLMAttemptCompleted):
            return self._generic_fields(event)
        if isinstance(event, LLMResponseReceived):
            return {
                "message": self._message(event.message),
                "usage": self._value(event.usage),
            }
        if isinstance(event, ToolCallStarted):
            return {"tool_call": self._tool_call(event.tool_call)}
        if isinstance(event, ToolProgress):
            return {
                "tool_call_id": self._text(event.tool_call_id),
                "tool_name": self._text(event.tool_name),
                "message": self._text(event.message),
                "data": self._value(event.data),
            }
        if isinstance(event, ToolOutputDelta):
            return {
                "tool_call_id": self._text(event.tool_call_id),
                "tool_name": self._text(event.tool_name),
                "stream": self._text(event.stream),
                "text": self._text(event.text),
                "text_chars": len(event.text),
            }
        if isinstance(event, ToolCallCompleted):
            return {
                "tool_call": self._tool_call(event.tool_call),
                "content": self._text(
                    event.content, category="tool_results"),
                "content_chars": len(event.content),
                "is_error": bool(event.is_error),
                "data": self._value(
                    event.data, category="tool_results"),
                "blocks": self._blocks(
                    event.blocks, category="tool_results"),
                "execution": self._value(dict(event.execution)),
            }
        if isinstance(event, (ApprovalRequested, PermissionDenied)):
            return {
                "tool_call": self._tool_call(event.tool_call),
                "reason": self._text(event.reason),
                **({"request_id": self._text(event.request_id)}
                   if isinstance(event, ApprovalRequested) else {}),
                **({"approval_request": self._value(event.approval_request)}
                   if isinstance(event, ApprovalRequested) else {}),
            }
        if isinstance(event, ContextAssembled):
            return {
                "snapshot": self._context_snapshot(event.snapshot),
                "ledger": self._value(event.ledger or {}),
            }
        return self._generic_fields(event)

    def _generic_fields(self, event: AgentEvent) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for definition in fields(event):
            value = getattr(event, definition.name)
            if definition.name in {"snapshot", "message", "tool_call"}:
                continue
            if definition.name in {
                "source_timestamp",
                "observed_at",
                "trace_id",
                "span_id",
                "parent_span_id",
                "traceparent",
            }:
                continue
            payload[definition.name] = self._value(
                value,
                category=_field_category(definition.name),
            )
        return payload

    def _context_snapshot(self, snapshot: ContextUsageSnapshot) -> dict[str, Any]:
        value = self._value(snapshot.as_record())
        return value if isinstance(value, dict) else {}

    def _tool_call(self, tool_call: ToolCall) -> dict[str, Any]:
        return {
            "id": self._text(tool_call.id),
            "name": self._text(tool_call.name),
            "arguments_captured": self.capture_policy.allows(
                "tool_arguments"),
            "arguments_present": bool(tool_call.arguments),
            "arguments": self._value(
                tool_call.arguments, category="tool_arguments"),
        }

    def _message(self, message: Message) -> dict[str, Any]:
        result: dict[str, Any] = {
            "role": self._text(message.role),
            "content": self._text(
                message.content or "", category="model_output"),
            "content_chars": len(message.content or ""),
        }
        if message.tool_calls:
            result["tool_calls"] = [
                self._tool_call(call)
                for call in message.tool_calls[:self.max_collection_items]
            ]
        if message.tool_call_id:
            result["tool_call_id"] = self._text(message.tool_call_id)
        if message.tool_name:
            result["tool_name"] = self._text(message.tool_name)
        if message.tool_is_error is not None:
            result["tool_is_error"] = bool(message.tool_is_error)
        if message.images:
            result["image_count"] = len(message.images)
        if message.tool_blocks:
            result["blocks"] = self._blocks(
                message.tool_blocks, category="tool_results")
        return result

    def _blocks(
        self,
        blocks: Sequence[object],
        *,
        category: str = "",
    ) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        for block in list(blocks)[:self.max_collection_items]:
            if isinstance(block, TextBlock):
                output.append({
                    "type": "text",
                    "text": self._text(block.text, category=category),
                })
            elif isinstance(block, ImageBlock):
                output.append({
                    "type": "image",
                    "media_type": self._text(block.media_type),
                    "alt": self._text(block.alt),
                    "bytes": len(block.data_b64),
                })
            elif isinstance(block, ResourceBlock):
                output.append({
                    "type": "resource",
                    "uri": self._text(block.uri, category="paths"),
                    "name": self._text(block.name or ""),
                    "mime_type": self._text(block.mime_type or ""),
                    "text": self._text(
                        block.text or "", category=category),
                    "text_chars": len(block.text or ""),
                })
            elif isinstance(block, StructuredBlock):
                output.append({
                    "type": "structured",
                    "data": self._value(block.data, category=category),
                })
            else:
                output.append({"type": "unknown"})
        return output

    def _text(self, value: object, *, category: str = "") -> str:
        raw = self.redactor.redact(str(_enum_value(value) or ""))
        if not self.capture_policy.allows(category):
            return ""
        if len(raw) <= self.max_string_chars:
            return raw
        return raw[: self.max_string_chars - 1] + "…"

    def _value(
        self,
        value: object,
        *,
        depth: int = 0,
        category: str = "",
    ) -> Any:
        if depth > 6:
            return "<depth-limit>"
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            return self._text(value, category=category)
        if isinstance(value, Path):
            return self._text(value, category="paths")
        if isinstance(value, Enum):
            return self._value(
                value.value, depth=depth + 1, category=category)
        if isinstance(value, Mapping):
            output: dict[str, Any] = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= self.max_collection_items:
                    output["__truncated__"] = True
                    break
                safe_key = self._text(key)
                output[safe_key] = self._value(
                    item,
                    depth=depth + 1,
                    category=_field_category(str(key)) or category,
                )
            return output
        if isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
            sequence_output = [
                self._value(
                    item,
                    depth=depth + 1,
                    category=category,
                )
                for item in items[:self.max_collection_items]
            ]
            if len(items) > self.max_collection_items:
                sequence_output.append("<truncated>")
            return sequence_output
        return self._text(value, category=category)

    def payload_hash(self, payload: Mapping[str, Any]) -> str:
        return stable_hash(dict(payload))


def _field_category(name: str) -> str:
    key = str(name or "").strip().lower()
    if key in {"input", "prompt", "prompt_body", "user_input"}:
        return "prompt"
    if "memory" in key:
        return "memory"
    if "tool_argument" in key or key in {
        "arguments",
        "tool_arguments",
        "parameters",
    }:
        return "tool_arguments"
    if key in {
        "content",
        "tool_result",
        "tool_results",
        "result",
        "output",
    }:
        return "tool_results"
    if key in {"text", "message", "response"} or "model_output" in key:
        return "model_output"
    if key in {"path", "uri", "workspace", "workspace_root"} or (
        key.endswith("_path") or key.endswith("_uri")
    ):
        return "paths"
    return ""


def _event_trace_links(event: AgentEvent) -> tuple[TraceLink, ...]:
    raw = getattr(event, "trace_links", ())
    if not isinstance(raw, (list, tuple)):
        return ()
    output: list[TraceLink] = []
    for item in raw:
        if isinstance(item, TraceLink):
            output.append(item)
        elif isinstance(item, Mapping):
            try:
                output.append(TraceLink.from_dict(item))
            except (TypeError, ValueError):
                continue
    return tuple(output)


__all__ = ["EventProjector", "event_kind"]
