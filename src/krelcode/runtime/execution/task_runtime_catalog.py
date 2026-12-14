"""Catalog, checkpoint, and state-pointer projection for LocalTaskRuntime."""

# mypy: disable-error-code="attr-defined,no-any-return"

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import replace
from typing import Any, Mapping, cast

from krelcode.contracts.architecture import ResourceKind, ResourceRef
from krelcode.contracts.catalog import MetadataVisibility, PolicyRef
from krelcode.contracts.checkpoint import (
    CheckpointDecision,
    CheckpointMetricsSummary,
    CheckpointPolicy,
    CheckpointPruneResult,
    CheckpointRetentionPolicy,
    CheckpointTrigger,
    IncrementalCheckpointDecision,
)
from krelcode.contracts.checkpoint_derivation import (
    decide_incremental_checkpoint,
)
from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeTaskState,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StatePointer,
    StateScope,
)

from .task_state_store import state_to_mapping, task_to_mapping


class TaskCatalogMixin:
    """State-object and checkpoint projections owned by ``LocalTaskRuntime``."""

    last_checkpoint_decision: CheckpointDecision | None

    def register_task_state_object(
        self,
        state: RuntimeTaskState,
        *,
        kind: StateObjectKind | str = StateObjectKind.TASK_STATE,
        object_id: str = "",
    ) -> StateObjectManifest | None:
        catalog = self.state_object_catalog
        put = getattr(catalog, "put", None)
        if not callable(put):
            return None
        encoded = json.dumps(
            state_to_mapping(state),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        manifest = StateObjectManifest(
            object_id=object_id or f"{state.task_id}:state:{state.sequence}",
            object_kind=kind,
            scope=StateScope.TASK,
            tenant_id=(
                self._task_specs[state.task_id].identity.tenant_id
                if state.task_id in self._task_specs else ""),
            principal_id=(
                self._task_specs[state.task_id].identity.principal_id
                if state.task_id in self._task_specs else ""),
            task_id=state.task_id,
            owner=self.owner,
            source="task_runtime",
            source_system="task-runtime",
            version=str(state.sequence),
            generation=state.execution_epoch,
            digest=hashlib.sha256(encoded).hexdigest(),
            size_bytes=len(encoded),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="task:state",
            status=StateObjectStatus.ACTIVE,
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="task_state_store",
            resource_ref=ResourceRef(
                ref_id="",
                kind=ResourceKind.STATE,
                stable_id=object_id or f"{state.task_id}:state:{state.sequence}",
                version=str(state.sequence),
                task_id=state.task_id,
                storage_backend="task_state_store",
            ),
            metadata={"task_status": state.status.value},
        )
        return cast(StateObjectManifest, put(manifest))

    def _register_task_catalog_objects(
        self,
        state: RuntimeTaskState,
        task: RuntimeTask,
    ) -> None:
        catalog = self.state_object_catalog
        put = getattr(catalog, "put", None)
        if not callable(put):
            return
        grant = task.capability_grant
        metadata = grant.metadata if grant is not None else {}
        agent_id = str(
            metadata.get("agent_id", "")
            if isinstance(metadata, Mapping) else ""
        )
        tenant_id = str(getattr(grant, "tenant_id", "") or "")
        project_id = (
            task.attribution.project_id
            or str(task.metadata.get("project_id") or "")
        )
        encoded = json.dumps(
            state_to_mapping(state),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        task_manifest = StateObjectManifest(
            object_id=task.task_id,
            object_kind=StateObjectKind.TASK_STATE,
            scope=StateScope.TASK,
            tenant_id=tenant_id,
            principal_id=task.identity.principal_id,
            project_id=project_id,
            workspace_id=task.workspace_id,
            agent_id=agent_id,
            execution_id="",
            task_id=task.task_id,
            owner=task.creator,
            source="task_runtime",
            source_system="task-runtime",
            version=str(state.sequence),
            generation=state.execution_epoch,
            digest=digest,
            size_bytes=len(encoded),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="task:runtime",
            status=StateObjectStatus.ACTIVE,
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="task_state_store",
            policy_ref=PolicyRef(
                policy_id="task-runtime-default",
                visibility=MetadataVisibility.PRIVATE,
                retention="task",
            ),
            metadata={
                "task_status": state.status.value,
                "root_task_id": task.root_task_id,
            },
        )
        execution_id = f"execution:{task.task_id}:{state.execution_epoch}"
        execution = StateObjectManifest(
            object_id=execution_id,
            object_kind=StateObjectKind.EXECUTION,
            scope=StateScope.TASK,
            tenant_id=tenant_id,
            principal_id=task.identity.principal_id,
            project_id=project_id,
            workspace_id=task.workspace_id,
            agent_id=agent_id,
            execution_id=execution_id,
            task_id=task.task_id,
            owner=task.executor or task.creator,
            source="execution_runtime",
            source_system="task-runtime",
            version=str(state.execution_epoch),
            generation=max(1, state.execution_epoch),
            digest=digest,
            size_bytes=len(encoded),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="execution:task",
            status=StateObjectStatus.ACTIVE,
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="task_state_store",
            derived_from=(task.task_id,),
            policy_ref=PolicyRef(
                policy_id="execution-runtime-default",
                visibility=MetadataVisibility.PRIVATE,
                retention="task",
            ),
            metadata={"execution_epoch": state.execution_epoch},
        )
        put(task_manifest)
        put(execution)

    def register_checkpoint_object(
        self,
        checkpoint: RuntimeCheckpointRef,
        state: RuntimeTaskState,
    ) -> StateObjectManifest | None:
        catalog = self.state_object_catalog
        put = getattr(catalog, "put", None)
        if not callable(put):
            return None
        task = self._task_specs.get(state.task_id)
        return cast(StateObjectManifest, put(StateObjectManifest(
            object_id=checkpoint.checkpoint_id,
            object_kind=StateObjectKind.CHECKPOINT,
            scope=StateScope.TASK,
            tenant_id=task.identity.tenant_id if task is not None else "",
            principal_id=(
                task.identity.principal_id if task is not None else ""),
            task_id=state.task_id,
            owner=self.owner,
            source="context_checkpoint",
            source_system="context-checkpoint",
            version=checkpoint.kind,
            generation=state.execution_epoch,
            digest=checkpoint.digest,
            size_bytes=max(
                0,
                int(str(checkpoint.metadata.get("size_bytes") or 0)),
            ),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="checkpoint:task",
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="checkpoint_store",
            resource_ref=ResourceRef(
                ref_id="",
                kind=ResourceKind.CHECKPOINT,
                stable_id=checkpoint.checkpoint_id,
                version=checkpoint.kind,
                digest=checkpoint.digest,
                uri=f"checkpoint:{checkpoint.checkpoint_id}",
                task_id=state.task_id,
                storage_backend="checkpoint_store",
            ),
            metadata={
                "safe_to_resume": checkpoint.safe_to_resume,
                "state_snapshot_id": checkpoint.state_snapshot_id,
            },
        )))

    def request_checkpoint(
        self,
        task_id: str,
        trigger: CheckpointTrigger | str,
        *,
        reason: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> RuntimeCheckpointRef | None:
        state = self.inspect(task_id)
        store = self.recovery_bundle_store
        latest = None
        latest_for_task = getattr(store, "latest_for_task", None)
        if callable(latest_for_task):
            try:
                latest = latest_for_task(task_id)
            except Exception:
                latest = None
        policy = self.adaptive_checkpoint_policy(task_id)
        decision = policy.decide(
            trigger=trigger,
            now=time.time(),
            last_checkpoint_at=(
                latest.created_at if latest is not None else 0.0),
            last_checkpoint_event_sequence=(
                latest.event_cursor.sequence if latest is not None else 0),
            current_event_sequence=state.event_cursor.sequence,
        )
        self.last_checkpoint_decision = decision
        if not decision.should_checkpoint:
            return None
        pending = tuple(
            item.effect_id for item in state.side_effects
            if SideEffectStatus(item.status) in {
                SideEffectStatus.PENDING,
                SideEffectStatus.UNKNOWN,
                SideEffectStatus.COMPENSATION_FAILED,
            }
        )
        checkpoint = RuntimeCheckpointRef(
            checkpoint_id=f"runtime-{uuid.uuid4().hex[:16]}",
            kind="runtime",
            session_id="",
            turn_id=state.turn_id,
            task_id=task_id,
            digest="",
            safe_to_resume=not pending,
            state_snapshot_id=self.state_ref(task_id).state_id,
            environment_digest=state.environment_digest,
            pending_side_effects=pending,
            created_at=time.time(),
            metadata={
                "checkpoint_trigger": CheckpointTrigger(trigger).value,
                "checkpoint_reason": decision.reason,
                "checkpoint_decision": decision.to_dict(),
                **dict(metadata or {}),
            },
        )
        try:
            updated = self.record_checkpoint(task_id, checkpoint)
        except Exception as exc:
            self.last_checkpoint_error = (
                f"{type(exc).__name__}: {exc}")
            self._append_trace(
                task_id,
                "checkpoint_failed",
                {
                    "trigger": CheckpointTrigger(trigger).value,
                    "reason": self.last_checkpoint_error,
                },
            )
            return None
        self.last_checkpoint_error = ""
        return updated.checkpoint

    def checkpoint_metrics_summary(
        self,
        task_id: str,
    ) -> CheckpointMetricsSummary:
        summary = getattr(
            self.checkpoint_metrics_store, "summary", None)
        if callable(summary):
            return cast(
                CheckpointMetricsSummary,
                summary(task_id),
            )
        return CheckpointMetricsSummary(task_id=task_id)

    def adaptive_checkpoint_policy(
        self,
        task_id: str,
    ) -> CheckpointPolicy:
        summary = self.checkpoint_metrics_summary(task_id)
        if summary.sample_count < self.checkpoint_policy.incremental_min_samples:
            return self.checkpoint_policy
        pressure = max(
            summary.average_size_bytes / max(
                1, self.checkpoint_policy.incremental_size_threshold_bytes),
            summary.average_write_duration_ms / max(
                1.0, self.checkpoint_policy.incremental_write_threshold_ms),
            summary.average_restore_duration_ms / max(
                1.0,
                self.checkpoint_policy.incremental_restore_threshold_ms,
            ),
        )
        if pressure <= 1.0:
            return self.checkpoint_policy
        return replace(
            self.checkpoint_policy,
            minimum_interval_seconds=(
                self.checkpoint_policy.minimum_interval_seconds
                * min(8.0, pressure)
            ),
            maximum_event_interval=max(
                1,
                int(
                    self.checkpoint_policy.maximum_event_interval
                    * min(4.0, pressure)
                ),
            ),
        )

    def incremental_checkpoint_decision(
        self,
        task_id: str,
    ) -> IncrementalCheckpointDecision:
        return decide_incremental_checkpoint(
            self.checkpoint_metrics_summary(task_id),
            self.checkpoint_policy,
        )

    def prune_recovery_bundles(
        self,
        task_id: str,
        policy: CheckpointRetentionPolicy | None = None,
    ) -> CheckpointPruneResult:
        store = self.recovery_bundle_store
        prune = getattr(store, "prune", None)
        if not callable(prune):
            return CheckpointPruneResult(task_id=task_id)
        protected: list[str] = []
        list_for_task = getattr(store, "list_for_task", None)
        references_to = getattr(
            self.object_reference_registry, "references_to", None)
        if callable(list_for_task) and callable(references_to):
            for bundle in list_for_task(task_id):
                bundle_id = getattr(bundle, "bundle_id", "")
                if not bundle_id:
                    continue
                try:
                    refs = references_to(bundle_id, strong_only=True)
                except Exception:
                    refs = ()
                if refs:
                    protected.append(str(bundle_id))
        return cast(
            CheckpointPruneResult,
            prune(
                task_id,
                policy or self.checkpoint_policy.retention,
                protected_ids=tuple(protected),
            ),
        )

    def archive_task_state(self, task_id: str) -> object | None:
        manager = self.state_tier_manager
        archive = getattr(manager, "archive", None)
        load = getattr(self.partition_store, "load", None)
        if not callable(archive) or not callable(load):
            return None
        current = load(task_id)
        if current is None:
            return None
        task, state = current
        pointer = self._state_pointer(task_id)

        def switch_pointer(result: object) -> object | None:
            temperature = getattr(result, "temperature", "")
            temperature_value = getattr(
                temperature, "value", str(temperature))
            return self.update_state_pointer(
                task_id,
                metadata={
                    **(
                        dict(getattr(pointer, "metadata", {}) or {})
                        if pointer is not None else {}
                    ),
                    "storage_temperature": str(temperature_value),
                    "archive_path": str(
                        getattr(result, "archive_path", "") or ""),
                    "archive_digest": str(
                        getattr(result, "digest", "") or ""),
                },
            )

        def delete_hot() -> bool:
            if not state.status.terminal:
                return False
            delete = getattr(self.partition_store, "delete", None)
            if not callable(delete):
                return False
            deleted = bool(delete(
                task_id,
                expected_sequence=state.sequence,
            ))
            if deleted:
                self._states.pop(task_id, None)
                self._task_specs.pop(task_id, None)
                self._handles.pop(task_id, None)
            return deleted

        return cast(object | None, archive(
            task_id,
            terminal=state.status.terminal,
            updated_at=state.updated_at,
            state_payload={
                "task": task_to_mapping(task),
                "state": state_to_mapping(state),
            },
            pointer_payload=(
                pointer.to_dict()
                if hasattr(pointer, "to_dict") else {}),
            pointer_switch=switch_pointer,
            hot_delete=delete_hot,
        ))

    def load_archived_task_state(
        self,
        task_id: str,
    ) -> Mapping[str, object] | None:
        load = getattr(self.state_tier_manager, "load", None)
        return load(task_id) if callable(load) else None

    def update_state_pointer(
        self,
        task_id: str,
        **changes: object,
    ) -> StatePointer | None:
        store = self.state_pointer_store
        if store is None:
            return None
        state = self.inspect(task_id)
        task = self._task_specs.get(task_id)
        values = {
            "tenant_id": task.identity.tenant_id if task is not None else "",
            "principal_id": (
                task.identity.principal_id if task is not None else ""),
            "project_id": str(
                task.metadata.get("project_id")
                if task is not None else ""),
            "workspace_id": state.workspace_id,
            "workspace_generation": state.workspace_generation,
            "workspace_snapshot_id": state.workspace_snapshot_id,
            "artifact_refs": state.artifact_refs,
            "evidence_refs": state.evidence_refs,
            "worker_id": state.worker_id,
            "lease_id": (
                state.lease.lease_id if state.lease is not None else ""),
            "execution_epoch": state.execution_epoch,
            "fence_token": state.fence_token,
            "state_sequence": state.sequence,
            "event_cursor": state.event_cursor.sequence,
            "event_id": state.event_cursor.event_id,
            "event_digest": state.event_cursor.digest,
            "checkpoint_id": (
                state.checkpoint.checkpoint_id
                if state.checkpoint is not None else ""),
            "state_object_manifest_digest": hashlib.sha256(
                json.dumps(
                    state_to_mapping(state),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ).encode("utf-8")
            ).hexdigest(),
            "committed_at": time.time(),
            **changes,
        }
        get = getattr(store, "get", None)
        current = get(task_id) if callable(get) else None
        if current is None:
            commit = getattr(store, "commit", None)
            if not callable(commit):
                return None
            return cast(StatePointer, commit(StatePointer(
                pointer_id="",
                task_id=task_id,
                **cast(Any, values),
            )))
        update = getattr(store, "update", None)
        if not callable(update):
            return None
        return cast(StatePointer, update(task_id, **values))


__all__ = ["TaskCatalogMixin"]
