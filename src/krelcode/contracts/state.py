"""Unified, transactionally committable task/session state snapshots.

``StateCheckpointBundle`` remains the compatibility DTO name, but it now carries
the actual semantic state components that belong to one recoverable point.
Large external payloads may still be represented by opaque references inside a
component, however the commit boundary itself is no longer just a collection of
independent references.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol

from krelcode.contracts.runtime_state import RuntimeLease, RuntimeTaskStatus
from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeStateRef,
    RuntimeTaskState,
)
from .gateway_routing_policy import RoutingTaskState
from .architecture import ExecutionTopology, RuntimeResponsibilityManifest
from .isolation import TaskCapabilityGrant
from .task_lifecycle import TaskCancelMode, TaskContinuation, TaskEventCursor, TaskRecoveryCheck, TaskRecoveryDecision, TaskResultLocation
from krelcode.contracts.task_lifecycle import TaskErrorInfo
from krelcode.contracts.side_effects import TaskSideEffectRecord


class StateSnapshotStatus(str, Enum):
    DRAFT = "draft"
    STAGED = "staged"
    COMMITTED = "committed"


@dataclass(frozen=True)
class StateCheckpointBundle:
    """One coherent, committable state snapshot.

    ``components`` is the authoritative semantic state.  The legacy fields are
    retained as projections for older readers and as a migration fallback.
    """

    bundle_id: str
    session_id: str = ""
    turn_id: str = ""
    task_id: str = ""
    context_checkpoint_id: str = ""
    compact_checkpoint_id: str = ""
    working_context_sequence: int = 0
    history_digest: str = ""
    plan: Mapping[str, object] = field(default_factory=dict)
    todos: Mapping[str, object] = field(default_factory=dict)
    runtime_state: Optional[RuntimeTaskState] = None
    state_ref: Optional[RuntimeStateRef] = None
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)
    event_sequence: int = 0
    event_digest: str = ""
    components: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    component_digests: Mapping[str, str] = field(default_factory=dict)
    transaction_id: str = ""
    snapshot_digest: str = ""
    status: StateSnapshotStatus | str = StateSnapshotStatus.DRAFT
    sequence: int = 0
    parent_snapshot_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "bundle_id", str(self.bundle_id or "").strip())
        if not self.bundle_id:
            raise ValueError("state bundle_id 不能为空")
        object.__setattr__(
            self, "session_id", str(self.session_id or "").strip())
        object.__setattr__(self, "turn_id", str(self.turn_id or "").strip())
        object.__setattr__(self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(
            self,
            "context_checkpoint_id",
            str(self.context_checkpoint_id or "").strip(),
        )
        object.__setattr__(
            self,
            "compact_checkpoint_id",
            str(self.compact_checkpoint_id or "").strip(),
        )
        object.__setattr__(
            self,
            "working_context_sequence",
            max(0, int(self.working_context_sequence)),
        )
        object.__setattr__(
            self, "history_digest", str(self.history_digest or "").strip())
        object.__setattr__(
            self, "event_sequence", max(0, int(self.event_sequence)))
        object.__setattr__(
            self, "event_digest", str(self.event_digest or "").strip())
        object.__setattr__(self, "plan", MappingProxyType(dict(self.plan)))
        object.__setattr__(self, "todos", MappingProxyType(dict(self.todos)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self,
            "components",
            MappingProxyType({
                str(name): MappingProxyType(dict(data))
                for name, data in self.components.items()
                if str(name).strip() and isinstance(data, Mapping)
            }),
        )
        object.__setattr__(
            self,
            "status",
            StateSnapshotStatus(self.status),
        )
        object.__setattr__(self, "sequence", max(0, int(self.sequence)))
        object.__setattr__(
            self,
            "transaction_id",
            str(self.transaction_id or "").strip(),
        )
        object.__setattr__(
            self,
            "parent_snapshot_id",
            str(self.parent_snapshot_id or "").strip(),
        )
        effective = self.effective_components()
        computed_digests = {
            name: component_digest(data)
            for name, data in effective.items()
        }
        supplied_digests = {
            str(name): str(digest)
            for name, digest in self.component_digests.items()
        }
        for name, digest in supplied_digests.items():
            if name not in computed_digests:
                raise ValueError(
                    f"component_digests 包含未知组件: {name}")
            if digest and digest != computed_digests[name]:
                raise ValueError(
                    f"状态组件摘要不匹配: {name}")
        object.__setattr__(
            self,
            "component_digests",
            MappingProxyType(computed_digests),
        )
        computed_snapshot_digest = self._compute_snapshot_digest(effective)
        if self.snapshot_digest and (
            self.snapshot_digest != computed_snapshot_digest
        ):
            raise ValueError("state snapshot_digest 不匹配")
        object.__setattr__(
            self,
            "snapshot_digest",
            computed_snapshot_digest,
        )

    def effective_components(self) -> dict[str, dict[str, object]]:
        """Return explicit components plus legacy-field projections."""
        projected: dict[str, dict[str, object]] = {
            "legacy": {
                "plan": dict(self.plan),
                "todos": dict(self.todos),
                "runtime_state": (
                    _task_state_to_dict(self.runtime_state)
                    if self.runtime_state is not None else None
                ),
                "state_ref": (
                    _state_ref_to_dict(self.state_ref)
                    if self.state_ref is not None else None
                ),
            },
            "refs": {
                "context_checkpoint_id": self.context_checkpoint_id,
                "compact_checkpoint_id": self.compact_checkpoint_id,
                "working_context_sequence": self.working_context_sequence,
                "history_digest": self.history_digest,
                "event_sequence": self.event_sequence,
                "event_digest": self.event_digest,
            },
        }
        for name, data in self.components.items():
            projected[name] = dict(data)
        return projected

    def with_commit(
        self,
        *,
        transaction_id: str,
        sequence: int,
        parent_snapshot_id: str = "",
    ) -> "StateCheckpointBundle":
        return StateCheckpointBundle(
            bundle_id=self.bundle_id,
            session_id=self.session_id,
            turn_id=self.turn_id,
            task_id=self.task_id,
            context_checkpoint_id=self.context_checkpoint_id,
            compact_checkpoint_id=self.compact_checkpoint_id,
            working_context_sequence=self.working_context_sequence,
            history_digest=self.history_digest,
            event_sequence=self.event_sequence,
            event_digest=self.event_digest,
            plan=self.plan,
            todos=self.todos,
            runtime_state=self.runtime_state,
            state_ref=self.state_ref,
            created_at=self.created_at,
            metadata=self.metadata,
            components=self.components,
            component_digests=self.component_digests,
            transaction_id=transaction_id,
            snapshot_digest=self.snapshot_digest,
            status=StateSnapshotStatus.COMMITTED,
            sequence=sequence,
            parent_snapshot_id=parent_snapshot_id,
        )

    def _compute_snapshot_digest(
        self,
        components: Mapping[str, Mapping[str, object]],
    ) -> str:
        payload = {
            "bundle_id": self.bundle_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "task_id": self.task_id,
            "created_at": self.created_at,
            "components": components,
        }
        return canonical_digest(payload)

    def as_dict(self) -> dict[str, object]:
        return {
            "bundle_id": self.bundle_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "task_id": self.task_id,
            "context_checkpoint_id": self.context_checkpoint_id,
            "compact_checkpoint_id": self.compact_checkpoint_id,
            "working_context_sequence": self.working_context_sequence,
            "history_digest": self.history_digest,
            "event_sequence": self.event_sequence,
            "event_digest": self.event_digest,
            "plan": dict(self.plan),
            "todos": dict(self.todos),
            "runtime_state": (
                _task_state_to_dict(self.runtime_state)
                if self.runtime_state is not None else None
            ),
            "state_ref": (
                _state_ref_to_dict(self.state_ref)
                if self.state_ref is not None else None
            ),
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
            "components": {
                name: dict(data)
                for name, data in self.components.items()
            },
            "component_digests": dict(self.component_digests),
            "transaction_id": self.transaction_id,
            "snapshot_digest": self.snapshot_digest,
            "status": StateSnapshotStatus(self.status).value,
            "sequence": self.sequence,
            "parent_snapshot_id": self.parent_snapshot_id,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "StateCheckpointBundle":
        components_raw = raw.get("components")
        components: dict[str, Mapping[str, object]] = {}
        if isinstance(components_raw, Mapping):
            for name, value in components_raw.items():
                if isinstance(value, Mapping):
                    components[str(name)] = dict(value)
        digests_raw = raw.get("component_digests")
        digests = {
            str(name): str(digest)
            for name, digest in (
                digests_raw.items()
                if isinstance(digests_raw, Mapping) else ()
            )
        }
        return cls(
            bundle_id=str(raw.get("bundle_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            turn_id=str(raw.get("turn_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            context_checkpoint_id=str(
                raw.get("context_checkpoint_id") or ""),
            compact_checkpoint_id=str(
                raw.get("compact_checkpoint_id") or ""),
            working_context_sequence=_int_value(
                raw.get("working_context_sequence"), 0),
            history_digest=str(raw.get("history_digest") or ""),
            event_sequence=_int_value(raw.get("event_sequence"), 0),
            event_digest=str(raw.get("event_digest") or ""),
            plan=_mapping(raw.get("plan")),
            todos=_mapping(raw.get("todos")),
            runtime_state=_task_state_from_mapping(
                raw.get("runtime_state")),
            state_ref=_state_ref_from_mapping(raw.get("state_ref")),
            created_at=_float_value(raw.get("created_at"), 0.0),
            metadata=_mapping(raw.get("metadata")),
            components=components,
            component_digests=digests,
            transaction_id=str(raw.get("transaction_id") or ""),
            snapshot_digest=str(raw.get("snapshot_digest") or ""),
            status=str(
                raw.get("status") or StateSnapshotStatus.DRAFT.value),
            sequence=_int_value(raw.get("sequence"), 0),
            parent_snapshot_id=str(raw.get("parent_snapshot_id") or ""),
        )


def component_digest(component: Mapping[str, object]) -> str:
    return canonical_digest(dict(component))


def canonical_digest(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _checkpoint_to_dict(checkpoint: RuntimeCheckpointRef) -> dict[str, object]:
    return {
        "checkpoint_id": checkpoint.checkpoint_id,
        "kind": checkpoint.kind,
        "session_id": checkpoint.session_id,
        "turn_id": checkpoint.turn_id,
        "task_id": checkpoint.task_id,
        "digest": checkpoint.digest,
        "path": checkpoint.path,
        "safe_to_resume": checkpoint.safe_to_resume,
        "state_snapshot_id": checkpoint.state_snapshot_id,
        "idempotency_key": checkpoint.idempotency_key,
        "environment_digest": checkpoint.environment_digest,
        "pending_side_effects": list(checkpoint.pending_side_effects),
        "created_at": checkpoint.created_at,
        "metadata": dict(checkpoint.metadata),
    }


def _task_state_to_dict(state: RuntimeTaskState) -> dict[str, object]:
    lease = state.lease
    return {
        "task_id": state.task_id,
        "business_task_id": state.business_task_id,
        "runtime_execution_id": state.runtime_execution_id,
        "attribution_status": str(
            getattr(state.attribution_status, "value", ""))
        or str(state.attribution_status),
        "turn_id": state.turn_id,
        "status": state.status.value,
        "lease": (
            {
                "lease_id": lease.lease_id,
                "task_id": lease.task_id,
                "owner": lease.owner,
                "acquired_at": lease.acquired_at,
                "expires_at": lease.expires_at,
                "workspace_id": lease.workspace_id,
                "execution_epoch": lease.execution_epoch,
                "fence_token": lease.fence_token,
                "heartbeat_at": lease.heartbeat_at,
            }
            if isinstance(lease, RuntimeLease) else None
        ),
        "checkpoint": (
            _checkpoint_to_dict(state.checkpoint)
            if state.checkpoint is not None else None
        ),
        "sequence": state.sequence,
        "error": state.error,
        "attempts": state.attempts,
        "deadline_at": state.deadline_at,
        "started_at": state.started_at,
        "paused_at": state.paused_at,
        "resume_from_checkpoint_id": state.resume_from_checkpoint_id,
        "updated_at": state.updated_at,
        "wait_reason": state.wait_reason,
        "wait_kind": state.wait_kind,
        "resume_token": state.resume_token,
        "waiting_since": state.waiting_since,
        "resumed_at": state.resumed_at,
        "parent_task_id": state.parent_task_id,
        "root_task_id": state.root_task_id,
        "creator": state.creator,
        "executor": state.executor,
        "event_cursor": state.event_cursor.to_dict(),
        "result": state.result.to_dict() if state.result is not None else None,
        "error_info": (
            state.error_info.to_dict()
            if state.error_info is not None else None),
        "continuation": (
            state.continuation.to_dict()
            if state.continuation is not None else None),
        "side_effects": [item.to_dict() for item in state.side_effects],
        "cancel_mode": TaskCancelMode(state.cancel_mode).value,
        "cancel_requested": state.cancel_requested,
        "recovery_decision": (
            state.recovery_decision.to_dict()
            if state.recovery_decision is not None else None),
        "environment_digest": state.environment_digest,
        "workspace_id": state.workspace_id,
        "execution_epoch": state.execution_epoch,
        "fence_token": state.fence_token,
        "worker_id": state.worker_id,
        "heartbeat_at": state.heartbeat_at,
        "environment_template_id": state.environment_template_id,
        "environment_template_version": state.environment_template_version,
        "environment_template_digest": state.environment_template_digest,
        "dependency_lock_digest": state.dependency_lock_digest,
        "base_snapshot_id": state.base_snapshot_id,
        "reset_generation": state.reset_generation,
        "responsibility_manifest": (
            state.responsibility_manifest.to_dict()
            if state.responsibility_manifest is not None else None),
        "execution_topology": (
            state.execution_topology.to_dict()
            if state.execution_topology is not None else None),
        "capability_grant": (
            state.capability_grant.to_dict()
            if state.capability_grant is not None else None),
        "routing_state": state.routing_state.to_dict(),
    }


def _state_ref_to_dict(state_ref: RuntimeStateRef) -> dict[str, object]:
    return {
        "state_id": state_ref.state_id,
        "task_id": state_ref.task_id,
        "turn_id": state_ref.turn_id,
        "sequence": state_ref.sequence,
        "updated_at": state_ref.updated_at,
        "workspace_id": state_ref.workspace_id,
        "execution_epoch": state_ref.execution_epoch,
        "fence_token": state_ref.fence_token,
        "environment_template_id": state_ref.environment_template_id,
        "environment_template_version": state_ref.environment_template_version,
        "environment_template_digest": state_ref.environment_template_digest,
        "dependency_lock_digest": state_ref.dependency_lock_digest,
        "base_snapshot_id": state_ref.base_snapshot_id,
        "reset_generation": state_ref.reset_generation,
        "checkpoint": (
            _checkpoint_to_dict(state_ref.checkpoint)
            if state_ref.checkpoint is not None else None
        ),
    }


def _mapping(raw: object) -> dict[str, object]:
    return dict(raw) if isinstance(raw, Mapping) else {}


def _optional_float(value: object) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _int_value(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float_value(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _task_state_from_mapping(raw: object) -> Optional[RuntimeTaskState]:
    if not isinstance(raw, Mapping):
        return None
    side_effects_raw = raw.get("side_effects")
    routing_state_raw = raw.get("routing_state")
    lease = None
    lease_raw = raw.get("lease")
    if isinstance(lease_raw, Mapping):
        lease = RuntimeLease(
            lease_id=str(lease_raw.get("lease_id") or ""),
            task_id=str(lease_raw.get("task_id") or ""),
            owner=str(lease_raw.get("owner") or ""),
            acquired_at=_float_value(lease_raw.get("acquired_at"), 0.0),
            expires_at=_float_value(lease_raw.get("expires_at"), 0.0),
            workspace_id=str(lease_raw.get("workspace_id") or ""),
            execution_epoch=_int_value(
                lease_raw.get("execution_epoch"), 0),
            fence_token=str(lease_raw.get("fence_token") or ""),
            heartbeat_at=_float_value(
                lease_raw.get("heartbeat_at"), 0.0),
        )
    return RuntimeTaskState(
        task_id=str(raw.get("task_id") or ""),
        turn_id=str(raw.get("turn_id") or ""),
        status=RuntimeTaskStatus(str(raw.get("status") or "interrupted")),
        business_task_id=str(raw.get("business_task_id") or ""),
        runtime_execution_id=str(raw.get("runtime_execution_id") or ""),
        attribution_status=str(
            raw.get("attribution_status") or "unattributed"),
        lease=lease,
        checkpoint=_checkpoint_from_mapping(raw.get("checkpoint")),
        sequence=_int_value(raw.get("sequence"), 0),
        error=str(raw.get("error") or ""),
        attempts=_int_value(raw.get("attempts"), 0),
        deadline_at=_optional_float(raw.get("deadline_at")),
        started_at=_optional_float(raw.get("started_at")),
        paused_at=_optional_float(raw.get("paused_at")),
        resume_from_checkpoint_id=str(
            raw.get("resume_from_checkpoint_id") or ""),
        updated_at=_float_value(raw.get("updated_at"), 0.0),
        wait_reason=str(raw.get("wait_reason") or ""),
        wait_kind=str(raw.get("wait_kind") or ""),
        resume_token=str(raw.get("resume_token") or ""),
        waiting_since=_optional_float(raw.get("waiting_since")),
        resumed_at=_optional_float(raw.get("resumed_at")),
        parent_task_id=str(raw.get("parent_task_id") or ""),
        root_task_id=str(raw.get("root_task_id") or ""),
        creator=str(raw.get("creator") or ""),
        executor=str(raw.get("executor") or ""),
        event_cursor=TaskEventCursor.from_mapping(raw.get("event_cursor")),
        result=(
            TaskResultLocation.from_mapping(raw.get("result"))
            if isinstance(raw.get("result"), Mapping) else None
        ),
        error_info=(
            TaskErrorInfo.from_mapping(raw.get("error_info"))
            if isinstance(raw.get("error_info"), Mapping) else None
        ),
        continuation=(
            TaskContinuation.from_mapping(raw.get("continuation"))
            if isinstance(raw.get("continuation"), Mapping) else None
        ),
        side_effects=tuple(
            TaskSideEffectRecord.from_mapping(item)
            for item in (
                side_effects_raw
                if isinstance(side_effects_raw, list) else ()
            )
            if isinstance(item, Mapping)
        ),
        cancel_mode=str(raw.get("cancel_mode") or "cooperative"),
        cancel_requested=bool(raw.get("cancel_requested", False)),
        recovery_decision=_recovery_decision_from_mapping(
            raw.get("recovery_decision")),
        environment_digest=str(raw.get("environment_digest") or ""),
        workspace_id=str(raw.get("workspace_id") or ""),
        execution_epoch=_int_value(raw.get("execution_epoch"), 0),
        fence_token=str(raw.get("fence_token") or ""),
        worker_id=str(raw.get("worker_id") or ""),
        heartbeat_at=_float_value(raw.get("heartbeat_at"), 0.0),
        environment_template_id=str(
            raw.get("environment_template_id") or ""),
        environment_template_version=str(
            raw.get("environment_template_version") or ""),
        environment_template_digest=str(
            raw.get("environment_template_digest") or ""),
        dependency_lock_digest=str(
            raw.get("dependency_lock_digest") or ""),
        base_snapshot_id=str(raw.get("base_snapshot_id") or ""),
        reset_generation=_int_value(raw.get("reset_generation"), 0),
        responsibility_manifest=_responsibility_from_mapping(
            raw.get("responsibility_manifest")),
        execution_topology=_topology_from_mapping(
            raw.get("execution_topology")),
        capability_grant=_grant_from_mapping(
            raw.get("capability_grant")),
        routing_state=(
            RoutingTaskState.from_mapping(routing_state_raw)
            if isinstance(routing_state_raw, Mapping)
            else RoutingTaskState()
        ),
    )


def _state_ref_from_mapping(raw: object) -> Optional[RuntimeStateRef]:
    if not isinstance(raw, Mapping):
        return None
    return RuntimeStateRef(
        state_id=str(raw.get("state_id") or ""),
        task_id=str(raw.get("task_id") or ""),
        turn_id=str(raw.get("turn_id") or ""),
        sequence=_int_value(raw.get("sequence"), 0),
        updated_at=_float_value(raw.get("updated_at"), 0.0),
        checkpoint=_checkpoint_from_mapping(raw.get("checkpoint")),
        workspace_id=str(raw.get("workspace_id") or ""),
        execution_epoch=_int_value(raw.get("execution_epoch"), 0),
        fence_token=str(raw.get("fence_token") or ""),
        environment_template_id=str(
            raw.get("environment_template_id") or ""),
        environment_template_version=str(
            raw.get("environment_template_version") or ""),
        environment_template_digest=str(
            raw.get("environment_template_digest") or ""),
        dependency_lock_digest=str(
            raw.get("dependency_lock_digest") or ""),
        base_snapshot_id=str(raw.get("base_snapshot_id") or ""),
        reset_generation=_int_value(raw.get("reset_generation"), 0),
    )


def _recovery_decision_from_mapping(
    raw: object,
) -> Optional[TaskRecoveryDecision]:
    if not isinstance(raw, Mapping):
        return None
    checks_raw = raw.get("checks")
    checks = tuple(
        _recovery_check_from_mapping(item)
        for item in (checks_raw if isinstance(checks_raw, list) else ())
        if isinstance(item, Mapping)
    )
    continuation_raw = raw.get("continuation")
    metadata_raw = raw.get("metadata")
    return TaskRecoveryDecision(
        allowed=bool(raw.get("allowed", False)),
        checks=checks,
        requires_user=bool(raw.get("requires_user", False)),
        continuation=(
            TaskContinuation.from_mapping(continuation_raw)
            if isinstance(continuation_raw, Mapping) else None
        ),
        metadata=(
            dict(metadata_raw) if isinstance(metadata_raw, Mapping) else {}),
    )


def _recovery_check_from_mapping(
    raw: Mapping[str, object],
) -> TaskRecoveryCheck:
    evidence_raw = raw.get("evidence")
    return TaskRecoveryCheck(
        code=str(raw.get("code") or "unknown"),
        passed=bool(raw.get("passed", False)),
        reason=str(raw.get("reason") or ""),
        evidence=(
            dict(evidence_raw) if isinstance(evidence_raw, Mapping) else {}
        ),
    )


def _checkpoint_from_mapping(raw: object) -> Optional[RuntimeCheckpointRef]:
    if not isinstance(raw, Mapping):
        return None
    pending_raw = raw.get("pending_side_effects")
    return RuntimeCheckpointRef(
        checkpoint_id=str(raw.get("checkpoint_id") or ""),
        kind=str(raw.get("kind") or "context"),
        session_id=str(raw.get("session_id") or ""),
        turn_id=str(raw.get("turn_id") or ""),
        task_id=str(raw.get("task_id") or ""),
        digest=str(raw.get("digest") or ""),
        path=str(raw.get("path") or ""),
        safe_to_resume=bool(raw.get("safe_to_resume", True)),
        state_snapshot_id=str(raw.get("state_snapshot_id") or ""),
        idempotency_key=str(raw.get("idempotency_key") or ""),
        environment_digest=str(raw.get("environment_digest") or ""),
        pending_side_effects=tuple(
            str(item) for item in (
                pending_raw if isinstance(pending_raw, list) else ()
            )
        ),
        created_at=_float_value(raw.get("created_at"), 0.0),
        metadata=_mapping(raw.get("metadata")),
    )


def _responsibility_from_mapping(
    raw: object,
) -> Optional[RuntimeResponsibilityManifest]:
    if not isinstance(raw, Mapping):
        return None
    try:
        return RuntimeResponsibilityManifest.from_mapping(raw)
    except (TypeError, ValueError):
        return None


def _topology_from_mapping(raw: object) -> Optional[ExecutionTopology]:
    if not isinstance(raw, Mapping):
        return None
    try:
        return ExecutionTopology.from_mapping(raw)
    except (TypeError, ValueError):
        return None


def _grant_from_mapping(raw: object) -> Optional[TaskCapabilityGrant]:
    if not isinstance(raw, Mapping):
        return None
    try:
        return TaskCapabilityGrant.from_mapping(raw)
    except (TypeError, ValueError):
        return None


class StateCheckpointStorePort(Protocol):
    def commit(self, bundle: StateCheckpointBundle) -> StateCheckpointBundle: ...

    def save(self, bundle: StateCheckpointBundle) -> bool: ...

    def load(self, bundle_id: str) -> Optional[StateCheckpointBundle]: ...

    def latest_for_session(
        self,
        session_id: str,
    ) -> Optional[StateCheckpointBundle]: ...

    def latest_for_task(
        self,
        task_id: str,
    ) -> Optional[StateCheckpointBundle]: ...


StateStorePort = StateCheckpointStorePort
StateSnapshot = StateCheckpointBundle
StateSnapshotStorePort = StateStorePort


__all__ = [
    "StateCheckpointBundle",
    "StateCheckpointStorePort",
    "StateSnapshotStatus",
    "StateSnapshot",
    "StateSnapshotStorePort",
    "StateStorePort",
    "canonical_digest",
    "component_digest",
]
