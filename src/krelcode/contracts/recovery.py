"""Failure classification and bounded recovery contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class FailureClass(str, Enum):
    TRANSIENT_PROVIDER = "transient_provider"
    INVALID_ARGUMENTS = "invalid_arguments"
    MISSING_ENVIRONMENT = "missing_environment"
    POLICY_DENIED = "policy_denied"
    PERMISSION_REQUIRED = "permission_required"
    REPEATED_EXPLORATION = "repeated_exploration"
    NO_PROGRESS = "no_progress"
    SIDE_EFFECT_UNKNOWN = "side_effect_unknown"
    BUSINESS_GAP = "business_gap"
    STORAGE_UNAVAILABLE = "storage_unavailable"
    ACCEPTANCE_FAILED = "acceptance_failed"
    INTERNAL = "internal"


class Repairability(str, Enum):
    AUTO_RETRY = "auto_retry"
    REPAIR_AND_RETRY = "repair_and_retry"
    REPLAN = "replan"
    WAIT = "wait"
    USER_ACTION = "user_action"
    UNRECOVERABLE = "unrecoverable"


class RecoveryStrategy(str, Enum):
    BOUNDED_BACKOFF = "bounded_backoff"
    FIX_ARGUMENTS = "fix_arguments"
    REBUILD_ENVIRONMENT = "rebuild_environment"
    WAIT_FOR_PERMISSION = "wait_for_permission"
    WAIT_FOR_STORAGE = "wait_for_storage"
    REPLAN = "replan"
    NARROW_SCOPE = "narrow_scope"
    QUERY_SIDE_EFFECT = "query_side_effect"
    DELEGATE_VERIFICATION = "delegate_verification"
    ESCALATE = "escalate"
    FAIL = "fail"


@dataclass(frozen=True)
class RecoveryDecision:
    failure_class: FailureClass | str
    strategy: RecoveryStrategy | str
    repairability: Repairability | str
    reason: str
    retryable: bool = False
    requires_replan: bool = False
    requires_user: bool = False
    attempt: int = 0
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "failure_class", FailureClass(self.failure_class))
        object.__setattr__(
            self, "strategy", RecoveryStrategy(self.strategy))
        object.__setattr__(
            self, "repairability", Repairability(self.repairability))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        if not self.reason:
            raise ValueError("RecoveryDecision.reason 不能为空")
        object.__setattr__(self, "retryable", bool(self.retryable))
        object.__setattr__(
            self, "requires_replan", bool(self.requires_replan))
        object.__setattr__(
            self, "requires_user", bool(self.requires_user))
        object.__setattr__(self, "attempt", max(0, int(self.attempt)))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "failure_class": FailureClass(self.failure_class).value,
            "strategy": RecoveryStrategy(self.strategy).value,
            "repairability": Repairability(self.repairability).value,
            "reason": self.reason,
            "retryable": self.retryable,
            "requires_replan": self.requires_replan,
            "requires_user": self.requires_user,
            "attempt": self.attempt,
            "evidence": dict(self.evidence),
        }

    def to_error_envelope(
        self,
        *,
        side_effect_state: SideEffectState | str | None = None,
        origin_layer: ErrorLayer | str | None = None,
        owner_layer: ErrorLayer | str | None = None,
        error_code: str = "",
    ) -> "ErrorEnvelope":
        """Project an existing L2/L3 RecoveryDecision into ErrorEnvelope."""
        effect = (
            SideEffectState.NONE
            if side_effect_state is None
            else SideEffectState(side_effect_state)
        )
        strategy = RecoveryStrategy(self.strategy)
        action = _RECOVERY_STRATEGY_ACTION.get(
            strategy, ErrorAction.ESCALATE)
        if self.requires_user and action not in {
            ErrorAction.HUMAN, ErrorAction.FAIL_CLOSED,
        }:
            action = ErrorAction.HUMAN
        return build_error_envelope(
            self.failure_class,
            origin_layer=origin_layer,
            owner_layer=owner_layer,
            action=action,
            error_code=error_code or f"recovery:{strategy.value}",
            side_effect_state=effect,
            retryable=(
                self.retryable
                and action not in {
                    ErrorAction.HUMAN, ErrorAction.FAIL_CLOSED,
                }
            ),
            attempt=self.attempt,
            evidence=self.evidence,
            reason=self.reason,
        )




class ErrorLayer(str, Enum):
    """Five-level error responsibility ladder (L1 tools .. L5 system)."""

    L1_TOOL = "l1_tool"
    L2_STEP = "l2_step"
    L3_LOOP = "l3_loop"
    L4_WORKFLOW = "l4_workflow"
    L5_SYSTEM = "l5_system"


class ErrorAction(str, Enum):
    RETRY = "retry"
    REPAIR = "repair"
    REPLAN = "replan"
    FALLBACK = "fallback"
    WAIT = "wait"
    ESCALATE = "escalate"
    HUMAN = "human"
    FAIL_CLOSED = "fail_closed"


class SideEffectState(str, Enum):
    NONE = "none"
    PENDING = "pending"
    COMMITTED = "committed"
    UNKNOWN = "unknown"


_FAILURE_OWNER: Mapping[FailureClass, tuple[ErrorLayer, ErrorAction]] = (
    MappingProxyType({
        FailureClass.TRANSIENT_PROVIDER: (
            ErrorLayer.L2_STEP, ErrorAction.RETRY),
        FailureClass.INVALID_ARGUMENTS: (
            ErrorLayer.L1_TOOL, ErrorAction.REPAIR),
        FailureClass.MISSING_ENVIRONMENT: (
            ErrorLayer.L2_STEP, ErrorAction.REPAIR),
        FailureClass.POLICY_DENIED: (
            ErrorLayer.L1_TOOL, ErrorAction.FAIL_CLOSED),
        FailureClass.PERMISSION_REQUIRED: (
            ErrorLayer.L1_TOOL, ErrorAction.WAIT),
        FailureClass.REPEATED_EXPLORATION: (
            ErrorLayer.L3_LOOP, ErrorAction.REPLAN),
        FailureClass.NO_PROGRESS: (
            ErrorLayer.L3_LOOP, ErrorAction.ESCALATE),
        FailureClass.SIDE_EFFECT_UNKNOWN: (
            ErrorLayer.L1_TOOL, ErrorAction.HUMAN),
        FailureClass.BUSINESS_GAP: (
            ErrorLayer.L4_WORKFLOW, ErrorAction.ESCALATE),
        FailureClass.STORAGE_UNAVAILABLE: (
            ErrorLayer.L5_SYSTEM, ErrorAction.FAIL_CLOSED),
        FailureClass.ACCEPTANCE_FAILED: (
            ErrorLayer.L4_WORKFLOW, ErrorAction.REPAIR),
        FailureClass.INTERNAL: (
            ErrorLayer.L5_SYSTEM, ErrorAction.FAIL_CLOSED),
    })
)

_RECOVERY_STRATEGY_ACTION: Mapping[RecoveryStrategy, ErrorAction] = (
    MappingProxyType({
        RecoveryStrategy.BOUNDED_BACKOFF: ErrorAction.RETRY,
        RecoveryStrategy.FIX_ARGUMENTS: ErrorAction.REPAIR,
        RecoveryStrategy.REBUILD_ENVIRONMENT: ErrorAction.REPAIR,
        RecoveryStrategy.WAIT_FOR_PERMISSION: ErrorAction.WAIT,
        RecoveryStrategy.WAIT_FOR_STORAGE: ErrorAction.WAIT,
        RecoveryStrategy.REPLAN: ErrorAction.REPLAN,
        RecoveryStrategy.NARROW_SCOPE: ErrorAction.REPLAN,
        RecoveryStrategy.QUERY_SIDE_EFFECT: ErrorAction.HUMAN,
        RecoveryStrategy.DELEGATE_VERIFICATION: ErrorAction.ESCALATE,
        RecoveryStrategy.ESCALATE: ErrorAction.ESCALATE,
        RecoveryStrategy.FAIL: ErrorAction.FAIL_CLOSED,
    })
)

_ACTION_REPAIRABILITY: Mapping[ErrorAction, Repairability] = MappingProxyType({
    ErrorAction.RETRY: Repairability.AUTO_RETRY,
    ErrorAction.REPAIR: Repairability.REPAIR_AND_RETRY,
    ErrorAction.FALLBACK: Repairability.AUTO_RETRY,
    ErrorAction.REPLAN: Repairability.REPLAN,
    ErrorAction.WAIT: Repairability.WAIT,
    ErrorAction.HUMAN: Repairability.USER_ACTION,
    ErrorAction.ESCALATE: Repairability.REPLAN,
    ErrorAction.FAIL_CLOSED: Repairability.UNRECOVERABLE,
})


def failure_owner(
    failure_class: FailureClass | str,
    *,
    side_effect_state: SideEffectState | str = SideEffectState.NONE,
) -> tuple[ErrorLayer, ErrorAction]:
    """Return the single responsible layer/action for one failure class.

    Committed or unknown external side effects can never be auto-retried;
    unknown outcomes always require human reconciliation.
    """
    resolved = FailureClass(failure_class)
    effect = SideEffectState(side_effect_state)
    layer, action = _FAILURE_OWNER[resolved]
    if effect in {SideEffectState.COMMITTED, SideEffectState.UNKNOWN}:
        return layer, (
            ErrorAction.HUMAN
            if effect is SideEffectState.UNKNOWN else ErrorAction.ESCALATE
        )
    return layer, action


@dataclass(frozen=True)
class ErrorEnvelope:
    """Layer-owned error contract propagated across L1..L5 boundaries.

    Lower layers report facts; exactly one owner layer owns recovery/retry.
    Safety invariants reject any retry after a committed/unknown side effect.
    """

    layer: ErrorLayer | str
    owner_layer: ErrorLayer | str
    failure_class: FailureClass | str
    action: ErrorAction | str
    error_code: str = ""
    side_effect_state: SideEffectState | str = SideEffectState.NONE
    retryable: bool = False
    repairability: Repairability | str = Repairability.UNRECOVERABLE
    attempt: int = 0
    retry_budget_remaining: int = 0
    deadline_at: float | None = None
    cause_chain: tuple[str, ...] = ()
    correlation: Mapping[str, object] = field(default_factory=dict)
    evidence: Mapping[str, object] = field(default_factory=dict)
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "layer", ErrorLayer(self.layer))
        object.__setattr__(self, "owner_layer", ErrorLayer(self.owner_layer))
        object.__setattr__(
            self, "failure_class", FailureClass(self.failure_class))
        object.__setattr__(self, "action", ErrorAction(self.action))
        object.__setattr__(
            self, "side_effect_state", SideEffectState(self.side_effect_state))
        object.__setattr__(
            self, "repairability", Repairability(self.repairability))
        object.__setattr__(self, "error_code", str(self.error_code or "").strip())
        object.__setattr__(self, "retryable", bool(self.retryable))
        object.__setattr__(self, "attempt", max(0, int(self.attempt)))
        object.__setattr__(
            self, "retry_budget_remaining",
            max(0, int(self.retry_budget_remaining)))
        if self.deadline_at is not None:
            object.__setattr__(self, "deadline_at", float(self.deadline_at))
        object.__setattr__(
            self, "cause_chain",
            tuple(str(item) for item in self.cause_chain if str(item)))
        object.__setattr__(
            self, "correlation", MappingProxyType(dict(self.correlation)))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        if self.side_effect_state in {
            SideEffectState.COMMITTED, SideEffectState.UNKNOWN,
        }:
            if self.retryable or self.action is ErrorAction.RETRY:
                raise ValueError(
                    "side effect committed/unknown cannot be auto-retryable")
        if self.retryable and self.retry_budget_remaining <= 0:
            # A retry flag without budget is still allowed at construction
            # when callers have a global budget; but the owner must track it.

            pass

    def to_dict(self) -> dict[str, object]:
        return {
            "layer": ErrorLayer(self.layer).value,
            "owner_layer": ErrorLayer(self.owner_layer).value,
            "failure_class": FailureClass(self.failure_class).value,
            "action": ErrorAction(self.action).value,
            "error_code": self.error_code,
            "side_effect_state": SideEffectState(self.side_effect_state).value,
            "retryable": self.retryable,
            "repairability": Repairability(self.repairability).value,
            "attempt": self.attempt,
            "retry_budget_remaining": self.retry_budget_remaining,
            "deadline_at": self.deadline_at,
            "cause_chain": list(self.cause_chain),
            "correlation": dict(self.correlation),
            "evidence": dict(self.evidence),
            "reason": self.reason,
        }

    def escalated(
        self,
        *,
        layer: ErrorLayer | str,
        action: ErrorAction | str,
        reason: str = "",
        side_effect_state: SideEffectState | str | None = None,
    ) -> "ErrorEnvelope":
        """Create an explicit cross-layer escalation preserving cause chain."""
        step = (
            f"{ErrorLayer(self.layer).value}:"
            f"{FailureClass(self.failure_class).value}:{self.error_code}"
        )
        return ErrorEnvelope(
            layer=layer,
            owner_layer=layer,
            failure_class=self.failure_class,
            action=action,
            error_code=self.error_code,
            side_effect_state=(
                self.side_effect_state
                if side_effect_state is None else side_effect_state),
            retryable=False,
            repairability=Repairability.REPLAN,
            attempt=self.attempt,
            retry_budget_remaining=self.retry_budget_remaining,
            deadline_at=self.deadline_at,
            cause_chain=(*self.cause_chain, step),
            correlation=self.correlation,
            evidence=self.evidence,
            reason=reason or self.reason,
        )


def build_error_envelope(
    failure_class: FailureClass | str,
    *,
    origin_layer: ErrorLayer | str | None = None,
    owner_layer: ErrorLayer | str | None = None,
    action: ErrorAction | str | None = None,
    error_code: str = "",
    side_effect_state: SideEffectState | str = SideEffectState.NONE,
    retryable: bool | None = None,
    attempt: int = 0,
    retry_budget_remaining: int = 0,
    deadline_at: float | None = None,
    cause_chain: tuple[str, ...] = (),
    correlation: Mapping[str, object] | None = None,
    evidence: Mapping[str, object] | None = None,
    reason: str = "",
) -> ErrorEnvelope:
    resolved_class = FailureClass(failure_class)
    effect = SideEffectState(side_effect_state)
    default_layer, default_action = failure_owner(
        resolved_class, side_effect_state=effect)
    resolved_origin = (
        ErrorLayer(origin_layer) if origin_layer is not None else default_layer)
    resolved_owner = (
        ErrorLayer(owner_layer) if owner_layer is not None else default_layer)
    resolved_action = (
        ErrorAction(action) if action is not None else default_action)
    if effect is SideEffectState.UNKNOWN:
        resolved_action = ErrorAction.HUMAN
    elif effect is SideEffectState.COMMITTED and (
        resolved_action is ErrorAction.RETRY
    ):
        resolved_action = ErrorAction.ESCALATE
    if retryable is None:
        retryable = (
            resolved_action is ErrorAction.RETRY
            and effect in {SideEffectState.NONE, SideEffectState.PENDING}
        )
    if effect in {SideEffectState.COMMITTED, SideEffectState.UNKNOWN}:
        retryable = False
    return ErrorEnvelope(
        layer=resolved_origin,
        owner_layer=resolved_owner,
        failure_class=resolved_class,
        action=resolved_action,
        error_code=error_code or resolved_class.value,
        side_effect_state=effect,
        retryable=retryable,
        repairability=_ACTION_REPAIRABILITY[resolved_action],
        attempt=attempt,
        retry_budget_remaining=retry_budget_remaining,
        deadline_at=deadline_at,
        cause_chain=cause_chain,
        correlation=correlation or {},
        evidence=evidence or {},
        reason=reason,
    )




class SystemIncidentMode(str, Enum):
    """Global L5 incident mode governing admission and auto-retry."""

    NORMAL = "normal"
    DEGRADED = "degraded"
    DRAINING = "draining"
    MANUAL = "manual"
    RECOVERING = "recovering"
    FAIL_CLOSED = "fail_closed"


class IncidentTransitionError(ValueError):
    """An illegal global incident state transition was requested."""


@dataclass(frozen=True)
class SystemIncidentSnapshot:
    mode: SystemIncidentMode | str
    reason: str = ""
    allow_new_admissions: bool = True
    suppress_auto_retry: bool = False

    def __post_init__(self) -> None:
        mode = SystemIncidentMode(self.mode)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "allow_new_admissions",
            bool(self.allow_new_admissions))
        object.__setattr__(
            self, "suppress_auto_retry",
            bool(self.suppress_auto_retry))

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": SystemIncidentMode(self.mode).value,
            "reason": self.reason,
            "allow_new_admissions": self.allow_new_admissions,
            "suppress_auto_retry": self.suppress_auto_retry,
        }


_INCIDENT_TRANSITIONS: Mapping[
    SystemIncidentMode, frozenset[SystemIncidentMode]
] = MappingProxyType({
    SystemIncidentMode.NORMAL: frozenset({
        SystemIncidentMode.DEGRADED,
        SystemIncidentMode.DRAINING,
        SystemIncidentMode.MANUAL,
        SystemIncidentMode.FAIL_CLOSED,
    }),
    SystemIncidentMode.DEGRADED: frozenset({
        SystemIncidentMode.NORMAL,
        SystemIncidentMode.DRAINING,
        SystemIncidentMode.MANUAL,
        SystemIncidentMode.FAIL_CLOSED,
    }),
    SystemIncidentMode.DRAINING: frozenset({
        SystemIncidentMode.MANUAL,
        SystemIncidentMode.RECOVERING,
        SystemIncidentMode.FAIL_CLOSED,
    }),
    SystemIncidentMode.MANUAL: frozenset({
        SystemIncidentMode.RECOVERING,
        SystemIncidentMode.FAIL_CLOSED,
    }),
    SystemIncidentMode.RECOVERING: frozenset({
        SystemIncidentMode.NORMAL,
        SystemIncidentMode.FAIL_CLOSED,
    }),
    SystemIncidentMode.FAIL_CLOSED: frozenset({
        SystemIncidentMode.RECOVERING,
    }),
})

def incident_transition_allowed(
    current: SystemIncidentMode | str,
    target: SystemIncidentMode | str,
) -> bool:
    source = SystemIncidentMode(current)
    destination = SystemIncidentMode(target)
    return (
        source is destination
        or destination in _INCIDENT_TRANSITIONS[source]
    )

def system_incident_snapshot(
    mode: SystemIncidentMode | str,
    reason: str = "",
) -> SystemIncidentSnapshot:
    resolved = SystemIncidentMode(mode)
    return SystemIncidentSnapshot(
        mode=resolved,
        reason=reason,
        allow_new_admissions=resolved in {
            SystemIncidentMode.NORMAL,
            SystemIncidentMode.DEGRADED,
        },
        suppress_auto_retry=resolved in {
            SystemIncidentMode.MANUAL,
            SystemIncidentMode.RECOVERING,
            SystemIncidentMode.FAIL_CLOSED,
        },
    )

class SagaStatus(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    COMPENSATING = "compensating"
    COMPLETED = "completed"
    COMPENSATED = "compensated"
    FAILED = "failed"
    CANCELLED = "cancelled"
    COMPENSATION_FAILED = "compensation_failed"

class SagaStepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    COMPENSATING = "compensating"
    COMPENSATED = "compensated"
    COMPENSATION_FAILED = "compensation_failed"
    SKIPPED = "skipped"

_SAGA_TERMINAL = frozenset({
    SagaStatus.COMPLETED,
    SagaStatus.COMPENSATED,
    SagaStatus.FAILED,
    SagaStatus.CANCELLED,
    SagaStatus.COMPENSATION_FAILED,
})

@dataclass(frozen=True)
class SagaStep:
    step_id: str
    name: str = ""
    status: SagaStepStatus | str = SagaStepStatus.PENDING
    attempts: int = 0
    max_attempts: int = 1
    compensation_attempts: int = 0
    compensation_max_attempts: int = 1
    idempotency_key: str = ""
    compensation_idempotency_key: str = ""
    error: str = ""
    result_digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        step_id = str(self.step_id or "").strip()
        if not step_id:
            raise ValueError("SagaStep.step_id 不能为空")
        object.__setattr__(self, "step_id", step_id)
        object.__setattr__(
            self, "name", str(self.name or step_id).strip())
        object.__setattr__(self, "status", SagaStepStatus(self.status))
        object.__setattr__(
            self, "attempts", max(0, int(self.attempts)))
        object.__setattr__(
            self, "max_attempts", max(1, int(self.max_attempts)))
        object.__setattr__(
            self,
            "compensation_attempts",
            max(0, int(self.compensation_attempts)),
        )
        object.__setattr__(
            self,
            "compensation_max_attempts",
            max(1, int(self.compensation_max_attempts)),
        )
        for name in (
            "idempotency_key", "compensation_idempotency_key",
            "error", "result_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "step_id": self.step_id,
            "name": self.name,
            "status": SagaStepStatus(self.status).value,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "compensation_attempts": self.compensation_attempts,
            "compensation_max_attempts": self.compensation_max_attempts,
            "idempotency_key": self.idempotency_key,
            "compensation_idempotency_key": (
                self.compensation_idempotency_key),
            "error": self.error,
            "result_digest": self.result_digest,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "SagaStep":
        metadata = raw.get("metadata")
        return cls(
            step_id=str(raw.get("step_id") or ""),
            name=str(raw.get("name") or ""),
            status=str(raw.get("status") or "pending"),
            attempts=int(str(raw.get("attempts") or 0)),
            max_attempts=max(1, int(str(raw.get("max_attempts") or 1))),
            compensation_attempts=int(
                str(raw.get("compensation_attempts") or 0)),
            compensation_max_attempts=max(
                1, int(str(raw.get("compensation_max_attempts") or 1))),
            idempotency_key=str(raw.get("idempotency_key") or ""),
            compensation_idempotency_key=str(
                raw.get("compensation_idempotency_key") or ""),
            error=str(raw.get("error") or ""),
            result_digest=str(raw.get("result_digest") or ""),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )

@dataclass(frozen=True)
class SagaLogEntry:
    sequence: int
    event_type: str
    saga_id: str
    step_id: str = ""
    timestamp: float = 0.0
    details: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "sequence", max(1, int(self.sequence)))
        for name in ("event_type", "saga_id", "step_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.event_type or not self.saga_id:
            raise ValueError("SagaLogEntry 缺少 event_type/saga_id")
        object.__setattr__(
            self, "timestamp", max(0.0, float(self.timestamp)))
        object.__setattr__(
            self, "details", MappingProxyType(dict(self.details)))

    def to_dict(self) -> dict[str, object]:
        return {
            "sequence": self.sequence,
            "event_type": self.event_type,
            "saga_id": self.saga_id,
            "step_id": self.step_id,
            "timestamp": self.timestamp,
            "details": dict(self.details),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "SagaLogEntry":
        details = raw.get("details")
        return cls(
            sequence=int(str(raw.get("sequence") or 1)),
            event_type=str(raw.get("event_type") or ""),
            saga_id=str(raw.get("saga_id") or ""),
            step_id=str(raw.get("step_id") or ""),
            timestamp=float(str(raw.get("timestamp") or 0.0)),
            details=details if isinstance(details, Mapping) else {},
        )


@dataclass(frozen=True)
class SagaInstance:
    saga_id: str
    task_id: str = ""
    status: SagaStatus | str = SagaStatus.CREATED
    steps: tuple[SagaStep, ...] = ()
    log: tuple[SagaLogEntry, ...] = ()
    current_step_index: int = 0
    error: str = ""
    version: int = 1
    created_at: float = 0.0
    updated_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        saga_id = str(self.saga_id or "").strip()
        if not saga_id:
            raise ValueError("SagaInstance.saga_id 不能为空")
        object.__setattr__(self, "saga_id", saga_id)
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(self, "status", SagaStatus(self.status))
        object.__setattr__(self, "steps", tuple(self.steps))
        object.__setattr__(self, "log", tuple(self.log))
        object.__setattr__(
            self, "current_step_index",
            max(0, int(self.current_step_index)),
        )
        object.__setattr__(self, "error", str(self.error or "").strip())
        object.__setattr__(self, "version", max(1, int(self.version)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def terminal(self) -> bool:
        return SagaStatus(self.status) in _SAGA_TERMINAL

    @property
    def completed_step_ids(self) -> tuple[str, ...]:
        return tuple(
            step.step_id for step in self.steps
            if SagaStepStatus(step.status) is SagaStepStatus.COMPLETED)

    def step(self, step_id: str) -> SagaStep | None:
        return next(
            (step for step in self.steps if step.step_id == step_id), None)

    def to_dict(self) -> dict[str, object]:
        return {
            "saga_id": self.saga_id,
            "task_id": self.task_id,
            "status": SagaStatus(self.status).value,
            "steps": [step.to_dict() for step in self.steps],
            "log": [entry.to_dict() for entry in self.log],
            "current_step_index": self.current_step_index,
            "error": self.error,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "SagaInstance":
        raw_steps = raw.get("steps")
        raw_log = raw.get("log")
        metadata = raw.get("metadata")
        return cls(
            saga_id=str(raw.get("saga_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            status=str(raw.get("status") or "created"),
            steps=tuple(
                SagaStep.from_mapping(item)
                for item in (raw_steps if isinstance(raw_steps, list) else ())
                if isinstance(item, Mapping)
            ),
            log=tuple(
                SagaLogEntry.from_mapping(item)
                for item in (raw_log if isinstance(raw_log, list) else ())
                if isinstance(item, Mapping)
            ),
            current_step_index=int(
                str(raw.get("current_step_index") or 0)),
            error=str(raw.get("error") or ""),
            version=max(1, int(str(raw.get("version") or 1))),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )




__all__ = [
    "SagaInstance",
    "SagaLogEntry",
    "SagaStatus",
    "SagaStep",
    "SagaStepStatus",
    "ErrorAction",
    "ErrorEnvelope",
    "ErrorLayer",
    "FailureClass",
    "IncidentTransitionError",
    "RecoveryDecision",
    "RecoveryStrategy",
    "Repairability",
    "SideEffectState",
    "SystemIncidentMode",
    "SystemIncidentSnapshot",
    "build_error_envelope",
    "failure_owner",
    "incident_transition_allowed",
    "system_incident_snapshot",
]
