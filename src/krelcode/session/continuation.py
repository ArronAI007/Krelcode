"""Session continuation adapter for runtime checkpoint references."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, cast

from ..agent.context.context_checkpoint import (
    ContextCheckpoint,
    ContextCheckpointStore,
    restore_context_checkpoint,
)
from ..agent.context.context_plan import history_digest
from ..agent.context.context_checkpoint_ports import (
    CheckpointLoopPort,
    CompactStorePort,
    MemoryStorePort,
)
from ..contracts.runtime import (
    RuntimeCheckpointRef,
    RuntimeContinuationPort,
    RuntimeContinuationResult,
    RuntimeTaskRuntimePort,
    RuntimeTaskState,
)
from ..contracts.state import StateCheckpointBundle, StateCheckpointStorePort
from ..contracts.task_lifecycle import TaskContinuation
from ..contracts.trace import TraceLink
from ..contracts.directives import TaskDirective
from ..contracts.directives import DirectiveStatus
from ..contracts.plan import PlanControl, PlanNodeStatus
from ..core.messages import Message, SteeringInput
from ..agent.context.context_checkpoint_workspace import workspace_fingerprint
from ..agent.turn.steering_runtime import project_recovery_directives
from .restore import refresh_skill_system_prompt, restore_session
from .state_checkpoint import LocalStateCheckpointStore


class SessionContinuationError(RuntimeError):
    """A checkpoint could not be mapped to the live session state."""


class SessionContinuationAdapter(RuntimeContinuationPort):
    """Apply persisted context checkpoints to one live Harness session."""

    def __init__(
        self,
        loop: CheckpointLoopPort,
        *,
        context_checkpoints: Optional[ContextCheckpointStore] = None,
        compact_checkpoints: Optional[CompactStorePort] = None,
        memory_store: Optional[MemoryStorePort] = None,
        task_runtime: Optional[RuntimeTaskRuntimePort] = None,
        state_checkpoints: Optional[StateCheckpointStorePort] = None,
        active_resource_provider: Optional[
            Callable[[], Sequence[str]]
        ] = None,
    ) -> None:
        self.loop = loop
        services = loop.services
        self.context_checkpoints = (
            context_checkpoints or services.context.checkpoint)
        self.compact_checkpoints = (
            compact_checkpoints or services.context.compact_checkpoint)
        self.memory_store = memory_store or services.session.memory
        self.task_runtime = task_runtime
        self.active_resource_provider = active_resource_provider
        self.state_checkpoints = (
            state_checkpoints
            or LocalStateCheckpointStore(
                loop.tool_context.workspace_root,
                redactor=loop.services.core.redactor,
            )
        )

    def resume(
        self,
        checkpoint: RuntimeCheckpointRef,
        *,
        refresh_skills: bool = True,
        continuation: Optional[TaskContinuation] = None,
    ) -> RuntimeContinuationResult:
        restored_checkpoint = self._load(checkpoint)
        if restored_checkpoint is None:
            raise SessionContinuationError(
                f"找不到 continuation checkpoint: {checkpoint.checkpoint_id}")
        result = restore_context_checkpoint(
            self.loop,
            restored_checkpoint,
            compact_store=self.compact_checkpoints,
            memory_store=self.memory_store,
        )
        if refresh_skills:
            refresh_skill_system_prompt(self.loop)
        task_state = self._record_applied(checkpoint)
        restored_continuation = self._continuation(
            checkpoint, result, task_state)
        restored_continuation = self._merge_recovery_continuation(
            restored_continuation, continuation)
        self._apply_resume_trace_link(restored_continuation)
        self._restore_applied_directives(restored_continuation)
        self._requeue_pending_directives(restored_continuation)
        record_continuation = (
            getattr(self.task_runtime, "record_continuation", None)
            if self.task_runtime is not None else None
        )
        if checkpoint.task_id and callable(record_continuation):
            try:
                task_state = record_continuation(
                    checkpoint.task_id, restored_continuation)
            except KeyError:
                pass
        bundle = self._save_state_bundle(
            checkpoint, result, task_state, restored_continuation)
        return RuntimeContinuationResult(
            checkpoint_id=result.checkpoint_id,
            session_id=result.session_id,
            turn_id=result.turn_id,
            history_messages=len(self.loop.history),
            compact_checkpoint_id=result.compact_checkpoint_id,
            working_context_entries=result.working_context_entries,
            stale_files=result.integrity.stale,
            memory_ids=result.memory_ids,
            workspace_refresh_pending=result.workspace_refresh_pending,
            state=task_state,
            state_bundle_id=bundle.bundle_id if bundle is not None else "",
            continuation=restored_continuation,
        )

    def resume_session(
        self,
        path: Path,
        *,
        log: Callable[[str], None] = print,
    ) -> Optional[RuntimeContinuationResult]:
        """Restore a JSONL session through the same continuation boundary."""
        if not restore_session(self.loop, Path(path), log=log):
            return None
        restored = self.loop.last_context_restore
        if restored is not None:
            checkpoint = RuntimeCheckpointRef(
                checkpoint_id=restored.checkpoint_id,
                kind="context",
                session_id=restored.session_id,
                turn_id=restored.turn_id,
            )
            task_state = self._record_applied(checkpoint)
            continuation = project_recovery_directives(self._continuation(
                checkpoint, restored, task_state)
            )
            self._apply_resume_trace_link(continuation)
            self._restore_applied_directives(continuation)
            self._requeue_pending_directives(continuation)
            record_continuation = (
                getattr(self.task_runtime, "record_continuation", None)
                if self.task_runtime is not None else None
            )
            if checkpoint.task_id and callable(record_continuation):
                try:
                    task_state = record_continuation(
                        checkpoint.task_id, continuation)
                except KeyError:
                    pass
            bundle = self._save_state_bundle(
                checkpoint, restored, task_state, continuation)
            return RuntimeContinuationResult(
                checkpoint_id=restored.checkpoint_id,
                session_id=restored.session_id,
                turn_id=restored.turn_id,
                history_messages=restored.history_messages,
                compact_checkpoint_id=restored.compact_checkpoint_id,
                working_context_entries=restored.working_context_entries,
                stale_files=restored.integrity.stale,
                memory_ids=restored.memory_ids,
                workspace_refresh_pending=restored.workspace_refresh_pending,
                state=task_state,
                state_bundle_id=bundle.bundle_id if bundle is not None else "",
                continuation=continuation,
            )
        return RuntimeContinuationResult(
            checkpoint_id="",
            session_id=Path(path).stem,
            history_messages=len(self.loop.history),
            workspace_refresh_pending=bool(self.loop.pending_context_refresh),
        )

    def _load(
        self,
        checkpoint: RuntimeCheckpointRef,
    ) -> Optional[ContextCheckpoint]:
        if self.context_checkpoints is None:
            return None
        loaded = self.context_checkpoints.load(checkpoint.checkpoint_id)
        if loaded is not None:
            return loaded
        if checkpoint.path:
            candidate = Path(checkpoint.path)
            if candidate.is_file():
                identifier = candidate.stem
                return self.context_checkpoints.load(identifier)
        return None

    def _record_applied(
        self,
        checkpoint: RuntimeCheckpointRef,
    ) -> Optional[RuntimeTaskState]:
        if self.task_runtime is None or not checkpoint.task_id:
            return None
        try:
            return self.task_runtime.record_checkpoint(
                checkpoint.task_id, checkpoint)
        except KeyError:
            return None

    def _save_state_bundle(
        self,
        checkpoint: RuntimeCheckpointRef,
        result: object,
        task_state: Optional[RuntimeTaskState],
        continuation: Optional[TaskContinuation] = None,
    ) -> Optional[StateCheckpointBundle]:
        plan = self.loop.last_context_plan
        bundle_id = f"state-{checkpoint.checkpoint_id}"
        state_ref = None
        if self.task_runtime is not None and checkpoint.task_id:
            try:
                state_ref = self.task_runtime.state_ref(checkpoint.task_id)
            except KeyError:
                state_ref = None
        working_sequence = int(
            getattr(
                self.loop.working_context_store.snapshot(),
                "sequence",
                0,
            ) or 0
        )
        resolved_history_digest = history_digest(self.loop.history)
        event_sequence = 0
        event_digest = ""
        recorder = getattr(
            self.loop.services.session, "recorder", None)
        event_log = getattr(recorder, "event_log", None)
        if event_log is not None:
            event_sequence = int(
                getattr(event_log, "latest_sequence", 0) or 0)
            if event_sequence > 0:
                entries = event_log.read(
                    after_sequence=event_sequence - 1,
                    limit=1,
                )
                if entries:
                    event_digest = entries[-1].digest
        bundle = StateCheckpointBundle(
            bundle_id=bundle_id,
            session_id=str(getattr(result, "session_id", "") or ""),
            turn_id=str(getattr(result, "turn_id", "") or ""),
            task_id=checkpoint.task_id,
            context_checkpoint_id=checkpoint.checkpoint_id,
            compact_checkpoint_id=str(
                getattr(result, "compact_checkpoint_id", "") or ""),
            working_context_sequence=working_sequence,
            history_digest=resolved_history_digest,
            event_sequence=event_sequence,
            event_digest=event_digest,
            plan=(
                plan.as_dict()
                if plan is not None and hasattr(plan, "as_dict") else {}
            ),
            runtime_state=task_state,
            state_ref=state_ref,
            components={
                "context": {
                    "checkpoint_id": checkpoint.checkpoint_id,
                    "working_context_sequence": working_sequence,
                },
                "compact": {
                    "checkpoint_id": str(
                        getattr(result, "compact_checkpoint_id", "") or ""),
                },
                "history": {
                    "messages": int(
                        getattr(result, "history_messages", 0) or 0),
                    "digest": resolved_history_digest,
                },
                "event_log": {
                    "sequence": event_sequence,
                    "digest": event_digest,
                },
                "memory": {
                    "ids": list(
                        getattr(result, "memory_ids", ()) or ()),
                },
                "workspace": {
                    "stale_files": list(
                        getattr(result, "stale_files", ()) or ()),
                    "refresh_pending": bool(
                        getattr(
                            result,
                            "workspace_refresh_pending",
                            True,
                        )
                    ),
                },
                "runtime": {
                    "state_ref": (
                        {
                            "state_id": state_ref.state_id,
                            "sequence": state_ref.sequence,
                            "checkpoint_id": (
                                state_ref.checkpoint.checkpoint_id
                                if state_ref.checkpoint is not None else ""
                            ),
                        }
                        if state_ref is not None else None
                    ),
                },
                "agent_contract": (
                    self.loop.agent_contract.to_dict()
                    if self.loop.agent_contract is not None
                    else {}
                ),
                "continuation": (
                    continuation.to_dict()
                    if continuation is not None else {}
                ),
            },
        )
        commit = getattr(self.state_checkpoints, "commit", None)
        if callable(commit):
            try:
                return cast(StateCheckpointBundle, commit(bundle))
            except Exception:
                return None
        return bundle if self.state_checkpoints.save(bundle) else None

    def _continuation(
        self,
        checkpoint: RuntimeCheckpointRef,
        result: object | None,
        task_state: Optional[RuntimeTaskState],
    ) -> TaskContinuation:
        application = self.loop.application_request
        goal = str(application.goal if application is not None else "")
        acceptance_criteria = (
            application.acceptance.criteria
            if application is not None
            else self.loop.agent_contract.acceptance.criteria
            if self.loop.agent_contract is not None else ()
        )
        tool_context = self.loop.tool_context
        plan_control = tool_context.plan_control
        plan = (
            plan_control.as_dict()
            if plan_control is not None and hasattr(plan_control, "as_dict")
            else {}
        )

        snapshot = self.loop.working_context_store.snapshot()
        confirmed = tuple(
            entry.content
            for entry in snapshot.entries
            if entry.status == "active" and entry.content
        )
        failed = tuple(
            f"{entry.kind}:{entry.content}"
            for entry in snapshot.entries
            if entry.status in {"failed", "error", "blocked"}
        )
        blockers = tuple(
            entry.content for entry in snapshot.entries
            if entry.kind in {"error", "open_issue", "verification_gap"}
            or entry.status in {"failed", "blocked"}
        )
        artifacts = tuple(
            {
                "id": str(
                    entry.metadata.get("artifact_id") or entry.id),
                "kind": entry.kind,
                "source": entry.source,
            }
            for entry in snapshot.entries
            if entry.metadata.get("artifact_id")
        )
        directives = tuple(
            dict(cast(Mapping[str, object], entry.metadata["directive"]))
            for entry in snapshot.entries
            if entry.kind == "task_directive"
            and isinstance(entry.metadata.get("directive"), Mapping)
        )
        directive_records = {
            str(item.get("directive_id") or ""): dict(item)
            for item in directives
            if item.get("directive_id")
        }
        if self.task_runtime is not None:
            for event in self.task_runtime.read_events(
                    checkpoint.task_id, after_sequence=0, limit=10_000):
                raw_payload = event.get("payload")
                payload = (
                    raw_payload if isinstance(raw_payload, Mapping) else {})
                raw_directive = payload.get("directive")
                if isinstance(raw_directive, Mapping):
                    directive = TaskDirective.from_mapping(raw_directive)
                    directive_records[directive.directive_id] = (
                        directive.to_dict())
                raw_application = payload.get("application")
                if isinstance(raw_application, Mapping):
                    directive_id = str(
                        raw_application.get("directive_id") or "")
                    if directive_id in directive_records:
                        updated = dict(directive_records[directive_id])
                        updated["status"] = str(
                            raw_application.get("status") or "applied")
                        updated["application"] = dict(raw_application)
                        directive_records[directive_id] = updated
        waiting: tuple[str, ...] = ()
        active_resources: list[str] = []
        if task_state is not None and (
            task_state.wait_reason or task_state.wait_kind
        ):
            waiting = (
                f"{task_state.wait_kind}:{task_state.wait_reason}".rstrip(":"),
            )
            active_resources.append(
                f"wait:{task_state.wait_kind}:{task_state.wait_reason}")
        if task_state is not None:
            active_resources.extend(
                f"side-effect:{item.effect_id}:"
                f"{getattr(item.status, 'value', item.status)}"
                for item in task_state.side_effects
                if getattr(item.status, "value", item.status)
                in {"pending", "unknown"}
            )
        if self.active_resource_provider is not None:
            active_resources.extend(
                str(item) for item in self.active_resource_provider()
                if str(item).strip()
            )
        budget = None
        ledger = self.loop.budget_ledger
        if ledger is not None and hasattr(ledger, "remaining_task_budget"):
            budget = ledger.remaining_task_budget()
        if budget is None and application is not None:
            budget = application.budget
        permission_mode = tool_context.runtime.permission_mode.value
        workspace = workspace_fingerprint(
            self.loop.tool_context.workspace_root).as_dict()
        prompt_plan = self.loop.last_prompt_plan
        instruction_ids = tuple(
            fragment.id for fragment in (
                prompt_plan.fragments if prompt_plan is not None else ())
            if fragment.metadata.get("instruction")
        )
        context_plan = self.loop.last_context_plan
        memory_refs = tuple(
            item.source_id
            for item in (
                context_plan.source_records
                if context_plan is not None else ())
            if item.source_type == "memory"
        )
        knowledge_refs = tuple(
            item.source_id
            for item in (
                context_plan.source_records
                if context_plan is not None else ())
            if item.source_type == "knowledge"
        )
        next_steps = _plan_next_steps(plan)
        manager = self.loop.context_manager
        if not next_steps and manager is not None:
            next_steps = tuple(
                item for item in manager.last_summary.next_steps
                if item
            ) if manager.last_summary is not None else ()
        stored = self._stored_continuation(checkpoint.task_id)
        plan_revision = plan.get("revision")
        plan_revision_id = (
            str(plan_revision.get("revision_id") or "")
            if isinstance(plan_revision, Mapping) else "")
        environment = tool_context.environment
        environment_digest = (
            environment.digest if environment is not None else "")
        resolution = self.loop.prompt_profile_resolution
        registry = self.loop.services.core.registry
        fingerprint_fn = getattr(registry, "fingerprints", None)
        catalog_digest_fn = getattr(registry, "catalog_digest", None)
        tool_fingerprints = (
            dict(fingerprint_fn())
            if callable(fingerprint_fn) else {})
        tool_catalog_digest = (
            str(catalog_digest_fn())
            if callable(catalog_digest_fn)
            else hashlib.sha256(json.dumps(
                tuple(sorted(
                    str(item) for item in registry.names())),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
        )
        contract_hash = str(
            self.loop.agent_contract.contract_hash
            if self.loop.agent_contract is not None else "")
        trace = getattr(self.loop, "observability_trace_context", None)
        return TaskContinuation(
            objective=goal or stored.objective,
            acceptance_criteria=(
                acceptance_criteria or stored.acceptance_criteria),
            plan=plan or dict(stored.plan),
            confirmed_facts=confirmed or stored.confirmed_facts,
            blockers=blockers or stored.blockers,
            failed_attempts=failed or stored.failed_attempts,
            artifacts=artifacts or stored.artifacts,
            memory_refs=memory_refs or stored.memory_refs,
            knowledge_refs=knowledge_refs or stored.knowledge_refs,
            active_resources=(
                tuple(active_resources) or stored.active_resources),
            next_step_brief=(
                next_steps[0] if next_steps else stored.next_step_brief),
            waiting_items=waiting or stored.waiting_items,
            remaining_budget=budget or stored.remaining_budget,
            permission_mode=permission_mode or stored.permission_mode,
            workspace_version=workspace or dict(stored.workspace_version),
            recovery_checkpoint_id=checkpoint.checkpoint_id,
            instruction_ids=instruction_ids or stored.instruction_ids,
            directives=tuple(directive_records.values()) or stored.directives,
            metadata={
                "session_id": str(
                    getattr(result, "session_id", "") or ""),
                "turn_id": str(getattr(result, "turn_id", "") or ""),
                "plan_revision_id": plan_revision_id,
                "plan_approval": str(plan.get("approval") or ""),
                "environment_digest": environment_digest,
                "harness_release_id": str(
                    resolution.release_id if resolution is not None else ""),
                "harness_release_hash": str(
                    resolution.release_hash if resolution is not None else ""),
                "agent_contract_hash": contract_hash,
                "tool_catalog_digest": tool_catalog_digest,
                "tool_catalog_fingerprint_version": 2,
                "tool_fingerprints": tool_fingerprints,
                "trace_id": str(
                    getattr(trace, "trace_id", "") or ""),
                "span_id": str(
                    getattr(trace, "span_id", "") or ""),
                "traceparent": str(
                    getattr(trace, "traceparent", "") or ""),
                "trace_state": dict(
                    getattr(trace, "trace_state", {}) or {}),
            },
        )

    def _apply_resume_trace_link(
        self,
        continuation: TaskContinuation,
    ) -> None:
        trace_id = str(continuation.metadata.get("trace_id") or "")
        span_id = str(continuation.metadata.get("span_id") or "")
        if not trace_id or not span_id:
            traceparent = str(
                continuation.metadata.get("traceparent") or "")
            if traceparent:
                parts = traceparent.split("-")
                if len(parts) == 4:
                    trace_id = parts[1]
                    span_id = parts[2]
        if not trace_id or not span_id:
            return
        try:
            link = TraceLink(
                trace_id=trace_id,
                span_id=span_id,
                relation="resumed_from",
                attributes={
                    "session_id": str(
                        continuation.metadata.get("session_id") or ""),
                    "turn_id": str(
                        continuation.metadata.get("turn_id") or ""),
                    "checkpoint_id": continuation.recovery_checkpoint_id,
                },
            )
        except ValueError:
            return
        existing = tuple(
            getattr(self.loop, "pending_trace_links", ()) or ())
        if link.to_dict() not in [
            item.to_dict() if isinstance(item, TraceLink)
            else dict(item)
            for item in existing
            if isinstance(item, (TraceLink, Mapping))
        ]:
            setattr(
                self.loop,
                "pending_trace_links",
                (*existing, link.to_dict()),
            )

    def capture_current(
        self,
        *,
        task_id: str,
        checkpoint_id: str = "",
    ) -> TaskContinuation:
        """Capture the semantic continuation without restoring a checkpoint."""
        return self._continuation(
            RuntimeCheckpointRef(
                checkpoint_id=checkpoint_id,
                kind="context",
                task_id=task_id,
            ),
            None,
            (
                self.task_runtime.inspect(task_id)
                if self.task_runtime is not None and task_id
                else None
            ),
        )

    def _stored_continuation(self, task_id: str) -> TaskContinuation:
        if not task_id:
            return TaskContinuation(objective="")
        latest = None
        latest_for_task = getattr(
            self.state_checkpoints, "latest_for_task", None)
        if callable(latest_for_task):
            latest = latest_for_task(task_id)
        if latest is not None and latest.runtime_state is not None:
            return latest.runtime_state.continuation or TaskContinuation(
                objective="")
        return TaskContinuation(objective="")

    def _merge_recovery_continuation(
        self,
        restored: TaskContinuation,
        projected: Optional[TaskContinuation],
    ) -> TaskContinuation:
        if projected is None:
            return restored
        return replace(
            restored,
            plan=dict(projected.plan) or dict(restored.plan),
            directives=(
                tuple(projected.directives)
                or tuple(restored.directives)),
            metadata={
                **dict(restored.metadata),
                **dict(projected.metadata),
            },
        )

    def _restore_applied_directives(
        self,
        continuation: TaskContinuation,
    ) -> None:
        store = cast(Any, self.loop.working_context_store)
        snapshot = store.snapshot()
        existing_ids = {
            _directive_id_from_metadata(entry.metadata)
            for entry in snapshot.entries
            if entry.kind == "task_directive"
        }
        history_text = "\n".join(
            str(message.content or "")
            for message in self.loop.history[-40:]
            if message.role == "user"
        )
        for raw in continuation.directives:
            directive = TaskDirective.from_mapping(raw)
            if directive.status is not DirectiveStatus.APPLIED:
                continue
            if directive.directive_id not in existing_ids:
                store.upsert(
                    "task_directive",
                    directive.text,
                    id=directive.directive_id,
                    source="recovery",
                    status="active",
                    metadata={"directive": directive.to_dict()},
                )
            if directive.text not in history_text:
                self.loop.history.append(Message.user(
                    f"[恢复的任务指令] {directive.text}",
                    images=list(directive.images) or None,
                ))
                history_text += "\n" + directive.text
        projected_ids = continuation.metadata.get(
            "recovery_projected_directive_ids")
        if not projected_ids or not continuation.plan:
            return
        control = PlanControl.from_mapping(continuation.plan)
        self.loop.tool_context = replace(
            self.loop.tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )
        store.record_plan(
            tuple(node.objective for node in control.nodes),
            tuple(PlanNodeStatus(node.status).value for node in control.nodes),
            active_index=-1,
            explanation="recovery:projected_steering",
        )

    def _requeue_pending_directives(
        self,
        continuation: TaskContinuation,
    ) -> None:
        queue = self.loop.steering_queue
        for raw in continuation.directives:
            directive = TaskDirective.from_mapping(raw)
            if directive.status is not DirectiveStatus.PENDING:
                continue
            queue.put_nowait(SteeringInput(
                directive.text,
                directive.images,
                directive=directive,
            ))


def _plan_next_steps(plan: Mapping[str, object]) -> tuple[str, ...]:
    nodes = plan.get("nodes")
    if not isinstance(nodes, (list, tuple)):
        return ()
    steps: list[str] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        status = str(node.get("status") or "")
        objective = str(node.get("objective") or "").strip()
        if objective and status in {
            "pending", "waiting", "in_progress", "blocked", "failed",
        }:
            steps.append(objective)
    return tuple(steps[:12])


def _directive_id_from_metadata(metadata: Mapping[str, object]) -> str:
    raw = metadata.get("directive")
    if not isinstance(raw, Mapping):
        return ""
    return str(raw.get("directive_id") or "")


__all__ = ["SessionContinuationAdapter", "SessionContinuationError"]
