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
