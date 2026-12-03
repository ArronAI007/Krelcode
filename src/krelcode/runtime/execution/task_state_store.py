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
from krelcode.contracts.runtime_state import RuntimeLease, RuntimeTaskStatus
from krelcode.contracts.runtime_task import (
    AcceptanceContractReference,
    RuntimeRetryPolicy,
    TaskPriority,
    TaskSelectionConstraints,
)
from krelcode.contracts.identity import HarnessReleaseIdentity, RuntimeIdentity, RuntimeSandboxBinding
from krelcode.contracts.runtime_state import RuntimeCheckpointRef, RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.task_lifecycle import TaskCancelMode, TaskContinuation, TaskEventCursor, TaskRecoveryDecision, TaskRecoveryCheck, TaskResultLocation
from krelcode.contracts.task_lifecycle import TaskErrorInfo
from krelcode.contracts.side_effects import TaskSideEffectRecord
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














































# re-exported from .task_state_codec (public surface preserved)
from .task_state_codec import (
    _grant_from_mapping as _grant_from_mapping,
    _optional_float as _optional_float,
    _optional_int as _optional_int,
    _phase_from_mapping as _phase_from_mapping,
    _recovery_check_from_mapping as _recovery_check_from_mapping,
    _recovery_decision_from_mapping as _recovery_decision_from_mapping,
    _responsibility_from_mapping as _responsibility_from_mapping,
    _sequence as _sequence,
    _topology_from_mapping as _topology_from_mapping,
    checkpoint_from_mapping as checkpoint_from_mapping,
    checkpoint_to_mapping as checkpoint_to_mapping,
    identity_from_mapping as identity_from_mapping,
    identity_to_mapping as identity_to_mapping,
    release_from_mapping as release_from_mapping,
    release_to_mapping as release_to_mapping,
    retry_from_mapping as retry_from_mapping,
    retry_to_mapping as retry_to_mapping,
    sandbox_from_mapping as sandbox_from_mapping,
    sandbox_to_mapping as sandbox_to_mapping,
    state_from_mapping as state_from_mapping,
    state_to_mapping as state_to_mapping,
    task_from_mapping as task_from_mapping,
    task_to_mapping as task_to_mapping,
)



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
