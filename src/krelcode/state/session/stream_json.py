"""Stream-json 协议：SessionEvent 与 UTF-8 JSONL 消息之间的纯适配层。

协议是 CLI/SDK 的边界，不进入 AgentLoop。每行一个 JSON 对象，查询事件
保留 ``turn_id`` 与单调 ``sequence``；终态统一为 ``result``，因此上层无需
理解 Python 内部事件类。
"""


import json
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from krelcode.core.events import AcceptanceEvaluated, ApprovalRequested, BudgetThresholdReached, BudgetUpdated, ErrorOccurred, HookTriggered, LLMAttemptCompleted, LLMResponseReceived, LLMStreamDelta, LLMThinkingDelta, LoopPhaseChanged, MiddlewareEvaluated, ObservationRecorded, PermissionDenied, QueryPhaseChanged, RecoveryDecided, RunCancelled, RunFinished, RunFailed, RunStarted, SecurityDecisionRecorded, ShellJobFinished, ShellJobOutput, ShellJobStarted, StepStarted, SubagentFeedUpdated, SubagentFinished, SubagentSpawned, SubagentStateChanged, ToolCallCompleted, ToolCallStarted, ToolOutputDelta, ToolProgress, UserInputRequested, UserInputResolved
from krelcode.core.context_events import CompactCheckpointCreated, CompactionRehydrated, CompactionValidated, ContextAssembled, ContextManifestCreated, ContextCompressed, ContextDropped, ContextMicrocompacted, KnowledgeLoaded, MemoryCandidateObserved, MemoryGovernanceChanged, MemoryLoaded, MemoryWritten
from krelcode.core.messages import ImageRef
from krelcode.decision.agent.turn.entry.query import QueryEvent
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.semantic_events import EventVisibility
from .stream_json_memory import memory_event_payload
from .stream_json_runtime import compaction_rehydrated_payload, compaction_validated_payload, context_manifest_payload, extended_runtime_payload, job_payload, middleware_payload, recovery_payload
from .stream_json_schema import STREAM_JSON_PROTOCOL_NAME as PROTOCOL_NAME, STREAM_JSON_PROTOCOL_VERSION as PROTOCOL_VERSION, validate_stream_event
from .semantic_protocol import (
    classify_event,
    semantic_envelope_fields,
    semantic_result_fields,
)




@dataclass(frozen=True)
class StreamJsonMetadata:
    session_id: Optional[str]
    cwd: str
    provider: str
    model: str
    tools: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    permission_mode: str = "default"
    run_mode: str = "json"
    include_debug: bool = False
    include_semantic_envelope: bool = False
from .stream_json_parse import (
    _control_request_id,
    _message_payload,
    _parse_content,
    _tool_call_payload,
    _validate_input_envelope,
    parse_input_line,
)

class StreamJsonEncoder:
    """把内部事件编码为稳定的 JSON-compatible message。"""

    def __init__(self, metadata: StreamJsonMetadata) -> None:
        self.metadata = metadata

    def init_message(self) -> Dict[str, Any]:
        payload = {
            "type": "system",
            "subtype": "init",
            "protocol": PROTOCOL_NAME,
            "protocol_version": PROTOCOL_VERSION,
            "session_id": self.metadata.session_id,
            "cwd": self.metadata.cwd,
            "provider": self.metadata.provider,
            "model": self.metadata.model,
            "mode": self.metadata.run_mode,
            "permission_mode": self.metadata.permission_mode,
            "tools": list(self.metadata.tools),
            "mcp_servers": list(self.metadata.mcp_servers),
        }
        validate_stream_event(payload)
        return payload

    def session_end_message(self, reason: str = "eof") -> Dict[str, Any]:
        payload = {"type": "system", "subtype": "session_end", "session_id": self.metadata.session_id, "reason": reason}
        validate_stream_event(payload)
        return payload

    def encode(
        self,
        query_event: QueryEvent,
        *,
        result_extra: Optional[Mapping[str, Any]] = None,
        extra_fields: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        event = query_event.event
        payload: Dict[str, Any]
        terminal_fields: Optional[Dict[str, Any]] = None

        if isinstance(event, RunStarted):
            payload = {
                "type": "system",
                "subtype": "turn_started",
                "content": event.user_input,
                "application": dict(event.application),
                "agent_contract": dict(event.agent_contract),
                "workflow": dict(event.workflow),
            }
        elif isinstance(event, AcceptanceEvaluated):
            payload = {
                "type": "acceptance",
                "subtype": "evaluated",
                "acceptance": dict(event.acceptance),
            }
        elif isinstance(event, LoopPhaseChanged):
            payload = {
                "type": "loop",
                "subtype": "phase_changed",
                "phase": event.phase,
                "previous_phase": event.previous_phase,
                "reason": event.reason,
                "step": event.step,
                "transition": dict(event.transition),
            }
        elif isinstance(event, MiddlewareEvaluated):
            payload = middleware_payload(event)
        elif isinstance(event, RecoveryDecided):
            payload = recovery_payload(event)
        elif isinstance(event, ObservationRecorded):
            payload = {
                "type": "observation",
                "subtype": "recorded",
                "observation": dict(event.observation),
            }
        elif isinstance(event, BudgetUpdated):
            payload = {
                "type": "budget",
                "subtype": "updated",
                "budget": dict(event.budget),
            }
        elif isinstance(event, BudgetThresholdReached):
            payload = {
                "type": "budget",
                "subtype": "threshold",
                "level": event.level,
                "dimensions": list(event.dimensions),
                "budget": dict(event.budget),
            }
        elif isinstance(event, RunFailed):
            payload = {
                "type": "error",
                "subtype": "run_failed",
                "error": event.detail or event.reason,
                "context": event.termination,
                "unfinished": dict(event.unfinished),
                "category": "error",
                "code": event.termination,
                "error_message": event.detail or event.reason,
                "retryable": False,
                "requires_user": False,
                "recovery_options": ["retry", "replan", "escalate"],
            }
        elif isinstance(event, StepStarted):
            payload = {"type": "step", "subtype": "started", "step": event.step}
        elif isinstance(event, QueryPhaseChanged):
            payload = {
                "type": "query",
                "subtype": "phase_changed",
                "phase": event.phase,
                "detail": event.detail,
            }
        elif isinstance(event, LLMStreamDelta):
            payload = {
                "type": "assistant",
                "subtype": "text_delta",
                "text": event.text,
            }
        elif isinstance(event, LLMThinkingDelta):
            payload = {
                "type": "assistant",
                "subtype": "thinking_delta",
                "text": event.text,
            }
        elif isinstance(event, LLMAttemptCompleted):
            payload = {
                "type": "usage",
                "subtype": "model_attempt",
                "model_attempt": {
                    "call_id": event.call_id,
                    "attempt_id": event.attempt_id,
                    "attempt_index": event.attempt_index,
                    "provider": event.provider,
                    "model": event.model,
                    "requested_model": event.requested_model,
                    "outcome": event.outcome,
                    "started_at": event.started_at,
                    "finished_at": event.finished_at,
                    "ttft_ms": event.ttft_ms,
                    "total_duration_ms": event.total_duration_ms,
                    "input_tokens": event.input_tokens,
                    "output_tokens": event.output_tokens,
                    "cache_read_tokens": event.cache_read_tokens,
                    "cache_creation_tokens": event.cache_creation_tokens,
                    "usage_source": event.usage_source,
                    "settlement_status": event.settlement_status,
                    "actual_cost_usd": event.actual_cost_usd,
                    "error_kind": event.error_kind,
                    "recovery_action": event.recovery_action,
                    "step_id": event.step_id,
                },
            }
        elif isinstance(event, LLMResponseReceived):
            payload = {
                "type": "assistant",
                "subtype": "message",
                "message": _message_payload(event.message),
                "usage": dict(event.usage),
            }
        elif isinstance(event, ToolCallStarted):
            payload = {
                "type": "tool",
                "subtype": "started",
                "tool_call": _tool_call_payload(event.tool_call),
            }
        elif isinstance(event, ToolProgress):
            payload = {
                "type": "tool",
                "subtype": "progress",
                "tool_call_id": event.tool_call_id,
                "tool_name": event.tool_name,
                "message": event.message,
                "data": dict(event.data),
            }
        elif isinstance(event, ToolOutputDelta):
            payload = {
                "type": "tool",
                "subtype": "output_delta",
                "tool_call_id": event.tool_call_id,
                "tool_name": event.tool_name,
                "text": event.text,
                "stream": event.stream,
            }
        elif isinstance(event, ToolCallCompleted):
            payload = {
                "type": "tool",
                "subtype": "completed",
                "tool_call": _tool_call_payload(event.tool_call),
                "content": event.content,
                "is_error": event.is_error,
                "data": dict(event.data),
                "execution": dict(event.execution),
                "source_timestamp": event.source_timestamp,
                "observed_at": event.observed_at,
            }
        elif (runtime_payload := extended_runtime_payload(event)) is not None:
            payload = runtime_payload
        elif isinstance(event, ApprovalRequested):
            payload = {
                "type": "permission",
                "subtype": "requested",
                "tool_call": _tool_call_payload(event.tool_call),
                "reason": event.reason,
                "permission_id": event.request_id or event.tool_call.id, "approval_request": dict(event.approval_request),
            }
        elif isinstance(event, PermissionDenied):
            payload = {
                "type": "permission",
                "subtype": "denied",
                "tool_call": _tool_call_payload(event.tool_call),
                "reason": event.reason,
            }
        elif isinstance(event, SecurityDecisionRecorded):
            payload = {
                "type": "permission",
                "subtype": "security_decision",
                "tool_call_id": event.tool_call_id,
                "security": dict(event.security),
            }
        elif isinstance(event, ContextAssembled):
            payload = {
                "type": "context",
                "subtype": "assembled",
                "event": "context_assembled",
                "snapshot": event.snapshot.as_record(),
                **({"ledger": dict(event.ledger)} if event.ledger is not None else {}),
            }
        elif isinstance(event, ContextManifestCreated):
            payload = context_manifest_payload(event)
        elif isinstance(event, ContextDropped):
            payload = {
                "type": "context",
                "subtype": "dropped",
                "event": "context_dropped",
                "items": list(event.items),
                "reason": event.reason,
            }
        elif isinstance(event, (
            MemoryLoaded,
            MemoryCandidateObserved,
            MemoryWritten,
            MemoryGovernanceChanged,
        )):
            memory_payload = memory_event_payload(event)
            assert memory_payload is not None
            payload = memory_payload
        elif isinstance(event, KnowledgeLoaded):
            payload = {
                "type": "knowledge",
                "subtype": "loaded",
                "event": "knowledge_loaded",
                "document_ids": list(event.document_ids),
                "chunk_ids": list(event.chunk_ids),
                "sources": list(event.sources),
                "scope_counts": dict(event.scope_counts),
                "tokens": event.tokens,
                "query_digest": event.query_digest,
                "query_chars": event.query_chars,
                "retrieval_ms": event.retrieval_ms,
                "status": event.status,
            }
        elif isinstance(event, CompactCheckpointCreated):
            payload = {
                "type": "compact",
                "subtype": "checkpoint",
                "event": "compact_checkpoint",
                "checkpoint_id": event.checkpoint_id,
                "generation": event.generation,
                "before_tokens": event.before_tokens,
                "after_tokens": event.after_tokens,
                "summary_digest": event.summary_digest,
                "strategy": event.strategy,
                "trigger": event.trigger,
                "source_savings": dict(event.source_savings),
            }
        elif isinstance(event, ContextMicrocompacted):
            payload = {
                "type": "context",
                "subtype": "microcompacted",
                "trigger": event.trigger,
                "before_tokens": event.before_tokens,
                "after_tokens": event.after_tokens,
                "compacted_count": event.compacted_count,
                "preserved_count": event.preserved_count,
                "protected_count": event.protected_count,
                "summarized_count": event.summarized_count,
                "referenced_count": event.referenced_count,
            }
        elif isinstance(event, ContextCompressed):
            payload = {
                "type": "context",
                "subtype": "compressed",
                "before_tokens": event.before_tokens,
                "after_tokens": event.after_tokens,
                "strategy": event.strategy,
                "summary_source": event.summary_source,
                "generation": event.generation,
                "high_watermark_tokens": event.high_watermark_tokens,
                "low_watermark_tokens": event.low_watermark_tokens,
                "source_savings": dict(event.source_savings),
                "checkpoint_id": event.checkpoint_id,
                "summary_attempt": dict(event.summary_attempt),
            }
        elif isinstance(event, CompactionRehydrated):
            payload = compaction_rehydrated_payload(event)
        elif isinstance(event, CompactionValidated):
            payload = compaction_validated_payload(event)
        elif isinstance(event, HookTriggered):
            payload = {
                "type": "hook",
                "subtype": "triggered",
                "trigger": event.trigger,
                "matched": event.matched,
                "blocked": event.blocked,
                "tool": event.tool_name,
                "reason": event.reason,
                "system_message": event.system_message,
            }
        elif isinstance(event, (ShellJobStarted, ShellJobOutput, ShellJobFinished)):
            payload = job_payload(event)
        elif isinstance(event, SubagentSpawned):
            payload = {
                "type": "subagent",
                "subtype": "started",
                "agent_id": event.agent_id,
                "task": event.task,
                "definition": event.definition,
                "delegation_id": event.delegation_id,
                "parent_task_id": event.parent_task_id,
                "parent_turn_id": event.parent_turn_id,
                "parent_session_id": event.parent_session_id,
                "parent_tool_call_id": event.parent_tool_call_id,
                "relation_kind": event.relation_kind,
                "responsibility_owner": event.responsibility_owner,
                "contract_hash": event.contract_hash,
            }
        elif isinstance(event, SubagentFeedUpdated):
            payload = {
                "type": "subagent",
                "subtype": "feed",
                "agent_id": event.agent_id,
                "agent_sequence": event.sequence,
                "kind": event.kind,
                "text": event.text,
                "data": event.data,
            }
        elif isinstance(event, SubagentStateChanged):
            payload = {
                "type": "subagent",
                "subtype": "state",
                "agent_id": event.agent_id,
                "status": event.status,
                "reason": event.reason,
                "delegation_id": event.delegation_id,
                "responsibility_owner": event.responsibility_owner,
            }
        elif isinstance(event, SubagentFinished):
            payload = {
                "type": "subagent",
                "subtype": "finished",
                "agent_id": event.agent_id,
                "status": event.status,
                "preview": event.preview,
                "delegation_id": event.delegation_id,
                "accepted": event.accepted,
                "responsibility_owner": event.responsibility_owner,
            }
        elif isinstance(event, UserInputRequested):
            payload = {
                "type": "input",
                "subtype": "requested",
                "input_id": event.request_id,
                "prompt": event.prompt,
                "options": list(event.options),
                "allow_free_text": event.allow_free_text,
            }
        elif isinstance(event, UserInputResolved):
            payload = {
                "type": "input",
                "subtype": "resolved",
                "input_id": event.request_id,
                "answered": event.answered,
            }
        elif isinstance(event, RunFinished):
            terminal_fields = {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": event.final_text,
            }
            payload = {**terminal_fields, **dict(result_extra or {})}
        elif isinstance(event, RunCancelled):
            terminal_fields = {
                "type": "result",
                "subtype": "cancelled",
                "is_error": True,
                "result": event.reason,
            }
            payload = {**terminal_fields, **dict(result_extra or {})}
        elif isinstance(event, ErrorOccurred):
            payload = {
                "type": "error",
                "subtype": "occurred",
                "error": event.error,
                "context": event.context,
                "category": "tool" if event.context else "internal",
                "code": event.context or "error_occurred",
                "error_message": event.error,
                "retryable": False,
                "requires_user": False,
                "recovery_options": ["retry", "escalate"],
            }
        else:
            payload = {
                "type": "event",
                "subtype": type(event).__name__,
            }

        if extra_fields:
            payload.update(dict(extra_fields))
        if terminal_fields is not None:
            # result 的语义字段不能由 request_id 或其他扩展元数据覆盖。
            payload.update(terminal_fields)
        # Envelope 字段最后写入，扩展字段不能伪造顺序或 turn 身份。
        envelope = {
            "turn_id": query_event.turn_id,
            "sequence": query_event.sequence,
            "session_id": self.metadata.session_id,
        }
        if query_event.task_id:
            envelope["task_id"] = query_event.task_id
        if query_event.parent_task_id:
            envelope["parent_task_id"] = query_event.parent_task_id
        if query_event.call_id:
            envelope["call_id"] = query_event.call_id
        payload.update(envelope)
        if self.metadata.include_semantic_envelope:
            payload.update(semantic_envelope_fields(
                event,
                session_id=self.metadata.session_id or "",
                task_id=query_event.task_id,
                turn_id=query_event.turn_id,
                sequence=query_event.sequence,
                event_type=query_event.event_type,
            ))
        validate_stream_event(payload)
        return payload

    def is_visible(self, query_event: QueryEvent) -> bool:
        visibility = classify_event(query_event.event).visibility
        if visibility in {EventVisibility.USER, EventVisibility.OPERATOR}:
            return True
        return bool(self.metadata.include_debug)

    def job_event_message(self, event: ShellJobStarted | ShellJobOutput | ShellJobFinished) -> Dict[str, Any]:
        payload = job_payload(event)
        if isinstance(event, ShellJobOutput):
            # Job 自身 cursor 使用 sequence；QueryEvent envelope 中则保留 job_sequence
            # 以免两者在 encoder.encode() 中互相覆盖。
            payload["sequence"] = event.sequence
        payload["session_id"] = self.metadata.session_id
        validate_stream_event(payload)
        return payload

    def result_message(
        self,
        *,
        subtype: str,
        result: str,
        is_error: bool,
        turn_id: str = "",
        sequence: Optional[int] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "type": "result",
            "subtype": subtype,
            "is_error": is_error,
            "result": result,
            "turn_id": turn_id,
            "session_id": self.metadata.session_id,
        }
        if self.metadata.include_semantic_envelope:
            payload.update(semantic_result_fields(
                session_id=self.metadata.session_id or "",
                turn_id=turn_id,
                sequence=sequence or 0,
                subtype=subtype,
                is_error=is_error,
            ))
        if sequence is not None:
            payload["sequence"] = sequence
        payload.update(dict(extra or {}))
        # 终态与 envelope 字段不可被额外元数据覆盖。
        payload.update({
            "type": "result",
            "subtype": subtype,
            "is_error": is_error,
            "result": result,
            "turn_id": turn_id,
            "session_id": self.metadata.session_id,
        })
        if sequence is not None:
            payload["sequence"] = sequence
        validate_stream_event(payload)
        return payload


def dumps_message(message: Mapping[str, Any]) -> str:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


