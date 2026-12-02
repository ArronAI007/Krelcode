"""Serialization and atomic persistence for LocalTaskRuntime state."""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional

from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.attribution import AttributionStatus, UsageAttribution
from krelcode.contracts.architecture import (
    ExecutionTopology,
    RuntimeResponsibilityManifest,
)
from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.environment import (
    EnvironmentContract,
    EnvironmentInstance,
)
from krelcode.contracts.runtime import (
    AcceptanceContractReference,
    HarnessReleaseIdentity,
    RuntimeCheckpointRef,
    RuntimeIdentity,
    RuntimeLease,
    RuntimeRetryPolicy,
    RuntimeSandboxBinding,
    RuntimeTask,
    RuntimeTaskState,
    RuntimeTaskStatus,
    TaskPriority,
    TaskSelectionConstraints,
)
from krelcode.contracts.task_lifecycle import (
    TaskCancelMode,
    TaskContinuation,
    TaskErrorInfo,
    TaskEventCursor,
    TaskRecoveryDecision,
    TaskRecoveryCheck,
    TaskResultLocation,
    TaskSideEffectRecord,
)
from krelcode.contracts.task_phase import TaskPhaseDescriptor
from krelcode.contracts.gateway_routing_policy import RoutingTaskState
from krelcode.core.messages import ImageRef
from krelcode.core.redact import SecretRedactor
from krelcode.core.durable_files import atomic_write_text

RUNTIME_TASK_STATE_VERSION = 9
IMMEDIATE_PREVIOUS_RUNTIME_TASK_STATE_VERSION = 8
LEGACY_RUNTIME_TASK_STATE_VERSION = 1
OLDER_RUNTIME_TASK_STATE_VERSION = 2
PREVIOUS_MAJOR_RUNTIME_TASK_STATE_VERSION = 6
PREVIOUS_RUNTIME_TASK_STATE_VERSION = 5
OLDER_PREVIOUS_RUNTIME_TASK_STATE_VERSION = 4
ANCIENT_RUNTIME_TASK_STATE_VERSION = 3

FenceValidator = Callable[[str, int, str], tuple[bool, str]]


class RuntimeStateStoreCorrupted(RuntimeError):
    """Raised when runtime facts cannot be loaded without ambiguity."""


def build_runtime_task_payload(
    owner: str,
    task_specs: Mapping[str, RuntimeTask],
    states: Mapping[str, RuntimeTaskState],
) -> dict[str, object]:
    return {
        "version": RUNTIME_TASK_STATE_VERSION,
        "owner": owner,
        "updated_at": time.time(),
        "tasks": {
            task_id: {
                "task": task_to_mapping(task_specs[task_id]),
                "state": state_to_mapping(state),
            }
            for task_id, state in states.items()
            if task_id in task_specs
        },
    }


def persist_runtime_task_payload(
    path: Path,
    payload: Mapping[str, object],
    redactor: Optional[SecretRedactor],
) -> str:
    try:
        line = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, default=str)
        if redactor is not None:
            line = redactor.redact(line)
        atomic_write_text(path, line + "\n")
    except (OSError, TypeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


def commit_runtime_task_payload(
    path: Path,
    *,
    owner: str,
    task_specs: Mapping[str, RuntimeTask],
    states: Mapping[str, RuntimeTaskState],
    expected_sequences: Mapping[str, int],
    redactor: Optional[SecretRedactor],
    fence_validator: Optional[FenceValidator] = None,
) -> str:
    """Commit changed records with per-task sequence CAS and fence validation."""
    with _exclusive_state_lock(path):
        try:
            current_tasks, current_states, _ = load_runtime_task_records(path)
        except RuntimeStateStoreCorrupted as exc:
            return f"state_store_corrupt: {exc}"
        changed = [
            task_id for task_id, state in states.items()
            if max(0, int(expected_sequences.get(task_id, 0)))
            != state.sequence
        ]
        for task_id in changed:
            expected = max(0, int(expected_sequences.get(task_id, 0)))
            current = current_states.get(task_id)
            actual = current.sequence if current is not None else 0
            if actual != expected:
                return (
                    "state_cas_conflict: "
                    f"{task_id} expected={expected} actual={actual}"
                )
            state = states[task_id]
            if fence_validator is not None and not state.status.terminal:
                allowed, reason = fence_validator(
                    task_id, state.execution_epoch, state.fence_token)
                if not allowed:
                    return (
                        "execution_fence_violation: "
                        f"{task_id}: {reason or 'fence is stale'}"
                    )
            task = task_specs.get(task_id)
            if task is None:
                return f"runtime task spec 缺失: {task_id}"
            current_tasks[task_id] = task
            current_states[task_id] = state
        if not changed:
            return ""
        payload = build_runtime_task_payload(
            owner, current_tasks, current_states)
        return persist_runtime_task_payload(path, payload, redactor)


def load_runtime_task_records(
    path: Path,
) -> tuple[dict[str, RuntimeTask], dict[str, RuntimeTaskState], int]:
    if not path.is_file():
        return {}, {}, 1
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuntimeStateStoreCorrupted(
            f"runtime state read failed: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeStateStoreCorrupted(
            f"runtime state is invalid JSON: {exc}") from exc
    if not isinstance(raw, Mapping) or raw.get("version") not in {
        LEGACY_RUNTIME_TASK_STATE_VERSION,
        OLDER_RUNTIME_TASK_STATE_VERSION,
        OLDER_PREVIOUS_RUNTIME_TASK_STATE_VERSION,
        PREVIOUS_RUNTIME_TASK_STATE_VERSION,
        PREVIOUS_MAJOR_RUNTIME_TASK_STATE_VERSION,
        IMMEDIATE_PREVIOUS_RUNTIME_TASK_STATE_VERSION,
        ANCIENT_RUNTIME_TASK_STATE_VERSION,
        RUNTIME_TASK_STATE_VERSION,
    }:
        raise RuntimeStateStoreCorrupted(
            "runtime state has an unsupported schema")
    records = raw.get("tasks")
    if not isinstance(records, Mapping):
        raise RuntimeStateStoreCorrupted(
            "runtime state tasks collection is missing")
    tasks: dict[str, RuntimeTask] = {}
    states: dict[str, RuntimeTaskState] = {}
    maximum = 0
    for raw_id, record in records.items():
        if not isinstance(record, Mapping):
            continue
        try:
            task = task_from_mapping(record.get("task"))
            state = state_from_mapping(record.get("state"))
        except (TypeError, ValueError, KeyError) as exc:
            raise RuntimeStateStoreCorrupted(
                f"runtime task record is invalid: {raw_id}") from exc
        task_id = str(raw_id)
        if state.task_id != task_id:
            raise RuntimeStateStoreCorrupted(
                f"runtime task id mismatch: {raw_id}")
        tasks[task_id] = task
        states[task_id] = state
        maximum = max(maximum, task_number(task_id))
    return tasks, states, maximum + 1


def task_number(task_id: str) -> int:
    suffix = task_id.rsplit("-", 1)[-1]
    return int(suffix) if suffix.isdigit() else 0


@contextmanager
def _exclusive_state_lock(path: Path) -> Iterator[None]:
    """Serialize local read/compare/write commits across runtime processes."""
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT,
        0o600,
    )
    try:
        try:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass
        yield
    finally:
        try:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        os.close(descriptor)


def task_to_mapping(task: RuntimeTask) -> dict[str, object]:
    return {
        "task_id": task.task_id,
        "business_task_id": task.business_task_id,
        "runtime_execution_id": task.runtime_execution_id,
        "attribution_status": AttributionStatus(
            task.attribution_status).value,
        "parent_task_id": task.parent_task_id,
        "root_task_id": task.root_task_id,
        "origin_session_id": task.origin_session_id,
        "call_id": task.call_id,
        "idempotency_key": task.idempotency_key,
        "creator": task.creator,
        "executor": task.executor,
        "turn_id": task.turn_id,
        "message": task.message,
        "application": task.application.to_dict(),
        "images": [
            {
                "media_type": image.media_type,
                "data_b64": image.data_b64,
                "source_path": image.source_path,
            }
            for image in task.images
        ],
        "tool_allowlist": (
            list(task.tool_allowlist)
            if task.tool_allowlist is not None else None),
        "reminder_ids": list(task.reminder_ids),
        "identity": identity_to_mapping(task.identity),
        "attribution": task.attribution.to_dict(),
        "harness_release": release_to_mapping(task.harness_release),
        "retry_policy": retry_to_mapping(task.retry_policy),
        "sandbox": sandbox_to_mapping(task.sandbox),
        "deadline_at": task.deadline_at,
        "resume_from": (
            checkpoint_to_mapping(task.resume_from)
            if task.resume_from is not None else None),
        "metadata": dict(task.metadata),
        "agent_contract": (
            task.agent_contract.to_dict()
            if task.agent_contract is not None else None),
        "input_refs": [
            checkpoint_to_mapping(item) for item in task.input_refs
        ],
        "continuation": (
            task.continuation.to_dict()
            if task.continuation is not None else None),
        "phase": task.phase.to_dict() if task.phase is not None else None,
        "environment": (
            task.environment.to_dict()
            if task.environment is not None else None),
        "cancel_mode": TaskCancelMode(task.cancel_mode).value,
        "workspace_id": task.workspace_id,
        "execution_epoch": task.execution_epoch,
        "fence_token": task.fence_token,
        "environment_template_id": task.environment_template_id,
        "environment_template_version": task.environment_template_version,
        "environment_template_digest": task.environment_template_digest,
        "dependency_lock_digest": task.dependency_lock_digest,
        "base_snapshot_id": task.base_snapshot_id,
        "reset_generation": task.reset_generation,
        "responsibility_manifest": (
            task.responsibility_manifest.to_dict()
            if task.responsibility_manifest is not None else None),
        "execution_topology": (
            task.execution_topology.to_dict()
            if task.execution_topology is not None else None),
        "capability_grant": (
            task.capability_grant.to_dict()
            if task.capability_grant is not None else None),
        "display_name": task.display_name,
        "not_before": task.not_before,
        "priority": TaskPriority(task.priority).value,
        "selection": task.selection.to_dict(),
        "acceptance_ref": (
            task.acceptance_ref.to_dict()
            if task.acceptance_ref is not None else None),
        "resume_on_restart": task.resume_on_restart,
    }


def task_from_mapping(raw: object) -> RuntimeTask:
    if not isinstance(raw, Mapping):
        raise TypeError("runtime task 记录缺失")
    application = raw.get("application")
    if not isinstance(application, Mapping):
        raise TypeError("runtime task application 缺失")
    images_raw = raw.get("images")
    images = tuple(
        ImageRef(
            media_type=str(item.get("media_type") or ""),
            data_b64=str(item.get("data_b64") or ""),
            source_path=(
                str(item["source_path"])
                if item.get("source_path") is not None else None),
        )
        for item in (images_raw if isinstance(images_raw, list) else ())
        if isinstance(item, Mapping)
    )
    allowlist_raw = raw.get("tool_allowlist")
    metadata_raw = raw.get("metadata")
    input_refs_raw = raw.get("input_refs")
    environment_raw = raw.get("environment")
    sandbox = sandbox_from_mapping(raw.get("sandbox"))
    contract_raw = raw.get("agent_contract")
    if isinstance(contract_raw, Mapping):
        normalized_contract = dict(contract_raw)
        contract_sandbox = normalized_contract.get("sandbox")
        if sandbox.environment is not None:
            normalized_sandbox = (
                dict(contract_sandbox)
                if isinstance(contract_sandbox, Mapping) else {}
            )
            normalized_sandbox.setdefault(
                "environment", sandbox.environment.to_dict())
            normalized_contract["sandbox"] = normalized_sandbox
        agent_contract = AgentContract.from_dict(normalized_contract)
    else:
        agent_contract = None
    return RuntimeTask(
        turn_id=str(raw.get("turn_id") or ""),
        message=str(raw.get("message") or ""),
        application=ApplicationRequest.from_mapping(application),
        images=images,
        tool_allowlist=(
            tuple(str(item) for item in allowlist_raw)
            if isinstance(allowlist_raw, list) else None),
        reminder_ids=tuple(
            str(item) for item in (raw.get("reminder_ids") or ())
            if isinstance(item, (str, int, float))),
        identity=identity_from_mapping(raw.get("identity")),
        attribution=UsageAttribution.from_mapping(
            raw.get("attribution")
            if isinstance(raw.get("attribution"), Mapping) else None),
        harness_release=release_from_mapping(raw.get("harness_release")),
        retry_policy=retry_from_mapping(raw.get("retry_policy")),
        sandbox=sandbox,
        deadline_at=_optional_float(raw.get("deadline_at")),
        resume_from=checkpoint_from_mapping(raw.get("resume_from")),
        metadata=(
            dict(metadata_raw)
            if isinstance(metadata_raw, Mapping) else {}),
        agent_contract=agent_contract,
        task_id=str(raw.get("task_id") or ""),
        business_task_id=str(raw.get("business_task_id") or ""),
        runtime_execution_id=str(raw.get("runtime_execution_id") or ""),
        attribution_status=str(
            raw.get("attribution_status") or "unattributed"),
        parent_task_id=str(raw.get("parent_task_id") or ""),
        root_task_id=str(raw.get("root_task_id") or ""),
        origin_session_id=str(raw.get("origin_session_id") or ""),
        call_id=str(raw.get("call_id") or ""),
        idempotency_key=str(raw.get("idempotency_key") or ""),
        creator=str(raw.get("creator") or ""),
        executor=str(raw.get("executor") or ""),
        input_refs=tuple(
            checkpoint
            for item in (
                input_refs_raw
                if isinstance(input_refs_raw, list) else ()
            )
            if (checkpoint := checkpoint_from_mapping(item)) is not None
        ),
        continuation=(
            TaskContinuation.from_mapping(raw.get("continuation"))
            if isinstance(raw.get("continuation"), Mapping) else None
        ),
        phase=_phase_from_mapping(raw.get("phase")),
        environment=(
            EnvironmentInstance.from_mapping(environment_raw)
            if isinstance(environment_raw, Mapping) else None
        ),
        cancel_mode=str(raw.get("cancel_mode") or "cooperative"),
        workspace_id=str(raw.get("workspace_id") or ""),
        execution_epoch=int(str(raw.get("execution_epoch") or 0)),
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
        reset_generation=int(str(raw.get("reset_generation") or 0)),
        responsibility_manifest=_responsibility_from_mapping(
            raw.get("responsibility_manifest")),
        execution_topology=_topology_from_mapping(
            raw.get("execution_topology")),
        capability_grant=_grant_from_mapping(
            raw.get("capability_grant")),
        display_name=str(raw.get("display_name") or ""),
        not_before=_optional_float(raw.get("not_before")),
        priority=str(raw.get("priority") or "normal"),
        selection=TaskSelectionConstraints.from_mapping(
            raw.get("selection")),
        acceptance_ref=(
            AcceptanceContractReference.from_mapping(
                raw.get("acceptance_ref"))
            if isinstance(raw.get("acceptance_ref"), Mapping) else None
        ),
        resume_on_restart=bool(raw.get("resume_on_restart", False)),
    )


def state_to_mapping(state: RuntimeTaskState) -> dict[str, object]:
    lease = None
    if state.lease is not None:
        lease = {
            "lease_id": state.lease.lease_id,
            "task_id": state.lease.task_id,
            "owner": state.lease.owner,
            "acquired_at": state.lease.acquired_at,
            "expires_at": state.lease.expires_at,
            "workspace_id": state.lease.workspace_id,
            "execution_epoch": state.lease.execution_epoch,
            "fence_token": state.lease.fence_token,
            "heartbeat_at": state.lease.heartbeat_at,
        }
    return {
        "task_id": state.task_id,
        "business_task_id": state.business_task_id,
        "runtime_execution_id": state.runtime_execution_id,
        "attribution_status": AttributionStatus(
            state.attribution_status).value,
        "turn_id": state.turn_id,
        "status": state.status.value,
        "lease": lease,
        "checkpoint": (
            checkpoint_to_mapping(state.checkpoint)
            if state.checkpoint is not None else None),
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
        "phase": state.phase.to_dict() if state.phase is not None else None,
        "side_effects": [
            item.to_dict() for item in state.side_effects
        ],
        "cancel_mode": TaskCancelMode(state.cancel_mode).value,
        "cancel_requested": state.cancel_requested,
        "recovery_decision": (
            state.recovery_decision.to_dict()
            if state.recovery_decision is not None else None),
        "recovery_action": state.recovery_action.to_dict(),
        "environment_digest": state.environment_digest,
        "workspace_id": state.workspace_id,
        "workspace_generation": state.workspace_generation,
        "workspace_snapshot_id": state.workspace_snapshot_id,
        "artifact_refs": list(state.artifact_refs),
        "evidence_refs": list(state.evidence_refs),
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
        "attribution": state.attribution.to_dict(),
        "routing_state": state.routing_state.to_dict(),
    }


def state_from_mapping(raw: object) -> RuntimeTaskState:
    if not isinstance(raw, Mapping):
        raise TypeError("runtime task state 缺失")
    lease_raw = raw.get("lease")
    side_effects_raw = raw.get("side_effects")
    routing_state_raw = raw.get("routing_state")
    lease = None
    if isinstance(lease_raw, Mapping):
        lease = RuntimeLease(
            lease_id=str(lease_raw.get("lease_id") or ""),
            task_id=str(lease_raw.get("task_id") or ""),
            owner=str(lease_raw.get("owner") or ""),
            acquired_at=float(str(lease_raw.get("acquired_at") or 0.0)),
            expires_at=float(str(lease_raw.get("expires_at") or 0.0)),
            workspace_id=str(lease_raw.get("workspace_id") or ""),
            execution_epoch=int(str(lease_raw.get("execution_epoch") or 0)),
            fence_token=str(lease_raw.get("fence_token") or ""),
            heartbeat_at=float(str(lease_raw.get("heartbeat_at") or 0.0)),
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
        checkpoint=checkpoint_from_mapping(raw.get("checkpoint")),
        sequence=int(str(raw.get("sequence") or 0)),
        error=str(raw.get("error") or ""),
        attempts=int(str(raw.get("attempts") or 0)),
        deadline_at=_optional_float(raw.get("deadline_at")),
        started_at=_optional_float(raw.get("started_at")),
        paused_at=_optional_float(raw.get("paused_at")),
        resume_from_checkpoint_id=str(
            raw.get("resume_from_checkpoint_id") or ""),
        updated_at=float(str(raw.get("updated_at") or 0.0)),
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
        phase=_phase_from_mapping(raw.get("phase")),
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
        workspace_generation=int(str(
            raw.get("workspace_generation") or 0)),
        workspace_snapshot_id=str(
            raw.get("workspace_snapshot_id") or ""),
        artifact_refs=tuple(
            str(item) for item in _sequence(raw.get("artifact_refs"))),
        evidence_refs=tuple(
            str(item) for item in _sequence(raw.get("evidence_refs"))),
        execution_epoch=int(str(raw.get("execution_epoch") or 0)),
        fence_token=str(raw.get("fence_token") or ""),
        worker_id=str(raw.get("worker_id") or ""),
        heartbeat_at=float(str(raw.get("heartbeat_at") or 0.0)),
        environment_template_id=str(
            raw.get("environment_template_id") or ""),
        environment_template_version=str(
            raw.get("environment_template_version") or ""),
        environment_template_digest=str(
            raw.get("environment_template_digest") or ""),
        dependency_lock_digest=str(
            raw.get("dependency_lock_digest") or ""),
        base_snapshot_id=str(raw.get("base_snapshot_id") or ""),
        reset_generation=int(str(raw.get("reset_generation") or 0)),
        responsibility_manifest=_responsibility_from_mapping(
            raw.get("responsibility_manifest")),
        execution_topology=_topology_from_mapping(
            raw.get("execution_topology")),
        capability_grant=_grant_from_mapping(
            raw.get("capability_grant")),
        attribution=UsageAttribution.from_mapping(
            raw.get("attribution")
            if isinstance(raw.get("attribution"), Mapping) else None),
        routing_state=(
            RoutingTaskState.from_mapping(routing_state_raw)
            if isinstance(routing_state_raw, Mapping)
            else RoutingTaskState()
        ),
    )


def _phase_from_mapping(raw: object) -> TaskPhaseDescriptor | None:
    return (
        TaskPhaseDescriptor.from_dict(raw)
        if isinstance(raw, Mapping) else None
    )


def identity_to_mapping(identity: RuntimeIdentity) -> dict[str, object]:
    return {
        "principal_id": identity.principal_id,
        "tenant_id": identity.tenant_id,
        "organization_id": identity.organization_id,
        "auth_method": identity.auth_method,
        "scopes": list(identity.scopes),
        "metadata": dict(identity.metadata),
    }


def identity_from_mapping(raw: object) -> RuntimeIdentity:
    record = raw if isinstance(raw, Mapping) else {}
    scopes = record.get("scopes")
    metadata = record.get("metadata")
    return RuntimeIdentity(
        principal_id=str(record.get("principal_id") or "local"),
        tenant_id=str(record.get("tenant_id") or "local"),
        organization_id=str(record.get("organization_id") or ""),
        auth_method=str(record.get("auth_method") or "local"),
        scopes=(
            tuple(str(item) for item in scopes)
            if isinstance(scopes, list) else ()),
        metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
    )


def release_to_mapping(release: HarnessReleaseIdentity) -> dict[str, object]:
    return {
        "release_id": release.release_id,
        "release_hash": release.release_hash,
        "prompt_release_id": release.prompt_release_id,
        "prompt_release_hash": release.prompt_release_hash,
        "agent_definition_id": release.agent_definition_id,
        "policy_version": release.policy_version,
        "release_batch_id": release.release_batch_id,
        "release_stage": release.release_stage,
        "metadata": dict(release.metadata),
    }


def release_from_mapping(raw: object) -> HarnessReleaseIdentity:
    record = raw if isinstance(raw, Mapping) else {}
    metadata = record.get("metadata")
    return HarnessReleaseIdentity(
        release_id=str(record.get("release_id") or ""),
        release_hash=str(record.get("release_hash") or ""),
        prompt_release_id=str(record.get("prompt_release_id") or ""),
        prompt_release_hash=str(record.get("prompt_release_hash") or ""),
        agent_definition_id=str(record.get("agent_definition_id") or ""),
        policy_version=str(record.get("policy_version") or ""),
        release_batch_id=str(record.get("release_batch_id") or ""),
        release_stage=str(record.get("release_stage") or ""),
        metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
    )


def retry_to_mapping(retry: RuntimeRetryPolicy) -> dict[str, object]:
    return {
        "max_attempts": retry.max_attempts,
        "backoff_seconds": retry.backoff_seconds,
        "max_backoff_seconds": retry.max_backoff_seconds,
        "retry_on_failure": retry.retry_on_failure,
        "retry_on_timeout": retry.retry_on_timeout,
    }


def retry_from_mapping(raw: object) -> RuntimeRetryPolicy:
    record = raw if isinstance(raw, Mapping) else {}
    return RuntimeRetryPolicy(
        max_attempts=int(str(record.get("max_attempts") or 1)),
        backoff_seconds=float(str(record.get("backoff_seconds") or 0.0)),
        max_backoff_seconds=float(
            str(record.get("max_backoff_seconds") or 30.0)),
        retry_on_failure=bool(record.get("retry_on_failure")),
        retry_on_timeout=bool(record.get("retry_on_timeout")),
    )


def sandbox_to_mapping(sandbox: RuntimeSandboxBinding) -> dict[str, object]:
    return {
        "profile": sandbox.profile,
        "backend": sandbox.backend,
        "enabled": sandbox.enabled,
        "network": sandbox.network,
        "permission_profile": sandbox.permission_profile,
        "write_scope": sandbox.write_scope,
        "isolation_level": sandbox.isolation_level,
        "cpu_seconds": sandbox.cpu_seconds,
        "memory_mb": sandbox.memory_mb,
        "storage_mb": sandbox.storage_mb,
        "process_limit": sandbox.process_limit,
        "metadata": dict(sandbox.metadata),
        "environment": (
            sandbox.environment.to_dict()
            if sandbox.environment is not None else None),
    }


def sandbox_from_mapping(raw: object) -> RuntimeSandboxBinding:
    record = raw if isinstance(raw, Mapping) else {}
    metadata = record.get("metadata")
    return RuntimeSandboxBinding(
        profile=str(record.get("profile") or "workspace"),
        backend=str(record.get("backend") or "auto"),
        enabled=bool(record.get("enabled", True)),
        network=bool(record.get("network", False)),
        permission_profile=str(record.get("permission_profile") or "workspace"),
        write_scope=str(record.get("write_scope") or "workspace"),
        isolation_level=str(record.get("isolation_level") or "os"),
        cpu_seconds=_optional_int(record.get("cpu_seconds")),
        memory_mb=_optional_int(record.get("memory_mb")),
        storage_mb=_optional_int(record.get("storage_mb")),
        process_limit=_optional_int(record.get("process_limit")),
        metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        environment=(
            EnvironmentContract.from_mapping(environment_raw)
            if isinstance(
                (environment_raw := record.get("environment")), Mapping)
            else None
        ),
    )


def checkpoint_to_mapping(
    checkpoint: RuntimeCheckpointRef,
) -> dict[str, object]:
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


def checkpoint_from_mapping(raw: object) -> Optional[RuntimeCheckpointRef]:
    if not isinstance(raw, Mapping):
        return None
    metadata = raw.get("metadata")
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
        created_at=_optional_float(raw.get("created_at")) or 0.0,
        metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
    )


def _optional_int(value: object) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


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


def _optional_float(value: object) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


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


def _sequence(value: object) -> tuple[object, ...]:
    return tuple(value) if isinstance(value, (list, tuple)) else ()


__all__ = [
    "commit_runtime_task_payload",
    "LEGACY_RUNTIME_TASK_STATE_VERSION",
    "IMMEDIATE_PREVIOUS_RUNTIME_TASK_STATE_VERSION",
    "OLDER_RUNTIME_TASK_STATE_VERSION",
    "OLDER_PREVIOUS_RUNTIME_TASK_STATE_VERSION",
    "ANCIENT_RUNTIME_TASK_STATE_VERSION",
    "PREVIOUS_MAJOR_RUNTIME_TASK_STATE_VERSION",
    "PREVIOUS_RUNTIME_TASK_STATE_VERSION",
    "RUNTIME_TASK_STATE_VERSION",
    "build_runtime_task_payload",
    "load_runtime_task_records",
    "persist_runtime_task_payload",
    "RuntimeStateStoreCorrupted",
]
