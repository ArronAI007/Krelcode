"""会话持久化：EventBus 的旁路订阅者（内核对其零感知）。

JSONL 格式，两类记录：
- 审计事件流：user_input / tool_call / tool_result / permission_denied /
  context_assembled / context_compressed / run_finished（每事件一行，
  便于 grep 与回放）
- history 快照：每次 RunFinished 落一行完整对话历史（--resume 用最后一条恢复）

文件：<workspace>/.krelcode/sessions/YYYYmmdd-HHMMSS-<pid>.jsonl
"""

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from krelcode.core.events import ActionInterrupted, ActionStateChanged, AcceptanceEvaluated, BudgetThresholdReached, BudgetUpdated, ApprovalRequested, ApprovalResolved, ArtifactLifecycleChanged, DirectiveApplied, ErrorClassified, EventBus, HookTriggered, InterruptAcknowledged, InterruptRequested, LoopPhaseChanged, MiddlewareEvaluated, ObservationRecorded, PlanUpdated, ProgressUpdated, PermissionDenied, RecoveryDecided, RunCancelled, RunFinished, RunFailed, RunStarted, SecurityDecisionRecorded, SideEffectConfirmationRequired, ShellJobFinished, ShellJobStarted, SubagentFeedUpdated, SubagentFinished, SubagentSpawned, SubagentStateChanged, TaskStateChanged, ToolCallCompleted, ToolCallStarted, UserInputRequested, UserInputResolved, UserSteered, UsageUpdated
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import CompactCheckpointCreated, CompactionRehydrated, CompactionValidated, ContextAssembled, ContextManifestCreated, ContextCheckpointCreated, ContextCompressed, ContextDropped, ContextMicrocompacted, KnowledgeLoaded, MemoryCandidateObserved, MemoryGovernanceChanged, MemoryLoaded, MemoryWritten
from krelcode.core.messages import Message
from krelcode.core.redact import SecretRedactor
from krelcode.core.codec import history_to_dicts
from krelcode.state.storage.event_log import LocalEventLog
from .entry_recorder import EntryRecorder
def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    return default


from krelcode.core.event_dispatch import SubscriberPolicy

# re-exported from .session_files (public surface preserved)
from .session_files import (
    _now as _now,
    latest_session as latest_session,
    load_branch_summaries as load_branch_summaries,
    load_history as load_history,
    load_history_report as load_history_report,
    load_latest_context_checkpoint_id as load_latest_context_checkpoint_id,
    new_session_path as new_session_path,
)
class SessionRecorder:
    def __init__(
        self,
        path: Path,
        get_history: Callable[[], List[Message]],
        redactor: Optional[SecretRedactor] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """get_history: 无参可调用，返回当前 List[Message]（避免循环依赖注入 loop）。"""
        self.path = Path(path)
        self._get_history = get_history
        self._redactor = redactor
        self.metadata = dict(metadata or {})
        self._unsub: Optional[object] = None
        self._session_start_written = False
        self._current_session_id = str(
            self.metadata.get("session_id") or "")
        self._current_task_id = ""
        self._current_business_task_id = ""
        self._current_runtime_execution_id = ""
        self._current_parent_task_id = ""
        self._current_call_id = ""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.event_log = LocalEventLog(
            self.path,
            redactor=self._redactor,
        )
        self.entries = EntryRecorder(
            self.path,
            self._write,
            lambda: self._current_session_id or self.path.stem,
        )
    def attach(
        self,
        bus: EventBus,
        *,
        policy: Optional[SubscriberPolicy] = None,
    ) -> None:
        """挂到总线上；``policy`` 由装配根注入（critical=True, thread）。"""
        self._unsub = bus.subscribe(self.on_event, policy=policy)
        if self.metadata and not self._session_start_written:
            self._write({
                "type": "session_start",
                "ts": _now(),
                **self.metadata,
            })
            self._session_start_written = True
    def detach(self) -> None:
        if self._unsub is not None:
            self._unsub()  # type: ignore[operator]
            self._unsub = None

    async def on_event(self, event: AgentEvent) -> None:
        record = self._event_record(event)
        if record is None:
            return
        self._write(record)
        if isinstance(event, (RunFinished, RunCancelled, RunFailed)):
            # 兼容写：`history` 快照留给旧版本/旧工具读；新载入以 entry 投影为准
            # （007 契约：entry 事实流 > 快照，本地设计产物不入库）。
            self.flush_history(turn_id=event.turn_id)
        elif isinstance(event, ContextCompressed):
            self.entries.record_compaction(event, self._get_history())
    def flush_history(self, *, turn_id: str = "") -> None:
        """持久化当前完整历史；取消/分叉/rewind 后均以最后一条为准。"""
        self.entries.record_new(self._get_history())
        record = {"type": "history", "ts": _now(),
                  "messages": history_to_dicts(self._get_history())}
        if turn_id:
            record["turn_id"] = turn_id
        self._write(record)
    def set_inherited_parent(self, entry_id: str, history_count: int) -> None:
        self.entries.set_inherited_parent(entry_id, history_count)
    def record_compaction(self, event: object) -> None:
        self.entries.record_compaction(event, self._get_history())

    @property
    def current_entry_id(self) -> str:
        return self.entries.current_entry_id
    def record_branch_summary(
        self,
        summary: str,
        *,
        from_turn: str = "",
        to_turn: str = "",
    ) -> None:
        self.entries.record_branch_summary(
            summary, from_turn=from_turn, to_turn=to_turn)
    def record_repair(
        self,
        *,
        dropped_count: int,
        reason: str = "",
    ) -> None:
        """打断修复：追加 repair 条目（原文保留在 raw 视图里）。"""
        self.entries.record_repair(
            dropped_count=dropped_count, reason=reason)
    def record_rewind(
        self,
        *,
        target_index: int,
        target_turn_id: str,
        removed_turns: int,
        restored: int = 0,
        deleted: int = 0,
        keep_messages: Optional[int] = None,
    ) -> None:
        """记录一次联合回退：追加 rewind 条目 + 兼容快照。"""
        self.entries.record_rewind_entry(
            # 回退点用"保留的消息条数"表达（turn 索引与 history 索引不是一回事）
            keep_count=(keep_messages if keep_messages is not None else target_index),
            target_turn_id=target_turn_id,
            reason=f"removed_turns={removed_turns}",
        )
        self._write({
            "type": "rewind",
            "ts": _now(),
            "target_index": target_index,
            "target_turn_id": target_turn_id,
            "removed_turns": removed_turns,
            "restored_files": restored,
            "deleted_files": deleted,
        })
        self.flush_history()
    def update_metadata(self, **metadata: Any) -> None:
        """追加一条可覆盖的会话元数据（当前用于 rename）。"""
        self.metadata.update(metadata)
        self._write({"type": "session_meta", "ts": _now(), **metadata})
    def record_context_checkpoint(self, record: dict[str, Any]) -> None:
        """Append a content-light ContextCheckpoint reference to this session."""
        checkpoint_id = str(record.get("id", record.get("checkpoint_id", "")) or "")
        if not checkpoint_id:
            return
        payload = {
            "type": "context_checkpoint",
            "ts": _now(),
            "checkpoint_id": checkpoint_id,
            **{
                key: value for key, value in record.items()
                if key not in {"type", "id", "checkpoint_id", "ts"}
            },
        }
        self._write(payload)
    def _event_record(self, event: AgentEvent) -> Optional[dict[str, Any]]:
        ts = _now()
        if isinstance(event, RunStarted):
            self._current_session_id = event.session_id or self._current_session_id
            self._current_task_id = event.task_id
            self._current_business_task_id = event.business_task_id
            self._current_runtime_execution_id = (
                event.runtime_execution_id or event.task_id)
            self._current_parent_task_id = event.parent_task_id
            self._current_call_id = event.call_id
            record = {"type": "user_input", "ts": ts, "content": event.user_input}
            if event.turn_id:
                record["turn_id"] = event.turn_id
            if event.session_id:
                record["session_id"] = event.session_id
            if event.task_id:
                record["task_id"] = event.task_id
            if event.business_task_id:
                record["business_task_id"] = event.business_task_id
            if event.runtime_execution_id:
                record["runtime_execution_id"] = event.runtime_execution_id
            if event.parent_task_id:
                record["parent_task_id"] = event.parent_task_id
            if event.call_id:
                record["call_id"] = event.call_id
            if event.agent_contract:
                record["agent_contract"] = dict(event.agent_contract)
            return record
        if isinstance(event, AcceptanceEvaluated):
            return {
                "type": "acceptance_evaluated",
                "ts": ts,
                "acceptance": dict(event.acceptance),
            }
        if isinstance(event, LoopPhaseChanged):
            return {
                "type": "loop_phase",
                "ts": ts,
                "phase": event.phase,
                "previous_phase": event.previous_phase,
                "step": event.step,
                "reason": event.reason,
                "transition": dict(event.transition),
                "turn_id": event.transition.get("turn_id", ""),
            }
        if isinstance(event, MiddlewareEvaluated):
            return {
                "type": "middleware_evaluated",
                "ts": ts,
                "lifecycle_point": event.lifecycle_point,
                "action": event.action,
                "reason": event.reason,
                "evaluations": [
                    dict(item) for item in event.evaluations
                ],
                "applied_patches": [
                    dict(item) for item in event.applied_patches
                ],
            }
        if isinstance(event, RecoveryDecided):
            return {
                "type": "recovery_decided",
                "ts": ts,
                "failure_class": event.failure_class,
                "strategy": event.strategy,
                "reason": event.reason,
                "retryable": event.retryable,
                "requires_replan": event.requires_replan,
                "requires_user": event.requires_user,
                "attempt": event.attempt,
                "evidence": dict(event.evidence),
            }
        if isinstance(event, ObservationRecorded):
            return {
                "type": "observation",
                "ts": ts,
                "observation": dict(event.observation),
            }
        if isinstance(event, BudgetUpdated):
            return {
                "type": "budget_updated",
                "ts": ts,
                "budget": dict(event.budget),
            }
        if isinstance(event, BudgetThresholdReached):
            return {
                "type": "budget_threshold",
                "ts": ts,
                "level": event.level,
                "dimensions": list(event.dimensions),
                "budget": dict(event.budget),
            }
        if isinstance(event, SecurityDecisionRecorded):
            return {
                "type": "security_decision",
                "ts": ts,
                "tool_call_id": event.tool_call_id,
                "security": dict(event.security),
            }
        if isinstance(event, SideEffectConfirmationRequired):
            return {
                "type": "side_effect_confirmation_required",
                "ts": ts,
                "effect_id": event.effect_id,
                "task_id": event.task_id,
                "action_id": event.action_id,
                "tool_call_id": event.tool_call_id,
                "kind": event.kind,
                "resource": event.resource,
                "status": event.status,
                "reason": event.reason[:300],
            }
        if isinstance(event, ToolCallStarted):
            return {"type": "tool_call", "ts": ts, "id": event.tool_call.id,
                    "name": event.tool_call.name, "arguments": event.tool_call.arguments}
        if isinstance(event, ToolCallCompleted):
            content = event.content
            if len(content) > 500:
                content = content[:500] + "…"
            return {
                "type": "tool_result",
                "ts": ts,
                "source_ts": event.source_timestamp,
                "observed_ts": event.observed_at,
                "id": event.tool_call.id,
                "is_error": event.is_error,
                "content": content,
                "execution": dict(event.execution),
            }
        if isinstance(event, ActionStateChanged):
            return {
                "type": "action_state",
                "ts": ts,
                "action_id": event.action_id,
                "status": event.status,
                "capability_id": event.capability_id,
                "detail": dict(event.detail),
            }
        if isinstance(event, TaskStateChanged):
            return {
                "type": "task_state_changed",
                "ts": ts,
                "task_id": event.task_id,
                "state": event.state,
                "previous_state": event.previous_state,
                "reason": event.reason[:300],
                "wait_kind": event.wait_kind,
                "resume_token": event.resume_token,
                "checkpoint_id": event.checkpoint_id,
            }
        if isinstance(event, ProgressUpdated):
            return {
                "type": "progress_updated",
                "ts": ts,
                "stage": event.stage,
                "milestone": event.milestone,
                "message": event.message[:300],
                "completed": event.completed,
                "total": event.total,
                "percent": event.percent,
                "step": event.step,
            }
        if isinstance(event, ApprovalRequested):
            return {
                "type": "approval_requested",
                "ts": ts,
                "request_id": event.request_id or event.tool_call.id,
                "tool_call_id": event.tool_call.id,
                "tool_name": event.tool_call.name,
                "reason": event.reason[:300],
                "approval_request": dict(event.approval_request),
            }
        if isinstance(event, ApprovalResolved):
            return {
                "type": "approval_resolved",
                "ts": ts,
                "request_id": event.request_id,
                "decision": event.decision,
                "tool_call_id": event.tool_call_id,
                "tool_name": event.tool_name,
                "scope": event.scope,
                "approver": event.approver,
                "reason": event.reason[:300],
                "grant_id": event.grant_id,
                "revalidation": event.revalidation,
                "metadata": dict(event.metadata),
            }
        if isinstance(event, ArtifactLifecycleChanged):
            return {
                "type": "artifact_changed",
                "ts": ts,
                "artifact_id": event.artifact_id,
                "status": event.status,
                "kind": event.kind,
                "uri": event.uri,
                "media_type": event.media_type,
                "version": event.version,
                "digest": event.digest,
                "size": event.size,
                "action_id": event.action_id,
                "summary": event.summary[:300],
            }
        if isinstance(event, UsageUpdated):
            return {
                "type": "usage_updated",
                "ts": ts,
                "usage": dict(event.usage),
            }
        if isinstance(event, ErrorClassified):
            return {
                "type": "error_classified",
                "ts": ts,
                "category": event.category,
                "code": event.code,
                "message": event.message[:500],
                "source": event.source,
                "retryable": event.retryable,
                "retry_after": event.retry_after,
                "side_effect_status": event.side_effect_status,
                "requires_user": event.requires_user,
                "recovery_options": list(event.recovery_options),
            }
        if isinstance(event, InterruptRequested):
            return {
                "type": "interrupt_requested",
                "ts": ts,
                "request_id": event.request_id,
                "scope": event.scope,
                "task_id": event.task_id,
                "action_id": event.action_id,
                "reason": event.reason[:300],
                "operator": event.operator,
                "force": event.force,
            }
        if isinstance(event, InterruptAcknowledged):
            return {
                "type": "interrupt_acknowledged",
                "ts": ts,
                "request_id": event.request_id,
                "scope": event.scope,
                "task_id": event.task_id,
                "action_id": event.action_id,
                "task_preserved": event.task_preserved,
            }
        if isinstance(event, ActionInterrupted):
            return {
                "type": "action_interrupted",
                "ts": ts,
                "action_id": event.action_id,
                "tool_call_id": event.tool_call_id,
                "reason": event.reason[:300],
                "request_id": event.request_id,
                "task_preserved": event.task_preserved,
            }
        if isinstance(event, HookTriggered):
            return {"type": "hook_triggered", "ts": ts,
                    "trigger": event.trigger, "matched": event.matched,
                    "blocked": event.blocked, "tool": event.tool_name,
                    "reason": event.reason,
                    "system_message": event.system_message}
        if isinstance(event, PermissionDenied):
            return {"type": "permission_denied", "ts": ts,
                    "name": event.tool_call.name, "reason": event.reason}
        if isinstance(event, UserSteered):
            return {"type": "user_steered", "ts": ts, "content": event.text[:200]}
        if isinstance(event, DirectiveApplied):
            return {
                "type": "directive_applied",
                "ts": ts,
                "directive_id": event.directive_id,
                "kind": event.kind,
                "status": event.status,
                "plan_revision_id": event.plan_revision_id,
                "requires_reapproval": event.requires_reapproval,
            }
        if isinstance(event, ShellJobStarted):
            return {"type": "shell_job_started", "ts": ts,
                    "job_id": event.job_id, "command": event.command,
                    "pid": event.pid, "cwd": event.cwd}
        if isinstance(event, ShellJobFinished):
            return {"type": "shell_job_finished", "ts": ts,
                    "job_id": event.job_id, "command": event.command,
                    "status": event.status, "exit_code": event.exit_code,
                    "preview": event.preview[:600]}
        if isinstance(event, SubagentSpawned):
            return {"type": "subagent_spawned", "ts": ts,
                    "agent_id": event.agent_id, "task": event.task[:200],
                    "definition": event.definition,
                    "delegation_id": event.delegation_id,
                    "parent_task_id": event.parent_task_id,
                    "parent_turn_id": event.parent_turn_id,
                    "parent_session_id": event.parent_session_id,
                    "relation_kind": event.relation_kind,
                    "responsibility_owner": event.responsibility_owner,
                    "contract_hash": event.contract_hash}
        if isinstance(event, SubagentFeedUpdated):
            return {"type": "subagent_feed", "ts": ts,
                    "agent_id": event.agent_id, "sequence": event.sequence,
                    "kind": event.kind, "text": event.text[:2_000],
                    "data": event.data}
        if isinstance(event, SubagentStateChanged):
            return {"type": "subagent_state", "ts": ts,
                    "agent_id": event.agent_id, "status": event.status,
                    "reason": event.reason[:300],
                    "delegation_id": event.delegation_id,
                    "responsibility_owner": event.responsibility_owner}
        if isinstance(event, SubagentFinished):
            return {"type": "subagent_finished", "ts": ts,
                    "agent_id": event.agent_id, "status": event.status,
                    "preview": event.preview,
                    "delegation_id": event.delegation_id,
                    "accepted": event.accepted,
                    "responsibility_owner": event.responsibility_owner}
        if isinstance(event, ContextAssembled):
            record = {
                "type": "context_assembled",
                "ts": ts,
                **event.snapshot.as_record(),
            }
            if event.ledger is not None:
                record["cache_ledger"] = dict(event.ledger)
            return record
        if isinstance(event, ContextManifestCreated):
            return {
                "type": "context_manifest",
                "ts": ts,
                "manifest": dict(event.manifest),
            }
        if isinstance(event, ContextDropped):
            return {
                "type": "context_dropped",
                "ts": ts,
                "items": list(event.items),
                "reason": event.reason,
            }
        if isinstance(event, MemoryLoaded):
            return {
                "type": "memory_loaded",
                "ts": ts,
                "entry_ids": list(event.entry_ids),
                "scope_counts": dict(event.scope_counts),
                "tokens": event.tokens,
                "source": event.source,
                "request_hash": event.request_hash,
                "principal_id": event.principal_id,
                "retrieval_ms": event.retrieval_ms,
                "status": event.status,
                "read_kind": event.read_kind,
                "result_count": event.result_count,
                "query_digest": event.query_digest,
                "query_chars": event.query_chars,
                "turn_id": event.turn_id,
                "step": event.step,
                "session_id": event.session_id,
                "run_id": event.run_id,
                "task_id": event.task_id,
                "agent_id": event.agent_id,
                "trace_id": event.trace_id,
                "span_id": event.span_id,
            }
        if isinstance(event, KnowledgeLoaded):
            return {
                "type": "knowledge_loaded",
                "ts": ts,
                "document_ids": list(event.document_ids),
                "chunk_ids": list(event.chunk_ids),
                "sources": list(event.sources),
                "scope_counts": dict(event.scope_counts),
                "tokens": event.tokens,
            }
        if isinstance(event, MemoryCandidateObserved):
            return {
                "type": "memory_candidate",
                "ts": ts,
                "candidate_id": event.candidate_id,
                "status": event.status,
                "trigger": event.trigger,
                "confidence": event.confidence,
                "conflict_count": event.conflict_count,
                "digest": event.digest,
                "source": event.source,
                "turn_id": event.turn_id,
                "step": event.step,
                "session_id": event.session_id,
                "run_id": event.run_id,
                "task_id": event.task_id,
                "agent_id": event.agent_id,
                "trace_id": event.trace_id,
                "span_id": event.span_id,
            }
        if isinstance(event, MemoryWritten):
            return {
                "type": "memory_written",
                "ts": ts,
                "memory_id": event.memory_id,
                "action": event.action,
                "scope": event.scope,
                "kind": event.kind,
                "tokens": event.tokens,
                "source": event.source,
                "candidate_id": event.candidate_id,
                "previous_memory_id": event.previous_memory_id,
                "reason": event.reason,
                "index_latency_ms": event.index_latency_ms,
                "confidence": event.confidence,
                "ttl_seconds": event.ttl_seconds,
                "valid_to": event.valid_to,
                "expires_at": event.expires_at,
                "memory_type": event.memory_type,
                "origin": event.origin,
                "stability_layer": event.stability_layer,
                "sensitivity": event.sensitivity,
                "turn_id": event.turn_id,
                "step": event.step,
                "session_id": event.session_id,
                "run_id": event.run_id,
                "task_id": event.task_id,
                "agent_id": event.agent_id,
                "trace_id": event.trace_id,
                "span_id": event.span_id,
            }
        if isinstance(event, MemoryGovernanceChanged):
            return {
                "type": "memory_governance_changed",
                "ts": ts,
                "memory_id": event.memory_id,
                "action": event.action,
                "scope": event.scope,
                "kind": event.kind,
                "previous_revision": event.previous_revision,
                "revision": event.revision,
                "tombstone_ids": list(event.tombstone_ids),
                "affected_ids": list(event.affected_ids),
                "reason": event.reason,
                "policy_version": event.policy_version,
                "operator": event.operator,
                "index_latency_ms": event.index_latency_ms,
                "source": event.source,
                "confidence": event.confidence,
                "ttl_seconds": event.ttl_seconds,
                "valid_to": event.valid_to,
                "expires_at": event.expires_at,
                "memory_type": event.memory_type,
                "origin": event.origin,
                "stability_layer": event.stability_layer,
                "sensitivity": event.sensitivity,
                "turn_id": event.turn_id,
                "step": event.step,
                "session_id": event.session_id,
                "run_id": event.run_id,
                "task_id": event.task_id,
                "agent_id": event.agent_id,
                "trace_id": event.trace_id,
                "span_id": event.span_id,
            }
        if isinstance(event, ContextMicrocompacted):
            return {
                "type": "context_microcompacted", "ts": ts,
                "trigger": event.trigger,
                "before_tokens": event.before_tokens,
                "after_tokens": event.after_tokens,
                "compacted_count": event.compacted_count,
                "preserved_count": event.preserved_count,
                "protected_count": event.protected_count,
                "summarized_count": event.summarized_count,
                "referenced_count": event.referenced_count,
            }
        if isinstance(event, ContextCompressed):
            return {
                "type": "context_compressed",
                "ts": ts,
                "before_tokens": event.before_tokens,
                "after_tokens": event.after_tokens,
                "strategy": event.strategy,
                "summary_source": event.summary_source,
                "generation": event.generation,
                "high_watermark_tokens": event.high_watermark_tokens,
                "low_watermark_tokens": event.low_watermark_tokens,
                "source_savings": dict(event.source_savings),
                "checkpoint_id": event.checkpoint_id,
            }
        if isinstance(event, CompactionRehydrated):
            return {
                "type": "compaction_rehydrated",
                "ts": ts,
                "trigger": event.trigger,
                "generation": event.generation,
                "report_digest": event.report_digest,
                "files": list(event.files),
                "skills": list(event.skills),
                "omitted_files": [
                    dict(item) for item in event.omitted_files
                ],
                "omitted_skills": [
                    dict(item) for item in event.omitted_skills
                ],
                "file_tokens": event.file_tokens,
                "skill_tokens": event.skill_tokens,
                "total_tokens": event.total_tokens,
            }
        if isinstance(event, CompactionValidated):
            return {
                "type": "compaction_validated",
                "ts": ts,
                "quality": dict(event.quality),
            }
        if isinstance(event, CompactCheckpointCreated):
            return {
                "type": "compact_checkpoint",
                "ts": ts,
                "checkpoint_id": event.checkpoint_id,
                "generation": event.generation,
                "before_tokens": event.before_tokens,
                "after_tokens": event.after_tokens,
                "summary_digest": event.summary_digest,
                "strategy": event.strategy,
                "trigger": event.trigger,
                "source_savings": dict(event.source_savings),
            }
        if isinstance(event, ContextCheckpointCreated):
            return {
                "type": "context_checkpoint",
                "ts": ts,
                "checkpoint_id": event.checkpoint_id,
                "session_id": event.session_id,
                "turn_id": event.turn_id,
                "phase": event.phase,
                "history_hash": event.history_hash,
                "file_count": event.file_count,
                "memory_count": event.memory_count,
                "compact_checkpoint_id": event.compact_checkpoint_id,
                "context_plan_hash": event.context_plan_hash,
            }
        if isinstance(event, PlanUpdated):
            record = {"type": "plan_updated", "ts": ts,
                      "items": list(event.items), "statuses": list(event.statuses),
                      "active_index": event.active_index,
                      "explanation": event.explanation}
            if event.plan_control:
                record["plan_control"] = dict(event.plan_control)
            if event.turn_id:
                record["turn_id"] = event.turn_id
            return record
        if isinstance(event, UserInputRequested):
            return {"type": "user_input_requested", "ts": ts,
                    "request_id": event.request_id, "prompt": event.prompt,
                    "options": list(event.options),
                    "allow_free_text": event.allow_free_text}
        if isinstance(event, UserInputResolved):
            return {"type": "user_input_resolved", "ts": ts,
                    "request_id": event.request_id, "answered": event.answered}
        if isinstance(event, RunFinished):
            record = {"type": "run_finished", "ts": ts}
            if event.turn_id:
                record["turn_id"] = event.turn_id
            return record
        if isinstance(event, RunFailed):
            record = {
                "type": "run_failed",
                "ts": ts,
                "reason": event.reason,
                "termination": event.termination,
                "detail": event.detail[:1_000],
                "unfinished": dict(event.unfinished),
            }
            if event.turn_id:
                record["turn_id"] = event.turn_id
            return record
        if isinstance(event, RunCancelled):
            record = {"type": "run_cancelled", "ts": ts, "reason": event.reason}
            if event.turn_id:
                record["turn_id"] = event.turn_id
            return record
        return None  # 其余事件（delta 等）不落盘，避免文件爆炸
    def _write(self, record: dict[str, Any]) -> None:
        record = dict(record)
        correlation = {
            "session_id": self._current_session_id,
            "task_id": self._current_task_id,
            "business_task_id": self._current_business_task_id,
            "runtime_execution_id": self._current_runtime_execution_id,
            "parent_task_id": self._current_parent_task_id,
            "call_id": self._current_call_id,
        }
        for name, value in correlation.items():
            if value and not record.get(name):
                record[name] = value
        try:
            self.event_log.append(
                record,
                event_type=str(record.get("type") or ""),
                session_id=str(
                    record.get("session_id")
                    or self._current_session_id
                    or ""
                ),
                turn_id=str(record.get("turn_id") or ""),
                task_id=str(record.get("task_id") or ""),
                parent_task_id=str(record.get("parent_task_id") or ""),
                call_id=str(record.get("call_id") or ""),
            )
        except (OSError, TypeError, ValueError):
            pass  # 持久化失败不阻断对话












