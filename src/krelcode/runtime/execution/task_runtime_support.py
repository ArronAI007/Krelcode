"""Small helpers shared by the task runtime and its mixins."""

from __future__ import annotations

import time
from typing import Mapping
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.memory_governance import MemoryAccessGrant
from krelcode.contracts.environment_models import MountMode, NetworkMode
from krelcode.contracts.task_lifecycle import TaskRecoveryCheck


def _capability_grant_for_task(
    task_id: str,
    task: RuntimeTask,
) -> TaskCapabilityGrant | None:
    contract = task.sandbox.environment
    if contract is None:
        return None
    required_features = contract.metadata.get("required_features", ())
    features = {
        str(item) for item in required_features
        if str(item).strip()
    } if isinstance(
        required_features, (list, tuple, set, frozenset)
    ) else set()
    devices = contract.metadata.get("required_devices", ())
    raw_memory_access = contract.metadata.get("memory_access")
    memory_access = (
        MemoryAccessGrant.from_mapping(raw_memory_access)
        if isinstance(raw_memory_access, Mapping) else None
    )
    return TaskCapabilityGrant(
        grant_id="",
        task_id=task_id,
        tenant_id=task.identity.tenant_id,
        network_domains=contract.network.allowed_domains,
        mount_ids=tuple(
            str(item.metadata.get("mount_id") or item.target)
            for item in contract.mounts
        ),
        secret_names=tuple(item.name for item in contract.secrets),
        package_install=bool(contract.packages),
        browser="browser" in features,
        devices=(
            tuple(str(item) for item in devices)
            if isinstance(devices, (list, tuple, set, frozenset))
            else ()
        ),
        read_roots=(
            str(task.sandbox.metadata.get("workspace_root") or ""),
        ),
        write_roots=tuple(
            item.target for item in contract.mounts
            if MountMode(item.mode) is MountMode.READ_WRITE
        ),
        require_network_enforcement=bool(
            contract.network.require_enforcement
            or contract.metadata.get("require_network_enforcement")
            or NetworkMode(contract.network.mode) is NetworkMode.DENY
        ),
        require_domain_acl_enforcement=bool(
            contract.metadata.get("require_domain_acl_enforcement")
            or (
                NetworkMode(contract.network.mode) is NetworkMode.ALLOWLIST
                and contract.network.require_enforcement
            )
        ),
        require_secret_isolation=bool(
            contract.secrets
            or contract.metadata.get("require_secret_isolation")
        ),
        require_minimum_isolation=str(
            contract.metadata.get("minimum_isolation") or ""),
        memory_access=memory_access,
        metadata={
            **dict(task.attribution.to_dict()),
            "agent_id": task.attribution.agent_id,
            "project_id": task.attribution.project_id,
            "workload_id": task.attribution.workload_id,
        },
    )


def _wait_resume_budget_check(
    task: RuntimeTask,
    state: RuntimeTaskState,
) -> TaskRecoveryCheck:
    continuation = state.continuation or task.continuation
    budget = (
        continuation.remaining_budget
        if continuation is not None
        else task.application.budget
    )
    exhausted = [
        name for name in (
            "max_steps",
            "max_tokens",
            "max_cost_usd",
            "max_tool_calls",
            "max_subagents",
            "max_high_risk_actions",
        )
        if (
            getattr(budget, name, None) is not None
            and float(getattr(budget, name)) <= 0
        )
    ]
    now = time.time()
    deadline_exhausted = (
        state.deadline_at is not None
        and state.deadline_at <= now
    )
    passed = not exhausted and not deadline_exhausted
    return TaskRecoveryCheck(
        code="wait.budget_revalidation",
        passed=passed,
        reason=(
            ""
            if passed
            else (
                "task deadline exhausted"
                if deadline_exhausted
                else "task budget exhausted: " + ", ".join(exhausted)
            )
        ),
        evidence={
            "exhausted_dimensions": exhausted,
            "deadline_at": state.deadline_at,
        },
    )
