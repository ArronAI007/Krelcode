"""Recovery preflight for durable tasks resumed into a live Harness."""

from __future__ import annotations

import hashlib
import inspect
import json
from typing import (
    Any,
    Awaitable,
    Callable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
)

from pathlib import Path
from krelcode.core.layout import WorkspaceLayout
from krelcode.decision.agent.context.context_checkpoint_workspace import workspace_fingerprint
from krelcode.decision.agent.turn.entry.steering_runtime import project_recovery_directives
from krelcode.contracts.application import TaskBudget
from krelcode.contracts.directives import DirectiveStatus, TaskDirective
from krelcode.contracts.plan import PlanApprovalStatus, PlanControlMode
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.tool import ToolContext
from krelcode.contracts.task_lifecycle import TaskRecoveryCheck
from krelcode.contracts.task_lifecycle import TaskContinuation, TaskRecoveryDecision
from krelcode.contracts.side_effects_derivation import evaluate_side_effect_replay


class _RecoveryLoopPort(Protocol):
    @property
    def tool_context(self) -> ToolContext: ...

    @property
    def services(self) -> _RecoveryServicesPort: ...

    @property
    def prompt_profile_resolution(
        self,
    ) -> Optional[_ReleaseResolutionPort]: ...


class _ToolRegistryPort(Protocol):
    def names(self) -> Sequence[str]: ...


class _RecoveryCoreServicesPort(Protocol):
    @property
    def registry(self) -> _ToolRegistryPort: ...


class _RecoveryServicesPort(Protocol):
    @property
    def core(self) -> _RecoveryCoreServicesPort: ...


class _ReleaseResolutionPort(Protocol):
    @property
    def release_id(self) -> str: ...

    @property
    def release_hash(self) -> str: ...


ResourceVerifier = Callable[
    [tuple[str, ...]],
    Mapping[str, object] | Awaitable[Mapping[str, object]],
]


class SessionTaskRecoveryVerifier:
    """Reject stale, unauthorized or exhausted task continuations."""

    def __init__(
        self,
        loop: _RecoveryLoopPort,
        *,
        resource_verifier: Optional[ResourceVerifier] = None,
    ) -> None:
        self.loop = loop
        self.resource_verifier = resource_verifier

    async def verify(
        self,
        task: object,
        state: object,
        continuation: Optional[TaskContinuation],
    ) -> TaskRecoveryDecision:
        if not isinstance(task, RuntimeTask) or not isinstance(
            state, RuntimeTaskState
        ):
            return TaskRecoveryDecision(
                allowed=False,
                checks=(TaskRecoveryCheck(
                    code="contract",
                    passed=False,
                    reason="recovery verifier received invalid task state",
                ),),
            )
        checks = [
            TaskRecoveryCheck(
                code="objective",
                passed=bool(task.application.goal.strip()),
                reason=(
                    "" if task.application.goal.strip()
                    else "task objective is empty"
                ),
            ),
            TaskRecoveryCheck(
                code="continuation",
                passed=continuation is not None,
                reason=(
                    "" if continuation is not None
                    else "continuation envelope is missing"
                ),
            ),
        ]
        if continuation is None:
            return TaskRecoveryDecision(
                allowed=False,
                checks=tuple(checks),
                requires_user=True,
            )
        continuation = project_recovery_directives(continuation)
        checks.append(TaskRecoveryCheck(
            code="objective.match",
            passed=(
                not continuation.objective
                or continuation.objective == task.application.goal
            ),
            reason=(
                "" if (
                    not continuation.objective
                    or continuation.objective == task.application.goal
                ) else "continuation objective no longer matches task"
            ),
        ))
        current_permission = ""
        tool_context = self.loop.tool_context
        current_permission = tool_context.runtime.permission_mode.value
        checks.append(TaskRecoveryCheck(
            code="permission",
            passed=(
                not continuation.permission_mode
                or not current_permission
                or continuation.permission_mode == current_permission
            ),
            reason=(
                "" if (
                    not continuation.permission_mode
                    or not current_permission
                    or continuation.permission_mode == current_permission
                ) else (
                    "permission mode changed: "
                    f"{continuation.permission_mode} -> {current_permission}"
                )
            ),
        ))
        workspace_root = tool_context.workspace_root
        if workspace_root is not None:
            current_workspace = workspace_fingerprint(
                workspace_root).as_dict()
            checks.append(TaskRecoveryCheck(
                code="workspace",
                passed=_workspace_compatible(
                    continuation.workspace_version, current_workspace),
                reason=(
                    "" if _workspace_compatible(
                        continuation.workspace_version, current_workspace)
                    else "workspace changed since continuation was captured"
                ),
                evidence={
                    "before": dict(continuation.workspace_version),
                    "current": current_workspace,
                },
            ))
        checks.append(TaskRecoveryCheck(
            code="budget",
            passed=_budget_remaining(continuation.remaining_budget),
            reason=(
                "" if _budget_remaining(continuation.remaining_budget)
                else "remaining task budget is exhausted"
            ),
        ))
        checks.append(self._steering_check(continuation))
        checks.append(self._plan_check(continuation))
        checks.extend(self._identity_checks(task, state, continuation))
        checks.append(await self._resource_check(continuation))
        replay = evaluate_side_effect_replay(state.side_effects)
        checks.append(TaskRecoveryCheck(
            code="side_effects",
            passed=replay.allowed,
            reason=(
                replay.reason
                if not replay.allowed
                else (
                    f"{len(state.side_effects)} side effect attempt(s) retained"
                    if state.side_effects else ""
                )
            ),
            evidence={
                "effect_ids": [
                    item.effect_id for item in state.side_effects
                ],
                "replay": replay.to_dict(),
            },
        ))
        checks.append(_side_effect_confirmation_check(state))
        failed = [item for item in checks if not item.passed]
        requires_user = any(
            item.code in {
                "permission",
                "workspace",
                "side_effects",
                "side_effects.confirmation",
                "steering",
                "plan",
                "environment",
                "harness_release",
                "agent_contract",
                "tool_catalog",
                "resources",
            }
            for item in failed)
        return TaskRecoveryDecision(
            allowed=not failed,
            checks=tuple(checks),
            requires_user=requires_user,
            continuation=continuation,
            metadata={
                "waiting_items": list(continuation.waiting_items),
                "failed_attempts": list(continuation.failed_attempts),
            },
        )

    def _steering_check(
        self,
        continuation: TaskContinuation,
    ) -> TaskRecoveryCheck:
        try:
            directives = [
                TaskDirective.from_mapping(raw)
                for raw in continuation.directives
            ]
        except (TypeError, ValueError) as exc:
            return TaskRecoveryCheck(
                code="steering",
                passed=False,
                reason=f"pending steering directive is invalid: {exc}",
            )
        pending = [
            item for item in directives
            if item.status is DirectiveStatus.PENDING
        ]
        unresolved_controls = [
            item for item in pending
            if item.kind in {"pause_task", "cancel_task"}
        ]
        if unresolved_controls:
            return TaskRecoveryCheck(
                code="steering",
                passed=False,
                reason=(
                    "pending task-control directives require explicit "
                    "user confirmation before recovery"),
                evidence={
                    "control_ids": [
                        item.directive_id for item in unresolved_controls
                    ],
                },
            )
        return TaskRecoveryCheck(
            code="steering",
            passed=True,
            reason=(
                f"{len(pending)} pending directive(s) will replay at a safe point"
                if pending else ""
            ),
            evidence={
                "pending_ids": [item.directive_id for item in pending],
                "applied_ids": [
                    item.directive_id for item in directives
                    if item.status is DirectiveStatus.APPLIED
                ],
            },
        )

    def _plan_check(
        self,
        continuation: TaskContinuation,
    ) -> TaskRecoveryCheck:
        if not continuation.plan:
            return TaskRecoveryCheck(code="plan", passed=True)
        try:
            control = PlanControl.from_mapping(continuation.plan)
        except (TypeError, ValueError) as exc:
            return TaskRecoveryCheck(
                code="plan",
                passed=False,
                reason=f"persisted plan is invalid: {exc}",
            )
        approval = PlanApprovalStatus(control.approval)
        if approval is PlanApprovalStatus.PENDING:
            return TaskRecoveryCheck(
                code="plan",
                passed=False,
                reason="persisted plan still requires human approval",
                evidence=control.as_dict(),
            )
        if approval is PlanApprovalStatus.CANCELLED:
            return TaskRecoveryCheck(
                code="plan",
                passed=False,
                reason="persisted plan approval was cancelled",
                evidence=control.as_dict(),
            )
        current = self.loop.tool_context.plan_control
        expected_revision = control.revision.revision_id
        current_revision = (
            current.revision.revision_id
            if isinstance(current, PlanControl) else "")
        if (
            current_revision
            and expected_revision
            and current_revision != expected_revision
        ):
            return TaskRecoveryCheck(
                code="plan",
                passed=False,
                reason=(
                    "live plan revision changed after continuation: "
                    f"{expected_revision} -> {current_revision}"),
            )
        if (
            PlanControlMode(control.mode) is PlanControlMode.PLAN_MODE
            and approval is PlanApprovalStatus.NONE
        ):
            return TaskRecoveryCheck(
                code="plan",
                passed=False,
                reason="plan-mode continuation has no approval decision",
                evidence=control.as_dict(),
            )
        return TaskRecoveryCheck(
            code="plan",
            passed=True,
            evidence={
                "revision_id": expected_revision,
                "approval": approval.value,
            },
        )

    def _identity_checks(
        self,
        task: RuntimeTask,
        state: RuntimeTaskState,
        continuation: TaskContinuation,
    ) -> tuple[TaskRecoveryCheck, ...]:
        metadata = continuation.metadata
        resolution = self.loop.prompt_profile_resolution
        return (
            _match_check(
                "environment",
                str(metadata.get("environment_digest") or ""),
                _current_environment_digest(self.loop)
                or state.environment_digest,
                "environment digest changed after continuation",
            ),
            _match_check(
                "harness_release",
                str(metadata.get("harness_release_id") or ""),
                str(resolution.release_id if resolution is not None else ""),
                "Harness release changed after continuation",
            ),
            _match_check(
                "harness_release",
                str(metadata.get("harness_release_hash") or ""),
                str(resolution.release_hash if resolution is not None else ""),
                "Harness release hash changed after continuation",
            ),
            _contract_check(task, metadata),
            _match_check(
                "tool_catalog",
                str(metadata.get("tool_catalog_digest") or ""),
                _current_tool_catalog_digest(
                    self.loop,
                    strict=(
                        int(str(metadata.get(
                            "tool_catalog_fingerprint_version") or 1))
                        >= 2
                    ),
                ),
                "tool catalog changed after continuation",
            ),
        )

    async def _resource_check(
        self,
        continuation: TaskContinuation,
    ) -> TaskRecoveryCheck:
        resources = tuple(
            item for item in continuation.active_resources
            if not item.startswith("side-effect:")
        )
        if not resources:
            return TaskRecoveryCheck(code="resources", passed=True)
        if self.resource_verifier is None:
            return TaskRecoveryCheck(
                code="resources",
                passed=False,
                reason=(
                    "active background resources cannot be verified: "
                    + ", ".join(resources)),
                evidence={"resources": list(resources)},
            )
        result = self.resource_verifier(resources)
        if inspect.isawaitable(result):
            result = await result
        return _resource_result_check(resources, result)


def _workspace_compatible(
    before: object,
    current: object,
) -> bool:
    if not isinstance(before, Mapping) or not before:
        return True
    if not isinstance(current, Mapping):
        return False
    for key in ("head", "status_digest", "tree_digest"):
        expected = str(before.get(key) or "")
        actual = str(current.get(key) or "")
        if expected and actual and expected != actual:
            return False
    return True


def _match_check(
    code: str,
    expected: str,
    current: str,
    reason: str,
) -> TaskRecoveryCheck:
    if not expected or not current or expected == current:
        return TaskRecoveryCheck(
            code=code,
            passed=True,
            evidence={"expected": expected, "current": current},
        )
    return TaskRecoveryCheck(
        code=code,
        passed=False,
        reason=reason,
        evidence={"expected": expected, "current": current},
    )


def _contract_check(
    task: RuntimeTask,
    metadata: Mapping[str, object],
) -> TaskRecoveryCheck:
    expected = str(metadata.get("agent_contract_hash") or "")
    current = str(
        task.agent_contract.contract_hash
        if task.agent_contract is not None else "")
    return _match_check(
        "agent_contract",
        expected,
        current,
        "Agent Contract changed after continuation",
    )


def _current_environment_digest(loop: _RecoveryLoopPort) -> str:
    environment = loop.tool_context.environment
    return environment.digest if environment is not None else ""


def _current_tool_catalog_digest(
    loop: _RecoveryLoopPort,
    *,
    strict: bool,
) -> str:
    registry = loop.services.core.registry
    digest = getattr(registry, "catalog_digest", None)
    if strict and callable(digest):
        return str(digest())
    value = tuple(sorted(str(item) for item in registry.names()))
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _resource_result_check(
    resources: Sequence[str],
    result: Mapping[str, object],
) -> TaskRecoveryCheck:
    raw_existing = result.get("existing")
    existing = {
        str(item) for item in raw_existing
        if str(item).strip()
    } if isinstance(raw_existing, (list, tuple, set)) else set()
    raw_missing = result.get("missing")
    missing = (
        {str(item) for item in raw_missing}
        if isinstance(raw_missing, (list, tuple, set))
        else {str(item) for item in raw_missing}
        if isinstance(raw_missing, Mapping)
        else set()
    )
    raw_unknown = result.get("unknown")
    unknown = (
        {str(item) for item in raw_unknown}
        if isinstance(raw_unknown, (list, tuple, set))
        else set()
    )
    details = result.get("details")
    detail_map = details if isinstance(details, Mapping) else {}
    for resource in resources:
        if resource in existing or resource in missing:
            continue
        if resource in unknown:
            continue
        raw = result.get(resource)
        if raw is None:
            raw = detail_map.get(resource)
        if isinstance(raw, bool):
            (existing if raw else missing).add(resource)
        elif isinstance(raw, Mapping):
            available = raw.get(
                "available", raw.get("exists", raw.get("status") == "running"))
            (existing if available else missing).add(resource)
        else:
            unknown.add(resource)
    unresolved = sorted(missing | unknown)
    return TaskRecoveryCheck(
        code="resources",
        passed=not unresolved,
        reason=(
            "active resources no longer exist: " + ", ".join(unresolved)
            if unresolved else ""
        ),
        evidence={
            "existing": sorted(existing),
            "missing": sorted(missing),
            "unknown": sorted(unknown),
        },
    )


def _side_effect_confirmation_check(
    state: RuntimeTaskState,
) -> TaskRecoveryCheck:
    unresolved = [
        effect.effect_id for effect in state.side_effects
        if (
            effect.status in {
                "pending",
                "unknown",
                "committed",
            }
            and not _side_effect_confirmed(effect)
        )
    ]
    return TaskRecoveryCheck(
        code="side_effects.confirmation",
        passed=not unresolved,
        reason=(
            "unresolved external side effects require explicit confirmation: "
            + ", ".join(unresolved)
            if unresolved else ""
        ),
        evidence={"effect_ids": unresolved},
    )


def _side_effect_confirmed(effect: object) -> bool:
    preflight = getattr(effect, "preflight", {})
    if isinstance(preflight, Mapping) and preflight.get("confirmed") is True:
        return True
    authoritative = getattr(effect, "authoritative_result", {})
    if (
        isinstance(authoritative, Mapping)
        and authoritative.get("confirmed") is True
    ):
        return True
    return False


def _budget_remaining(budget: TaskBudget) -> bool:
    limited = (
        budget.max_steps,
        budget.max_tokens,
        budget.timeout_seconds,
        budget.max_cost_usd,
        budget.max_tool_calls,
        budget.max_high_risk_actions,
    )
    if all(value is None for value in limited):
        return True
    return any(float(value) > 0 for value in limited if value is not None)


__all__ = ["SessionTaskRecoveryVerifier"]


# -- Judge calibration and deterministic verification of proposed constraints --

def evaluate_judge_predictions(
    cases: Sequence[Mapping[str, object]],
    predictions: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    from .judge_scoring import evaluate_judge_predictions as _impl
    return _impl(cases, predictions)


def validate_judge_constraints(
    proposals: Sequence[Mapping[str, object]],
    events: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    from .judge_scoring import validate_judge_constraints as _impl
    return _impl(proposals, events)


def load_judge_calibration_from_regression_cases(
    workspace_root: Path,
    predictions: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    """Delegate corpus loading/calibration to the dedicated judge_eval module."""
    from .judge_eval import load_calibration_from_regression_cases
    return load_calibration_from_regression_cases(workspace_root, predictions)
