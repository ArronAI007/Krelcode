"""Provider-neutral contracts for connection-independent durable tasks."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Optional, Protocol, Sequence

from .application import TaskBudget
from .workspace_runtime import WorkspaceContinuation


class TaskErrorClass(str, Enum):
    USER_INPUT = "user_input"
    POLICY = "policy"
    PERMISSION = "permission"
    SANDBOX = "sandbox"
    PROVIDER = "provider"
    TOOL = "tool"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    CONFLICT = "conflict"
    TRANSIENT = "transient"
    STORAGE = "storage"
    INTERNAL = "internal"
    UNKNOWN = "unknown"


class TaskCancelMode(str, Enum):
    COOPERATIVE = "cooperative"
    IMMEDIATE = "immediate"
    CASCADE = "cascade"


class SideEffectStatus(str, Enum):
    PENDING = "pending"
    COMMITTED = "committed"
    NOT_APPLIED = "not_applied"
    UNKNOWN = "unknown"
    COMPENSATED = "compensated"
    COMPENSATION_FAILED = "compensation_failed"


class SideEffectIdempotencyCapability(str, Enum):
    NONE = "none"
    REQUEST_KEY = "request_key"
    NATIVE = "native"


class SideEffectSubmissionCertainty(str, Enum):
    NOT_SUBMITTED = "not_submitted"
    CONFIRMED = "confirmed"
    UNKNOWN = "unknown"


class SideEffectCommitPhase(str, Enum):
    PREPARED = "prepared"
    PRE_CHECKPOINT_SAVED = "pre_checkpoint_saved"
    SUBMITTED = "submitted"
    RECEIPT_RECORDED = "receipt_recorded"
    POST_CHECKPOINT_SAVED = "post_checkpoint_saved"
    STATE_COMMITTED = "state_committed"
    RECONCILED = "reconciled"


class SideEffectCommitProtocolError(ValueError):
    """A side effect tried to claim a state that its evidence does not prove."""


@dataclass(frozen=True)
class TaskEventCursor:
    sequence: int = 0
    event_id: str = ""
    digest: str = ""
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "sequence", max(0, int(self.sequence)))
        object.__setattr__(self, "event_id", str(self.event_id or ""))
        object.__setattr__(self, "digest", str(self.digest or ""))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "sequence": self.sequence,
            "event_id": self.event_id,
            "digest": self.digest,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "TaskEventCursor":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            sequence=_int(value.get("sequence"), 0),
            event_id=str(value.get("event_id") or ""),
            digest=str(value.get("digest") or ""),
            updated_at=_float(value.get("updated_at"), 0.0),
        )


@dataclass(frozen=True)
class RuntimeStateCommit:
    """One event-to-state projection commit."""

    commit_id: str
    task_id: str
    expected_state_sequence: int
    resulting_state_sequence: int
    event_id: str
    event_sequence: int
    event_digest: str = ""
    state_patch_version: int = 1
    state_patch: Mapping[str, object] = field(default_factory=dict)
    side_effect_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "commit_id", "task_id", "event_id", "event_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.commit_id or not self.task_id or not self.event_id:
            raise ValueError(
                "RuntimeStateCommit 缺少 commit_id/task_id/event_id")
        object.__setattr__(
            self, "expected_state_sequence",
            max(0, int(self.expected_state_sequence)),
        )
        object.__setattr__(
            self, "resulting_state_sequence",
            max(0, int(self.resulting_state_sequence)),
        )
        object.__setattr__(
            self, "event_sequence", max(0, int(self.event_sequence)))
        object.__setattr__(
            self, "state_patch_version",
            max(1, int(self.state_patch_version)),
        )
        object.__setattr__(
            self, "state_patch", MappingProxyType(dict(self.state_patch)))
        object.__setattr__(
            self, "side_effect_refs", _strings(self.side_effect_refs))

    def to_dict(self) -> dict[str, object]:
        return {
            "commit_id": self.commit_id,
            "task_id": self.task_id,
            "expected_state_sequence": self.expected_state_sequence,
            "resulting_state_sequence": self.resulting_state_sequence,
            "event_id": self.event_id,
            "event_sequence": self.event_sequence,
            "event_digest": self.event_digest,
            "state_patch_version": self.state_patch_version,
            "state_patch": dict(self.state_patch),
            "side_effect_refs": list(self.side_effect_refs),
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "RuntimeStateCommit":
        value = raw if isinstance(raw, Mapping) else {}
        patch = value.get("state_patch")
        return cls(
            commit_id=str(value.get("commit_id") or ""),
            task_id=str(value.get("task_id") or ""),
            expected_state_sequence=int(
                str(value.get("expected_state_sequence") or 0)),
            resulting_state_sequence=int(
                str(value.get("resulting_state_sequence") or 0)),
            event_id=str(value.get("event_id") or ""),
            event_sequence=int(str(value.get("event_sequence") or 0)),
            event_digest=str(value.get("event_digest") or ""),
            state_patch_version=int(
                str(value.get("state_patch_version") or 1)),
            state_patch=(
                dict(patch) if isinstance(patch, Mapping) else {}),
            side_effect_refs=_strings(value.get("side_effect_refs")),
        )


@dataclass(frozen=True)
class TaskStatusTransition:
    task_id: str
    from_status: str
    to_status: str
    reason: str = ""
    trigger_event_id: str = ""
    state_sequence: int = 0
    execution_epoch: int = 0
    fence_token: str = ""

    def __post_init__(self) -> None:
        for name in (
            "task_id", "from_status", "to_status", "reason",
            "trigger_event_id", "fence_token",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id or not self.from_status or not self.to_status:
            raise ValueError(
                "TaskStatusTransition 缺少 task/from/to")
        object.__setattr__(
            self, "state_sequence",
            max(0, int(self.state_sequence)),
        )
        object.__setattr__(
            self, "execution_epoch",
            max(0, int(self.execution_epoch)),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "reason": self.reason,
            "trigger_event_id": self.trigger_event_id,
            "state_sequence": self.state_sequence,
            "execution_epoch": self.execution_epoch,
            "fence_token": self.fence_token,
        }


@dataclass(frozen=True)
class EventLogIntegrityResult:
    task_id: str
    valid: bool
    checked_events: int = 0
    latest_cursor: TaskEventCursor = field(default_factory=TaskEventCursor)
    last_trusted_cursor: TaskEventCursor = field(
        default_factory=TaskEventCursor)
    error_code: str = ""
    reason: str = ""
    failed_sequence: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", str(self.task_id or ""))
        object.__setattr__(
            self, "checked_events", max(0, int(self.checked_events)))
        object.__setattr__(
            self, "error_code", str(self.error_code or ""))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self, "failed_sequence", max(0, int(self.failed_sequence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "valid": self.valid,
            "checked_events": self.checked_events,
            "latest_cursor": self.latest_cursor.to_dict(),
            "last_trusted_cursor": self.last_trusted_cursor.to_dict(),
            "error_code": self.error_code,
            "reason": self.reason,
            "failed_sequence": self.failed_sequence,
        }


@dataclass(frozen=True)
class TaskEventRetentionPolicy:
    retain_last: int = 1_000
    preserve_event_types: tuple[str, ...] = field(default_factory=lambda: (
        "task_state_transition",
        "execution_fence",
        "recovery_",
        "side_effect",
        "tool_call_completed",
        "tool_call_failed",
        "tool_result",
        "artifact",
        "runfinished",
        "result",
        "permission",
        "approval",
        "waiting_storage",
        "task_control",
        "directive",
    ))

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "retain_last", max(1, int(self.retain_last)))
        object.__setattr__(
            self,
            "preserve_event_types",
            _strings(self.preserve_event_types),
        )

    def preserves(self, event_type: str) -> bool:
        value = str(event_type or "").lower()
        return any(
            marker.lower() == value or marker.lower() in value
            for marker in self.preserve_event_types
        )


@dataclass(frozen=True)
class TaskEventSnapshot:
    snapshot_id: str
    task_id: str
    through_sequence: int
    through_digest: str
    through_event_id: str = ""
    event_ids: tuple[str, ...] = ()
    created_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "snapshot_id", "task_id", "through_event_id", "through_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.snapshot_id or not self.task_id:
            raise ValueError(
                "TaskEventSnapshot 缺少 snapshot_id/task_id")
        object.__setattr__(
            self, "through_sequence",
            max(0, int(self.through_sequence)),
        )
        object.__setattr__(self, "event_ids", _strings(self.event_ids))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "snapshot_id": self.snapshot_id,
            "task_id": self.task_id,
            "through_sequence": self.through_sequence,
            "through_event_id": self.through_event_id,
            "through_digest": self.through_digest,
            "event_ids": list(self.event_ids),
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TaskEventCompactionResult:
    task_id: str
    snapshot: TaskEventSnapshot
    removed_events: int = 0
    retained_events: int = 0
    protected_events: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "snapshot": self.snapshot.to_dict(),
            "removed_events": self.removed_events,
            "retained_events": self.retained_events,
            "protected_events": self.protected_events,
        }


@dataclass(frozen=True)
class TaskErrorInfo:
    category: TaskErrorClass | str = TaskErrorClass.UNKNOWN
    retryable: bool = False
    message: str = ""
    details: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "category", TaskErrorClass(self.category))
        object.__setattr__(self, "retryable", bool(self.retryable))
        object.__setattr__(self, "message", str(self.message or ""))
        object.__setattr__(
            self, "details", MappingProxyType(dict(self.details)))

    def to_dict(self) -> dict[str, object]:
        return {
            "category": TaskErrorClass(self.category).value,
            "retryable": self.retryable,
            "message": self.message,
            "details": dict(self.details),
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "TaskErrorInfo":
        value = raw if isinstance(raw, Mapping) else {}
        details = value.get("details")
        return cls(
            category=str(value.get("category") or "unknown"),
            retryable=bool(value.get("retryable", False)),
            message=str(value.get("message") or ""),
            details=(
                dict(details) if isinstance(details, Mapping) else {}),
        )


@dataclass(frozen=True)
class TaskResultLocation:
    kind: str = ""
    uri: str = ""
    artifact_ids: tuple[str, ...] = ()
    digest: str = ""
    summary: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", str(self.kind or ""))
        object.__setattr__(self, "uri", str(self.uri or ""))
        object.__setattr__(
            self, "artifact_ids", _strings(self.artifact_ids))
        object.__setattr__(self, "digest", str(self.digest or ""))
        object.__setattr__(self, "summary", str(self.summary or ""))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def available(self) -> bool:
        return bool(self.uri or self.artifact_ids or self.summary)

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "uri": self.uri,
            "artifact_ids": list(self.artifact_ids),
            "digest": self.digest,
            "summary": self.summary,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "TaskResultLocation":
        value = raw if isinstance(raw, Mapping) else {}
        metadata = value.get("metadata")
        return cls(
            kind=str(value.get("kind") or ""),
            uri=str(value.get("uri") or ""),
            artifact_ids=_strings(value.get("artifact_ids")),
            digest=str(value.get("digest") or ""),
            summary=str(value.get("summary") or ""),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class TaskContinuation:
    objective: str
    acceptance_criteria: tuple[str, ...] = ()
    plan: Mapping[str, object] = field(default_factory=dict)
    confirmed_facts: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    failed_attempts: tuple[str, ...] = ()
    artifacts: tuple[Mapping[str, object], ...] = ()
    memory_refs: tuple[str, ...] = ()
    knowledge_refs: tuple[str, ...] = ()
    active_resources: tuple[str, ...] = ()
    next_step_brief: str = ""
    waiting_items: tuple[str, ...] = ()
    remaining_budget: TaskBudget = field(default_factory=TaskBudget)
    permission_mode: str = ""
    workspace_version: Mapping[str, object] = field(default_factory=dict)
    recovery_checkpoint_id: str = ""
    instruction_ids: tuple[str, ...] = ()
    directives: tuple[Mapping[str, object], ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    workspace_continuation: WorkspaceContinuation | None = None

    def __post_init__(self) -> None:
        objective = " ".join(str(self.objective or "").split())
        if objective:
            object.__setattr__(self, "objective", objective)
        object.__setattr__(self, "plan", MappingProxyType(dict(self.plan)))
        for name in (
            "acceptance_criteria", "confirmed_facts", "blockers",
            "failed_attempts", "memory_refs", "knowledge_refs",
            "active_resources", "waiting_items", "instruction_ids",
        ):
            object.__setattr__(self, name, _strings(getattr(self, name)))
        object.__setattr__(
            self,
            "artifacts",
            tuple(
                MappingProxyType(dict(item))
                for item in self.artifacts
                if isinstance(item, Mapping)
            ),
        )
        object.__setattr__(
            self,
            "directives",
            tuple(
                MappingProxyType(dict(item))
                for item in self.directives
                if isinstance(item, Mapping)
            ),
        )
        object.__setattr__(
            self,
            "workspace_version",
            MappingProxyType(dict(self.workspace_version)),
        )
        object.__setattr__(
            self, "recovery_checkpoint_id",
            str(self.recovery_checkpoint_id or "").strip())
        object.__setattr__(
            self, "permission_mode", str(self.permission_mode or ""))
        object.__setattr__(
            self, "next_step_brief", str(self.next_step_brief or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        if self.workspace_continuation is not None:
            if not isinstance(
                self.workspace_continuation, WorkspaceContinuation
            ):
                raise ValueError(
                    "workspace_continuation 必须是 WorkspaceContinuation")
            object.__setattr__(
                self,
                "workspace_continuation",
                self.workspace_continuation,
            )

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, object]:
        return {
            "objective": self.objective,
            "acceptance_criteria": list(self.acceptance_criteria),
            "plan": dict(self.plan),
            "confirmed_facts": list(self.confirmed_facts),
            "blockers": list(self.blockers),
            "failed_attempts": list(self.failed_attempts),
            "artifacts": [dict(item) for item in self.artifacts],
            "memory_refs": list(self.memory_refs),
            "knowledge_refs": list(self.knowledge_refs),
            "active_resources": list(self.active_resources),
            "next_step_brief": self.next_step_brief,
            "waiting_items": list(self.waiting_items),
            "remaining_budget": self.remaining_budget.to_dict(),
            "permission_mode": self.permission_mode,
            "workspace_version": dict(self.workspace_version),
            "recovery_checkpoint_id": self.recovery_checkpoint_id,
            "instruction_ids": list(self.instruction_ids),
            "directives": [dict(item) for item in self.directives],
            "metadata": dict(self.metadata),
            "workspace_continuation": (
                self.workspace_continuation.to_dict()
                if self.workspace_continuation is not None else None
            ),
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "TaskContinuation":
        value = raw if isinstance(raw, Mapping) else {}
        budget = value.get("remaining_budget")
        workspace = value.get("workspace_version")
        artifacts = value.get("artifacts")
        directives = value.get("directives")
        workspace_continuation = value.get("workspace_continuation")
        return cls(
            objective=str(value.get("objective") or ""),
            acceptance_criteria=_strings(value.get("acceptance_criteria")),
            plan=_mapping(value.get("plan")),
            confirmed_facts=_strings(value.get("confirmed_facts")),
            blockers=_strings(value.get("blockers")),
            failed_attempts=_strings(value.get("failed_attempts")),
            artifacts=tuple(
                dict(item) for item in (
                    artifacts if isinstance(artifacts, list) else ())
                if isinstance(item, Mapping)
            ),
            waiting_items=_strings(value.get("waiting_items")),
            memory_refs=_strings(value.get("memory_refs")),
            knowledge_refs=_strings(value.get("knowledge_refs")),
            active_resources=_strings(value.get("active_resources")),
            next_step_brief=str(value.get("next_step_brief") or ""),
            remaining_budget=TaskBudget.from_mapping(
                budget if isinstance(budget, Mapping) else {}),
            permission_mode=str(value.get("permission_mode") or ""),
            workspace_version=(
                dict(workspace) if isinstance(workspace, Mapping) else {}),
            recovery_checkpoint_id=str(
                value.get("recovery_checkpoint_id") or ""),
            instruction_ids=_strings(value.get("instruction_ids")),
            directives=tuple(
                dict(item) for item in (
                    directives if isinstance(directives, list) else ()
                )
                if isinstance(item, Mapping)
            ),
            metadata=_mapping(value.get("metadata")),
            workspace_continuation=(
                WorkspaceContinuation.from_mapping(workspace_continuation)
                if isinstance(workspace_continuation, Mapping) else None
            ),
        )


@dataclass(frozen=True)
class TaskSideEffectRecord:
    effect_id: str
    task_id: str
    kind: str
    resource: str
    status: SideEffectStatus | str = SideEffectStatus.UNKNOWN
    idempotency_key: str = ""
    attempt_id: str = ""
    request_digest: str = ""
    recorded_at: float = field(default_factory=time.time)
    compensation: str = ""
    external_object_id: str = ""
    external_object_type: str = ""
    external_system: str = ""
    authoritative_query: Mapping[str, object] = field(default_factory=dict)
    authoritative_result: Mapping[str, object] = field(default_factory=dict)
    preflight: Mapping[str, object] = field(default_factory=dict)
    evidence: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)
    idempotency_capability: SideEffectIdempotencyCapability | str = (
        SideEffectIdempotencyCapability.NONE)
    idempotency_scope: str = ""
    capability_verified_at: float = 0.0
    submission_certainty: SideEffectSubmissionCertainty | str = (
        SideEffectSubmissionCertainty.UNKNOWN)
    provider_receipt_id: str = ""
    provider_receipt_digest: str = ""
    pre_effect_checkpoint_id: str = ""
    post_effect_checkpoint_id: str = ""
    commit_phase: SideEffectCommitPhase | str = (
        SideEffectCommitPhase.PREPARED)

    def __post_init__(self) -> None:
        for name in (
            "effect_id", "task_id", "kind", "resource", "compensation",
            "idempotency_key", "idempotency_scope",
            "provider_receipt_id", "provider_receipt_digest",
            "pre_effect_checkpoint_id", "post_effect_checkpoint_id",
            "attempt_id", "request_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "external_object_id", "external_object_type", "external_system",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.idempotency_key:
            object.__setattr__(
                self,
                "idempotency_key",
                "effect-" + hashlib.sha256(
                    f"{self.task_id}:{self.kind}:{self.resource}:"
                    f"{self.request_digest}:{self.effect_id}"
                    .encode("utf-8")
                ).hexdigest()[:24],
            )
        if not self.effect_id:
            object.__setattr__(
                self,
                "effect_id",
                "effect-" + hashlib.sha256(
                    self.idempotency_key.encode("utf-8")
                ).hexdigest()[:16],
            )
        if not self.attempt_id:
            object.__setattr__(
                self,
                "attempt_id",
                "attempt-" + hashlib.sha256(
                    f"{self.effect_id}:{self.status}".encode("utf-8")
                ).hexdigest()[:16],
            )
        object.__setattr__(self, "status", SideEffectStatus(self.status))
        object.__setattr__(
            self,
            "idempotency_capability",
            SideEffectIdempotencyCapability(self.idempotency_capability),
        )
        object.__setattr__(
            self,
            "submission_certainty",
            SideEffectSubmissionCertainty(self.submission_certainty),
        )
        object.__setattr__(
            self,
            "commit_phase",
            SideEffectCommitPhase(self.commit_phase),
        )
        object.__setattr__(
            self,
            "capability_verified_at",
            max(0.0, float(self.capability_verified_at)),
        )
        object.__setattr__(
            self, "recorded_at", max(0.0, float(self.recorded_at)))
        object.__setattr__(
            self, "preflight", MappingProxyType(dict(self.preflight)))
        object.__setattr__(
            self,
            "authoritative_query",
            MappingProxyType(dict(self.authoritative_query)),
        )
        object.__setattr__(
            self,
            "authoritative_result",
            MappingProxyType(dict(self.authoritative_result)),
        )
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "effect_id": self.effect_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "resource": self.resource,
            "status": SideEffectStatus(self.status).value,
            "idempotency_key": self.idempotency_key,
            "idempotency_capability": (
                SideEffectIdempotencyCapability(
                    self.idempotency_capability).value),
            "idempotency_scope": self.idempotency_scope,
            "capability_verified_at": self.capability_verified_at,
            "submission_certainty": (
                SideEffectSubmissionCertainty(
                    self.submission_certainty).value),
            "provider_receipt_id": self.provider_receipt_id,
            "provider_receipt_digest": self.provider_receipt_digest,
            "pre_effect_checkpoint_id": self.pre_effect_checkpoint_id,
            "post_effect_checkpoint_id": self.post_effect_checkpoint_id,
            "commit_phase": SideEffectCommitPhase(
                self.commit_phase).value,
            "attempt_id": self.attempt_id,
            "request_digest": self.request_digest,
            "recorded_at": self.recorded_at,
            "compensation": self.compensation,
            "external_object_id": self.external_object_id,
            "external_object_type": self.external_object_type,
            "external_system": self.external_system,
            "authoritative_query": dict(self.authoritative_query),
            "authoritative_result": dict(self.authoritative_result),
            "preflight": dict(self.preflight),
            "evidence": dict(self.evidence),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "TaskSideEffectRecord":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            effect_id=str(value.get("effect_id") or ""),
            task_id=str(value.get("task_id") or ""),
            kind=str(value.get("kind") or ""),
            resource=str(value.get("resource") or ""),
            status=str(value.get("status") or "committed"),
            idempotency_key=str(value.get("idempotency_key") or ""),
            idempotency_capability=str(
                value.get("idempotency_capability") or "none"),
            idempotency_scope=str(
                value.get("idempotency_scope") or ""),
            capability_verified_at=_float(
                value.get("capability_verified_at"), 0.0),
            submission_certainty=str(
                value.get("submission_certainty") or "unknown"),
            provider_receipt_id=str(
                value.get("provider_receipt_id") or ""),
            provider_receipt_digest=str(
                value.get("provider_receipt_digest") or ""),
            pre_effect_checkpoint_id=str(
                value.get("pre_effect_checkpoint_id") or ""),
            post_effect_checkpoint_id=str(
                value.get("post_effect_checkpoint_id") or ""),
            commit_phase=str(value.get("commit_phase") or "prepared"),
            attempt_id=str(value.get("attempt_id") or ""),
            request_digest=str(value.get("request_digest") or ""),
            recorded_at=_float(value.get("recorded_at"), time.time()),
            compensation=str(value.get("compensation") or ""),
            external_object_id=str(value.get("external_object_id") or ""),
            external_object_type=str(
                value.get("external_object_type") or ""),
            external_system=str(value.get("external_system") or ""),
            authoritative_query=_mapping(
                value.get("authoritative_query")),
            authoritative_result=_mapping(
                value.get("authoritative_result")),
            preflight=_mapping(value.get("preflight")),
            evidence=_mapping(value.get("evidence")),
            metadata=_mapping(value.get("metadata")),
        )


@dataclass(frozen=True)
class SideEffectIdentity:
    """Stable identity for one logical side-effecting invocation."""

    effect_id: str
    idempotency_key: str
    attempt_id: str
    request_digest: str

    @classmethod
    def derive(
        cls,
        *,
        task_id: str,
        turn_id: str,
        tool_name: str,
        tool_call_id: str,
        arguments: Mapping[str, object],
        logical_operation_id: str = "",
    ) -> "SideEffectIdentity":
        request_digest = hashlib.sha256(json.dumps(
            dict(arguments),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()
        operation_id = str(logical_operation_id or tool_call_id or "").strip()
        if not operation_id:
            raise ValueError(
                "SideEffectIdentity requires tool_call_id or "
                "logical_operation_id")
        seed = ":".join((
            str(task_id or ""),
            operation_id,
            str(tool_name or ""),
            request_digest,
        ))
        idempotency_key = "action-" + hashlib.sha256(
            seed.encode("utf-8")).hexdigest()
        effect_id = "effect-" + hashlib.sha256(
            idempotency_key.encode("utf-8")).hexdigest()[:16]
        attempt_id = "attempt-" + hashlib.sha256(
            f"{effect_id}:request".encode("utf-8")).hexdigest()[:16]
        return cls(
            effect_id=effect_id,
            idempotency_key=idempotency_key,
            attempt_id=attempt_id,
            request_digest=request_digest,
        )


@dataclass(frozen=True)
class SideEffectReplayDecision:
    """Whether task replay can proceed without duplicating external effects."""

    allowed: bool
    reason: str = ""
    blocking_effect_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self,
            "blocking_effect_ids",
            _strings(self.blocking_effect_ids),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "blocking_effect_ids": list(self.blocking_effect_ids),
        }


def evaluate_side_effect_replay(
    side_effects: Sequence[TaskSideEffectRecord],
) -> SideEffectReplayDecision:
    """Fail closed unless prior effects are proven safe to replay."""
    blocking: list[str] = []
    reasons: list[str] = []
    for effect in side_effects:
        status = SideEffectStatus(effect.status)
        if status in {
            SideEffectStatus.NOT_APPLIED,
            SideEffectStatus.COMPENSATED,
        }:
            continue
        if status is SideEffectStatus.COMMITTED:
            capability = SideEffectIdempotencyCapability(
                effect.idempotency_capability)
            scope = effect.idempotency_scope
            scope_valid = scope in {
                "*", effect.task_id, f"task:{effect.task_id}",
            }
            phase = SideEffectCommitPhase(effect.commit_phase)
            receipt_proven = bool(
                capability is not SideEffectIdempotencyCapability.NONE
                and effect.idempotency_key
                and scope_valid
                and effect.capability_verified_at > 0
                and effect.provider_receipt_id
                and effect.provider_receipt_digest
                and effect.submission_certainty
                is SideEffectSubmissionCertainty.CONFIRMED
            )
            checkpoint_order_proven = _side_effect_checkpoint_order_proven(
                effect, phase)
            if receipt_proven and checkpoint_order_proven:
                continue
            reasons.append(
                f"{effect.resource or effect.kind}:"
                f"{status.value}:unverified-submission")
        else:
            reasons.append(f"{effect.resource or effect.kind}:{status.value}")
        blocking.append(effect.effect_id)
    if blocking:
        return SideEffectReplayDecision(
            allowed=False,
            reason=(
                "side-effect replay requires verified submission and "
                "checkpoint evidence: "
                + "; ".join(reasons[:8])
            ),
            blocking_effect_ids=tuple(blocking),
        )
    return SideEffectReplayDecision(allowed=True)


def advance_side_effect_commit_phase(
    effect: TaskSideEffectRecord,
    target: SideEffectCommitPhase | str,
    *,
    checkpoint_id: str = "",
    receipt_id: str = "",
    receipt_digest: str = "",
    submission_certainty: SideEffectSubmissionCertainty | str | None = None,
) -> TaskSideEffectRecord:
    """Advance one effect through the explicit submission/checkpoint protocol."""
    current = SideEffectCommitPhase(effect.commit_phase)
    resolved = SideEffectCommitPhase(target)
    if current is resolved:
        return effect
    allowed = {
        SideEffectCommitPhase.PREPARED: {
            SideEffectCommitPhase.PRE_CHECKPOINT_SAVED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.PRE_CHECKPOINT_SAVED: {
            SideEffectCommitPhase.SUBMITTED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.SUBMITTED: {
            SideEffectCommitPhase.RECEIPT_RECORDED,
            SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.RECEIPT_RECORDED: {
            SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.POST_CHECKPOINT_SAVED: {
            SideEffectCommitPhase.STATE_COMMITTED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.STATE_COMMITTED: {
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.RECONCILED: set(),
    }
    if resolved not in allowed[current]:
        raise SideEffectCommitProtocolError(
            f"side effect {effect.effect_id} cannot move from "
            f"{current.value} to {resolved.value}")
    updates: dict[str, Any] = {"commit_phase": resolved}
    if resolved is SideEffectCommitPhase.PRE_CHECKPOINT_SAVED:
        checkpoint = checkpoint_id or effect.pre_effect_checkpoint_id
        if not checkpoint:
            raise SideEffectCommitProtocolError(
                "pre-effect checkpoint id is required before submission")
        updates["pre_effect_checkpoint_id"] = checkpoint
    elif resolved is SideEffectCommitPhase.SUBMITTED:
        if not effect.pre_effect_checkpoint_id:
            raise SideEffectCommitProtocolError(
                "submission requires a saved pre-effect checkpoint")
        updates["submission_certainty"] = SideEffectSubmissionCertainty(
            submission_certainty
            if submission_certainty is not None
            else SideEffectSubmissionCertainty.UNKNOWN
        )
    elif resolved is SideEffectCommitPhase.RECEIPT_RECORDED:
        if not effect.pre_effect_checkpoint_id:
            raise SideEffectCommitProtocolError(
                "receipt cannot be recorded without a pre-effect checkpoint")
        provider_receipt_id = receipt_id or effect.provider_receipt_id
        provider_receipt_digest = (
            receipt_digest or effect.provider_receipt_digest)
        if not provider_receipt_id or not provider_receipt_digest:
            raise SideEffectCommitProtocolError(
                "provider receipt id and digest are required")
        updates.update({
            "provider_receipt_id": provider_receipt_id,
            "provider_receipt_digest": provider_receipt_digest,
            "submission_certainty": SideEffectSubmissionCertainty.CONFIRMED,
        })
    elif resolved is SideEffectCommitPhase.POST_CHECKPOINT_SAVED:
        checkpoint = checkpoint_id or effect.post_effect_checkpoint_id
        if not effect.pre_effect_checkpoint_id:
            raise SideEffectCommitProtocolError(
                "post-effect checkpoint requires a pre-effect checkpoint")
        if not checkpoint:
            raise SideEffectCommitProtocolError(
                "post-effect checkpoint id is required")
        updates["post_effect_checkpoint_id"] = checkpoint
    elif resolved is SideEffectCommitPhase.STATE_COMMITTED:
        if not effect.post_effect_checkpoint_id:
            raise SideEffectCommitProtocolError(
                "state cannot be committed before the post-effect checkpoint")
    elif resolved is SideEffectCommitPhase.RECONCILED:
        if not effect.authoritative_query:
            raise SideEffectCommitProtocolError(
                "reconciliation requires an authoritative query")
        if not effect.authoritative_result:
            raise SideEffectCommitProtocolError(
                "reconciliation requires an authoritative result")
        if effect.status is SideEffectStatus.UNKNOWN:
            raise SideEffectCommitProtocolError(
                "unknown effects cannot be marked reconciled")
        if submission_certainty is not None:
            updates["submission_certainty"] = (
                SideEffectSubmissionCertainty(submission_certainty))
        if receipt_id:
            updates["provider_receipt_id"] = receipt_id
        if receipt_digest:
            updates["provider_receipt_digest"] = receipt_digest
    return replace(effect, **updates)


def _side_effect_checkpoint_order_proven(
    effect: TaskSideEffectRecord,
    phase: SideEffectCommitPhase,
) -> bool:
    if phase in {
        SideEffectCommitPhase.RECEIPT_RECORDED,
        SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
        SideEffectCommitPhase.STATE_COMMITTED,
    }:
        return bool(
            effect.pre_effect_checkpoint_id
            and effect.post_effect_checkpoint_id
        )
    if phase is SideEffectCommitPhase.RECONCILED:
        return bool(
            effect.authoritative_query
            and effect.authoritative_result
            and effect.authoritative_result.get("authoritative") is True
        )
    return False


@dataclass(frozen=True)
class TaskRecoveryCheck:
    code: str
    passed: bool
    reason: str = ""
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", str(self.code or "unknown"))
        object.__setattr__(self, "passed", bool(self.passed))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "passed": self.passed,
            "reason": self.reason,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class TaskRecoveryDecision:
    allowed: bool
    checks: tuple[TaskRecoveryCheck, ...] = ()
    requires_user: bool = False
    continuation: Optional[TaskContinuation] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(self, "requires_user", bool(self.requires_user))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def failed_checks(self) -> tuple[TaskRecoveryCheck, ...]:
        return tuple(item for item in self.checks if not item.passed)

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "checks": [item.to_dict() for item in self.checks],
            "requires_user": self.requires_user,
            "continuation": (
                self.continuation.to_dict()
                if self.continuation is not None else None),
            "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class TaskAttachment:
    task_id: str
    cursor: TaskEventCursor
    status: str
    result: Optional[TaskResultLocation] = None
    error: Optional[TaskErrorInfo] = None
    continuation: Optional[TaskContinuation] = None
    side_effects: tuple[TaskSideEffectRecord, ...] = ()
    recovery_decision: Optional[TaskRecoveryDecision] = None
    recovery_action: Optional[Mapping[str, object]] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", str(self.task_id or ""))
        object.__setattr__(self, "status", str(self.status or ""))
        object.__setattr__(self, "side_effects", tuple(self.side_effects))
        object.__setattr__(
            self,
            "recovery_action",
            MappingProxyType(dict(self.recovery_action or {})),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "cursor": self.cursor.to_dict(),
            "status": self.status,
            "result": self.result.to_dict() if self.result is not None else None,
            "error": self.error.to_dict() if self.error is not None else None,
            "continuation": (
                self.continuation.to_dict()
                if self.continuation is not None else None),
            "side_effects": [
                item.to_dict() for item in self.side_effects
            ],
            "recovery_decision": (
                self.recovery_decision.to_dict()
                if self.recovery_decision is not None else None),
            "recovery_action": dict(self.recovery_action or {}),
            "metadata": dict(self.metadata),
        }


class TaskRecoveryVerifierPort(Protocol):
    async def verify(
        self,
        task: object,
        state: object,
        continuation: Optional[TaskContinuation],
    ) -> TaskRecoveryDecision: ...


class TaskEventJournalPort(Protocol):
    def append(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
        parent_task_id: str = "",
        event_id: str = "",
    ) -> TaskEventCursor: ...

    def read(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]: ...

    def cursor(self, task_id: str) -> TaskEventCursor: ...

    def verify(
        self,
        task_id: str,
        *,
        expected_cursor: TaskEventCursor | None = None,
    ) -> EventLogIntegrityResult: ...


def classify_task_error(error: BaseException | str) -> TaskErrorInfo:
    if isinstance(error, BaseException):
        name = type(error).__name__
        message = f"{name}: {error}"
    else:
        name = ""
        message = str(error or "")
    lowered = f"{name} {message}".lower()
    if "cancel" in lowered:
        category = TaskErrorClass.CANCELLED
    elif "timeout" in lowered or "deadline" in lowered:
        category = TaskErrorClass.TIMEOUT
    elif "permission" in lowered or "approval" in lowered:
        category = TaskErrorClass.PERMISSION
    elif "sandbox" in lowered:
        category = TaskErrorClass.SANDBOX
    elif "policy" in lowered or "denied" in lowered:
        category = TaskErrorClass.POLICY
    elif "provider" in lowered or "model" in lowered:
        category = TaskErrorClass.PROVIDER
    elif "tool" in lowered:
        category = TaskErrorClass.TOOL
    elif (
        "conflict" in lowered
        or "idempot" in lowered
        or "side effect" in lowered
        or "side-effect" in lowered
        or "replay" in lowered
        or "fence" in lowered
    ):
        category = TaskErrorClass.CONFLICT
    elif "transient" in lowered or "retry" in lowered:
        category = TaskErrorClass.TRANSIENT
    elif (
        isinstance(error, OSError)
        or "storage" in lowered
        or "disk" in lowered
        or "database" in lowered
        or "i/o error" in lowered
    ):
        category = TaskErrorClass.STORAGE
    elif "input" in lowered:
        category = TaskErrorClass.USER_INPUT
    else:
        category = TaskErrorClass.UNKNOWN
    return TaskErrorInfo(
        category=category,
        retryable=category in {
            TaskErrorClass.TIMEOUT,
            TaskErrorClass.PROVIDER,
            TaskErrorClass.TRANSIENT,
        },
        message=message,
    )


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values
        if (text := str(item).strip())
    ))


def _int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


__all__ = [
    "EventLogIntegrityResult",
    "RuntimeStateCommit",
    "SideEffectCommitPhase",
    "SideEffectCommitProtocolError",
    "SideEffectIdentity",
    "SideEffectIdempotencyCapability",
    "SideEffectSubmissionCertainty",
    "SideEffectReplayDecision",
    "SideEffectStatus",
    "TaskAttachment",
    "TaskCancelMode",
    "TaskContinuation",
    "TaskErrorClass",
    "TaskErrorInfo",
    "TaskEventCursor",
    "TaskEventCompactionResult",
    "TaskEventJournalPort",
    "TaskEventRetentionPolicy",
    "TaskEventSnapshot",
    "TaskRecoveryCheck",
    "TaskRecoveryDecision",
    "TaskRecoveryVerifierPort",
    "TaskResultLocation",
    "TaskSideEffectRecord",
    "TaskStatusTransition",
    "classify_task_error",
    "advance_side_effect_commit_phase",
    "evaluate_side_effect_replay",
]
