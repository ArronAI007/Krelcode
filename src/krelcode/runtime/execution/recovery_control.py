"""Recovery preflight orchestration and continuation projection commits."""

from __future__ import annotations

import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional, cast

from ...contracts.external_state import (
    ExternalObjectObservation,
    ExternalObjectRef,
    ExternalObjectState,
)
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskRecoveryContextPort
from ...contracts.task_lifecycle import TaskRecoveryCheck
from krelcode.contracts.task_errors import RuntimeSideEffectRecoveryRequired
from krelcode.contracts.task_lifecycle import TaskContinuation, TaskRecoveryDecision
from krelcode.contracts.side_effects import (
    SideEffectCommitPhase,
    SideEffectStatus,
    SideEffectSubmissionCertainty,
    TaskSideEffectRecord,
)
from krelcode.contracts.side_effects_derivation import evaluate_side_effect_replay
from .task_state_control import unsafe_checkpoint_recovery


async def prepare_and_verify_recovery(
    runtime: Any,
    task_id: str,
    task: RuntimeTask,
    state: RuntimeTaskState,
    executor: RuntimeTaskExecutorPort,
) -> TaskRecoveryDecision:
    event_check = _event_state_integrity_check(runtime, task_id, state)
    binder = (
        executor
        if isinstance(executor, RuntimeTaskRecoveryContextPort)
        else None
    )
    if binder is not None:
        binder.bind_recovery_context(task)
    try:
        state, reconciliation_checks = (
            await reconcile_authoritative_side_effects(
                runtime, task_id, state))
        external_waits = _pending_external_waits(state)
        if external_waits and event_check.passed:
            return TaskRecoveryDecision(
                allowed=False,
                requires_user=False,
                checks=(event_check, *reconciliation_checks),
                continuation=state.continuation or task.continuation,
                metadata={
                    "task_id": task_id,
                    "failure_class": "external_operation_pending",
                    "external_waits": external_waits,
                },
            )
        decision = await verify_recovery(runtime, task_id, task, state)
        if not event_check.passed:
            return replace(
                decision,
                allowed=False,
                requires_user=True,
                checks=(
                    event_check,
                    *reconciliation_checks,
                    *decision.checks,
                ),
                metadata={
                    **dict(decision.metadata),
                    "failure_class": "storage",
                },
            )
        if not decision.allowed:
            return replace(
                decision,
                checks=(*reconciliation_checks, *decision.checks),
            )
        probe = await probe_recovery(runtime, task, state, executor)
        return replace(
            decision,
            allowed=decision.allowed and probe.passed,
            checks=(
                event_check,
                *reconciliation_checks,
                *decision.checks,
                probe,
            ),
        )
    finally:
        if binder is not None:
            binder.clear_recovery_context()


async def reconcile_before_retry(
    runtime: Any,
    task_id: str,
) -> RuntimeSideEffectRecoveryRequired | None:
    """重试前按权威状态对账一次；仍不可证明可重放时返回阻塞原因（fail-closed）。"""
    query = getattr(runtime, "authoritative_query", None)
    if query is not None:
        state = runtime.inspect(task_id)
        if state.side_effects and not all(
            SideEffectStatus(effect.status) in {
                SideEffectStatus.NOT_APPLIED,
                SideEffectStatus.COMPENSATED,
            }
            for effect in state.side_effects
        ) and not evaluate_side_effect_replay(state.side_effects).allowed:
            await reconcile_authoritative_side_effects(runtime, task_id, state)
    blocked = runtime.side_effect_retry_error(task_id)
    return blocked if isinstance(blocked, RuntimeSideEffectRecoveryRequired) else None


async def reconcile_authoritative_side_effects(
    runtime: Any,
    task_id: str,
    state: RuntimeTaskState,
) -> tuple[RuntimeTaskState, tuple[TaskRecoveryCheck, ...]]:
    """Query authoritative external state before allowing replay."""
    checks: list[TaskRecoveryCheck] = []
    for effect in state.side_effects:
        status = SideEffectStatus(effect.status)
        if status in {
            SideEffectStatus.NOT_APPLIED,
            SideEffectStatus.COMPENSATED,
        }:
            continue
        replay = evaluate_side_effect_replay((effect,))
        if replay.allowed:
            checks.append(TaskRecoveryCheck(
                code="side_effects.authoritative_query",
                passed=True,
                reason="effect already has verified submission evidence",
                evidence={"effect_id": effect.effect_id},
            ))
            continue
        if not effect.external_object_id:
            checks.append(TaskRecoveryCheck(
                code="side_effects.authoritative_query",
                passed=False,
                reason=(
                    "side effect has no stable external object id: "
                    f"{effect.effect_id}"
                ),
                evidence={"effect_id": effect.effect_id},
            ))
            continue
        query = getattr(runtime, "authoritative_query", None)
        if query is None:
            checks.append(TaskRecoveryCheck(
                code="side_effects.authoritative_query",
                passed=False,
                reason=(
                    "authoritative query port unavailable for effect: "
                    f"{effect.effect_id}"
                ),
                evidence={"effect_id": effect.effect_id},
            ))
            continue
        ref = ExternalObjectRef(
            system=effect.external_system or effect.kind,
            object_id=effect.external_object_id,
            object_type=effect.external_object_type,
            query_operation=str(
                effect.authoritative_query.get("operation") or "read"),
            query_arguments=(
                cast(
                    Mapping[str, object],
                    effect.authoritative_query.get("arguments"),
                )
                if isinstance(
                    effect.authoritative_query.get("arguments"), Mapping)
                else {}
            ),
            metadata={
                "effect_id": effect.effect_id,
                "resource": effect.resource,
            },
        )
        try:
            observation = await query.query(ref)
        except Exception as exc:
            observation = ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.UNKNOWN,
                query_error=f"{type(exc).__name__}: {exc}",
            )
        trace = getattr(runtime, "_trace_runtime_event", None)
        if callable(trace):
            trace(
                task_id,
                "authoritative_side_effect_query",
                {
                    "effect_id": effect.effect_id,
                    "external_system": ref.system,
                    "external_object_id": ref.object_id,
                    "state": observation.state.value,
                    "authoritative": observation.authoritative,
                    "confirmed": observation.confirmed,
                    "query_error": observation.query_error,
                },
            )
        mapped_status = {
            ExternalObjectState.QUEUED: SideEffectStatus.PENDING,
            ExternalObjectState.RUNNING: SideEffectStatus.PENDING,
            ExternalObjectState.APPLIED: SideEffectStatus.COMMITTED,
            ExternalObjectState.NOT_APPLIED: SideEffectStatus.NOT_APPLIED,
            ExternalObjectState.UNKNOWN: SideEffectStatus.UNKNOWN,
        }[observation.state]
        recorder = getattr(runtime, "record_side_effect_reconcile", None)
        if callable(recorder):
            if observation.query_error:
                recorder("failure")
            elif observation.authoritative and observation.state.terminal:
                recorder("recovered")
            else:
                recorder("query")
        receipt_id, receipt_digest = _reconciled_receipt(
            effect, observation)
        certainty = (
            SideEffectSubmissionCertainty.NOT_SUBMITTED
            if mapped_status is SideEffectStatus.NOT_APPLIED
            else SideEffectSubmissionCertainty.CONFIRMED
            if mapped_status is SideEffectStatus.COMMITTED
            and receipt_id
            and receipt_digest
            else SideEffectSubmissionCertainty.UNKNOWN
        )
        reconciliation_phase = (
            SideEffectCommitPhase.RECONCILED
            if observation.confirmed and observation.state.terminal
            else effect.commit_phase
        )
        update = getattr(runtime, "update_side_effect", None)
        if callable(update):
            state = update(
                task_id,
                effect.effect_id,
                mapped_status,
                external_object_id=ref.object_id,
                external_object_type=ref.object_type,
                external_system=ref.system,
                submission_certainty=certainty,
                provider_receipt_id=receipt_id,
                provider_receipt_digest=receipt_digest,
                commit_phase=reconciliation_phase,
                authoritative_query={
                    "operation": ref.query_operation,
                    "arguments": dict(ref.query_arguments),
                },
                authoritative_result={
                    **observation.to_dict(),
                    "confirmed": observation.confirmed,
                },
                preflight={
                    "status": (
                        observation.state.value
                    ),
                    "confirmed": (
                        observation.confirmed
                        and observation.state.terminal
                    ),
                    "query": observation.to_dict(),
                },
                evidence={
                    "authoritative_query": observation.to_dict(),
                    "external_object_id": ref.object_id,
                    "provider_receipt_id": receipt_id,
                    "provider_receipt_digest": receipt_digest,
                },
            )
        checks.append(TaskRecoveryCheck(
            code=(
                "side_effects.external_pending"
                if observation.state in {
                    ExternalObjectState.QUEUED,
                    ExternalObjectState.RUNNING,
                }
                else "side_effects.authoritative_query"
            ),
            passed=(
                observation.confirmed
                and observation.state.terminal
            ),
            reason=(
                (
                    "authoritative external operation is "
                    f"{observation.state.value}"
                )
                if observation.state in {
                    ExternalObjectState.QUEUED,
                    ExternalObjectState.RUNNING,
                }
                else "" if observation.confirmed
                else observation.query_error
                or "authoritative query did not prove the external state"
            ),
            evidence=observation.to_dict(),
        ))
    return state, tuple(checks)


def _pending_external_waits(
    state: RuntimeTaskState,
) -> tuple[dict[str, object], ...]:
    waits: list[dict[str, object]] = []
    for effect in state.side_effects:
        if SideEffectStatus(effect.status) is not SideEffectStatus.PENDING:
            continue
        result = effect.authoritative_result
        raw_state = str(result.get("state") or "")
        if raw_state not in {
            ExternalObjectState.QUEUED.value,
            ExternalObjectState.RUNNING.value,
        }:
            continue
        raw_ref = result.get("ref")
        if not isinstance(raw_ref, Mapping):
            continue
        durable_operation = effect.evidence.get("durable_operation")
        operation_id = (
            str(durable_operation.get("operation_id") or "")
            if isinstance(durable_operation, Mapping) else "")
        waits.append({
            "effect_id": effect.effect_id,
            "external_ref": dict(raw_ref),
            "poll_after": max(
                0.0, float(str(result.get("poll_after") or 0.0))),
            "deadline_at": result.get("deadline_at"),
            "operation_id": operation_id,
        })
    return tuple(waits)


def _reconciled_receipt(
    effect: TaskSideEffectRecord,
    observation: object,
) -> tuple[str, str]:
    evidence = getattr(observation, "evidence", {})
    values = evidence if isinstance(evidence, Mapping) else {}
    receipt_id = str(
        values.get("provider_receipt_id")
        or values.get("receipt_id")
        or effect.provider_receipt_id
        or ""
    ).strip()
    receipt_digest = str(
        values.get("provider_receipt_digest")
        or values.get("receipt_digest")
        or effect.provider_receipt_digest
        or ""
    ).strip()
    if receipt_id and not receipt_digest:
        digest = str(getattr(observation, "digest", "") or "").strip()
        if digest:
            receipt_digest = digest
    return receipt_id, receipt_digest


async def probe_recovery(
    runtime: Any,
    task: RuntimeTask,
    state: RuntimeTaskState,
    executor: RuntimeTaskExecutorPort,
) -> TaskRecoveryCheck:
    """Verify the restored state can execute the next step, not just that IO worked."""
    probe = (
        getattr(executor, "probe_recovery", None)
        or getattr(runtime, "recovery_probe", None)
    )
    if callable(probe):
        try:
            result = await probe(task, state)
        except Exception as exc:
            result = {
                "passed": False,
                "reason": f"{type(exc).__name__}: {exc}",
            }
    else:
        result = _default_recovery_probe(runtime, task, state)
    if not isinstance(result, Mapping):
        result = {
            "passed": False,
            "reason": "recovery probe returned a non-mapping result",
            "evidence": {"result": str(result)},
        }
    passed = bool(result.get("passed", result.get("allowed", False)))
    trace = getattr(runtime, "_trace_runtime_event", None)
    if callable(trace):
        trace(
            task.task_id,
            "recovery_execution_probe",
            {
                "passed": passed,
                "reason": str(result.get("reason") or ""),
                "evidence": (
                    dict(result.get("evidence"))
                    if isinstance(result.get("evidence"), Mapping) else {}
                ),
            },
        )
    return TaskRecoveryCheck(
        code="execution_probe",
        passed=passed,
        reason="" if passed else str(
            result.get("reason") or "restored task is not executable"),
        evidence=(
            dict(result.get("evidence"))
            if isinstance(result.get("evidence"), Mapping)
            else dict(result)
        ),
    )


def _default_recovery_probe(
    runtime: Any,
    task: RuntimeTask,
    state: RuntimeTaskState,
) -> Mapping[str, object]:
    checks: dict[str, object] = {}
    validator = getattr(runtime, "validate_execution_fence", None)
    if callable(validator):
        checks["fence"] = bool(validator(
            task.task_id,
            execution_epoch=state.execution_epoch,
            fence_token=state.fence_token,
            workspace_id=state.workspace_id,
        ))
    storage_probe = getattr(runtime, "_storage_available", None)
    if callable(storage_probe):
        checks["storage"] = bool(storage_probe())
    if task.environment is not None:
        root = Path(task.environment.workspace_root)
        checks["workspace_exists"] = root.is_dir()
        checks["workspace_readable"] = root.is_dir() and os.access(
            root, os.R_OK | os.X_OK)
    failed = [name for name, passed in checks.items() if not passed]
    return {
        "passed": not failed,
        "reason": (
            "recovery probe failed: " + ", ".join(failed)
            if failed else ""
        ),
        "evidence": checks,
    }


def commit_recovery_continuation(
    runtime: Any,
    task_id: str,
    state: RuntimeTaskState,
    continuation: Optional[TaskContinuation],
) -> RuntimeTaskState:
    if continuation is None:
        return state
    previous_status = _directive_statuses(state.continuation)
    runtime._states[task_id] = replace(
        state,
        continuation=continuation,
        sequence=state.sequence + 1,
        updated_at=time.time(),
    )
    for raw in continuation.directives:
        directive_id = str(raw.get("directive_id") or "")
        status = str(raw.get("status") or "")
        if (
            directive_id
            and status == "applied"
            and previous_status.get(directive_id) != "applied"
        ):
            application = raw.get("application")
            payload = (
                dict(application)
                if isinstance(application, Mapping)
                else {
                    "directive_id": directive_id,
                    "status": status,
                }
            )
            runtime.record_event(
                task_id,
                {"application": payload},
                event_type="directive_applied",
            )
    return cast(RuntimeTaskState, runtime.inspect(task_id))


async def verify_recovery(
    runtime: Any,
    task_id: str,
    task: RuntimeTask,
    state: RuntimeTaskState,
) -> TaskRecoveryDecision:
    continuation = state.continuation or task.continuation
    bundle_check = _verify_recovery_bundle(runtime, task_id, state)
    if (unsafe := unsafe_checkpoint_recovery(
            task_id,
            state.checkpoint,
            continuation,
            state.side_effects,
    )) is not None:
        return replace(
            unsafe,
            checks=(*unsafe.checks, bundle_check),
            allowed=unsafe.allowed and bundle_check.passed,
        )
    if runtime.recovery_verifier is not None:
        verified = cast(
            TaskRecoveryDecision,
            await runtime.recovery_verifier.verify(
                task, state, continuation),
        )
        return replace(
            verified,
            checks=(*verified.checks, bundle_check),
            allowed=verified.allowed and bundle_check.passed,
        )
    checks: list[TaskRecoveryCheck] = []
    if not task.message and not task.application.goal:
        checks.append(TaskRecoveryCheck(
            code="objective",
            passed=False,
            reason="task objective missing",
        ))
    if state.deadline_at is not None and state.deadline_at <= time.time():
        checks.append(TaskRecoveryCheck(
            code="budget.deadline",
            passed=False,
            reason="task deadline already exhausted",
        ))
    checks.append(bundle_check)
    failed = any(not item.passed for item in checks)
    return TaskRecoveryDecision(
        allowed=not failed,
        checks=tuple(checks),
        continuation=continuation,
        metadata={"task_id": task_id},
    )


def _verify_recovery_bundle(
    runtime: Any,
    task_id: str,
    state: RuntimeTaskState,
) -> TaskRecoveryCheck:
    checkpoint = state.checkpoint
    if checkpoint is None:
        return TaskRecoveryCheck(
            code="checkpoint.recovery_bundle",
            passed=True,
            evidence={"checkpoint": ""},
        )
    bundle_id = str(
        checkpoint.metadata.get("recovery_bundle_id") or "")
    if not bundle_id:
        return TaskRecoveryCheck(
            code="checkpoint.recovery_bundle",
            passed=True,
            evidence={"checkpoint_id": checkpoint.checkpoint_id},
        )
    store = getattr(runtime, "recovery_bundle_store", None)
    load = getattr(store, "load", None)
    if not callable(load):
        return TaskRecoveryCheck(
            code="checkpoint.recovery_bundle",
            passed=False,
            reason="recovery bundle store unavailable",
            evidence={"bundle_id": bundle_id},
        )
    try:
        bundle = load(bundle_id)
    except Exception as exc:
        return TaskRecoveryCheck(
            code="checkpoint.recovery_bundle",
            passed=False,
            reason=f"{type(exc).__name__}: {exc}",
            evidence={"bundle_id": bundle_id},
        )
    passed = bool(
        bundle is not None
        and bundle.task_id == task_id
        and bundle.checkpoint_id == checkpoint.checkpoint_id
    )
    return TaskRecoveryCheck(
        code="checkpoint.recovery_bundle",
        passed=passed,
        reason="" if passed else "recovery bundle missing or mismatched",
        evidence={
            "bundle_id": bundle_id,
            "state_sequence": (
                bundle.state_sequence if bundle is not None else 0),
            "event_cursor": (
                bundle.event_cursor.to_dict() if bundle is not None else {}),
        },
    )


def _event_state_integrity_check(
    runtime: Any,
    task_id: str,
    state: RuntimeTaskState,
) -> TaskRecoveryCheck:
    verify = getattr(getattr(runtime, "events", None), "verify", None)
    if not callable(verify):
        return TaskRecoveryCheck(
            code="runtime.event_state_integrity",
            passed=False,
            reason="event journal verification unavailable",
        )
    result = verify(task_id, expected_cursor=state.event_cursor)
    pointer_error = ""
    pointer_check = getattr(
        runtime, "_pointer_reconciliation_error", None)
    pointer = None
    pointer_get = getattr(runtime, "_state_pointer", None)
    if callable(pointer_get):
        pointer = pointer_get(task_id)
    if callable(pointer_check):
        pointer_error = str(pointer_check(task_id, state, pointer) or "")
    passed = bool(result.valid and not pointer_error)
    return TaskRecoveryCheck(
        code="runtime.event_state_integrity",
        passed=passed,
        reason=(
            ""
            if passed
            else pointer_error or result.reason or "event/state mismatch"
        ),
        evidence={
            "event_integrity": result.to_dict(),
            "state_pointer_error": pointer_error,
            "state_sequence": state.sequence,
            "event_cursor": state.event_cursor.to_dict(),
        },
    )


def _directive_statuses(
    continuation: Optional[TaskContinuation],
) -> dict[str, str]:
    if continuation is None:
        return {}
    return {
        str(item.get("directive_id") or ""): str(item.get("status") or "")
        for item in continuation.directives
        if item.get("directive_id")
    }


__all__ = [
    "commit_recovery_continuation",
    "prepare_and_verify_recovery",
    "probe_recovery",
    "reconcile_authoritative_side_effects",
]
