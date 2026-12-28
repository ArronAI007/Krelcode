"""Structured task planning and execution-control contracts."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping as MappingABC
from collections.abc import Sequence as SequenceABC
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Sequence

class PlanControlMode(str, Enum):
    TODO = "todo"
    PLAN_MODE = "plan_mode"
    PLANNER_EXECUTOR = "planner_executor"

class PlanApprovalStatus(str, Enum):
    NONE = "none"
    PENDING = "pending"
    APPROVED = "approved"
    CANCELLED = "cancelled"

class PlanNodeStatus(str, Enum):
    PENDING = "pending"
    WAITING = "waiting"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"

    @property
    def terminal(self) -> bool:
        return self in {
            PlanNodeStatus.COMPLETED,
            PlanNodeStatus.FAILED,
            PlanNodeStatus.CANCELLED,
            PlanNodeStatus.SKIPPED,
        }

class PlanDependencyPolicy(str, Enum):
    """How a node's incoming dependency branches form a join."""

    ALL_SUCCESS = "all_success"
    ALL_TERMINAL = "all_terminal"
    ANY_SUCCESS = "any_success"

class PlanRole(str, Enum):
    PLANNER = "planner"
    EXECUTOR = "executor"
    VERIFIER = "verifier"
    REVIEWER = "reviewer"
    OWNER = "owner"

@dataclass(frozen=True)
class PlanNode:
    id: str
    objective: str
    status: PlanNodeStatus | str = PlanNodeStatus.PENDING
    depends_on: tuple[str, ...] = ()
    parallel_group: str = ""
    owner: str = ""
    #: 节点执行上下文：inherit（继承父 turn host）| isolated（独立 AgentLoop/子代理）
    context_isolation: str = "inherit"
    #: 声明节点会写入的工作区路径（相对路径）；并行组内重叠会被拒绝
    write_paths: tuple[str, ...] = ()
    acceptance_checks: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    dependency_policy: PlanDependencyPolicy | str = (
        PlanDependencyPolicy.ALL_SUCCESS)
    min_successful_dependencies: int = 0
    runtime_task_id: str = ""
    checkpoint_id: str = ""
    wait_id: str = ""
    approval_case_id: str = ""
    started_at: float = 0.0
    completed_at: float = 0.0
    retry_count: int = 0
    cancel_reason: str = ""
    #: 节点级执行约束（0 表示沿用任务/请求默认值）
    max_attempts: int = 1
    timeout_seconds: float = 0.0
    max_steps: int = 0
    max_tokens: int = 0

    def __post_init__(self) -> None:
        for name in (
            "id", "objective", "parallel_group", "owner",
            "runtime_task_id", "checkpoint_id", "wait_id",
            "approval_case_id",
            "cancel_reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.id:
            raise ValueError("PlanNode.id 不能为空")
        if not self.objective:
            raise ValueError(f"PlanNode.objective 不能为空: {self.id}")
        object.__setattr__(self, "status", PlanNodeStatus(self.status))
        for name in (
            "depends_on", "acceptance_checks", "evidence_refs", "write_paths",
        ):
            values = getattr(self, name)
            if isinstance(values, str):
                values = (values,)
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip()
                    for item in values
                    if str(item).strip()
                )),
            )
        if self.id in self.depends_on:
            raise ValueError(f"PlanNode 不能依赖自己: {self.id}")
        object.__setattr__(
            self,
            "dependency_policy",
            PlanDependencyPolicy(self.dependency_policy),
        )
        object.__setattr__(
            self,
            "min_successful_dependencies",
            max(0, int(self.min_successful_dependencies)),
        )
        if self.min_successful_dependencies > len(self.depends_on):
            raise ValueError(
                f"PlanNode {self.id} 的最小成功依赖数超过依赖总数")
        for name in ("started_at", "completed_at", "retry_count"):
            object.__setattr__(
                self, name, max(0, getattr(self, name)))
        if int(self.max_attempts) < 1:
            raise ValueError("PlanNode.max_attempts 必须 >= 1")
        if float(self.timeout_seconds) < 0:
            raise ValueError("PlanNode.timeout_seconds 不能为负")
        if int(self.max_steps) < 0 or int(self.max_tokens) < 0:
            raise ValueError("PlanNode.max_steps/max_tokens 不能为负")
        object.__setattr__(
            self, "max_attempts", min(11, max(1, int(self.max_attempts))))
        object.__setattr__(
            self, "timeout_seconds", max(0.0, float(self.timeout_seconds)))
        object.__setattr__(self, "max_steps", max(0, int(self.max_steps)))
        object.__setattr__(self, "max_tokens", max(0, int(self.max_tokens)))
        isolation = str(self.context_isolation or "inherit").strip().lower()
        if isolation not in {"inherit", "isolated"}:
            raise ValueError(
                f"PlanNode.context_isolation 只能是 inherit|isolated: {isolation!r}")
        object.__setattr__(self, "context_isolation", isolation)
        if (
            PlanNodeStatus(self.status) is PlanNodeStatus.COMPLETED
            and self.acceptance_checks
            and not self.evidence_refs
        ):
            raise ValueError(
                f"PlanNode {self.id} 已完成但缺少 evidence_refs")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def role(self) -> PlanRole:
        """Resolve the node owner's control role.

        Owners use either a role name (``verifier``), a role-qualified
        principal (``executor:backend``), or metadata ``{"role": "planner"}``.
        Unknown principals remain regular executors.
        """
        raw = self.metadata.get("role")
        if raw is None and self.owner:
            raw = self.owner.partition(":")[0]
        try:
            return PlanRole(str(raw or PlanRole.EXECUTOR.value))
        except ValueError:
            return PlanRole.EXECUTOR

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "objective": self.objective,
            "status": PlanNodeStatus(self.status).value,
            "depends_on": list(self.depends_on),
            "parallel_group": self.parallel_group,
            "owner": self.owner,
            "context_isolation": self.context_isolation,
            "write_paths": list(self.write_paths),
            "acceptance_checks": list(self.acceptance_checks),
            "evidence_refs": list(self.evidence_refs),
            "metadata": dict(self.metadata),
            "dependency_policy": PlanDependencyPolicy(
                self.dependency_policy).value,
            "min_successful_dependencies": self.min_successful_dependencies,
            "runtime_task_id": self.runtime_task_id,
            "checkpoint_id": self.checkpoint_id,
            "wait_id": self.wait_id,
            "approval_case_id": self.approval_case_id,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "retry_count": self.retry_count,
            "cancel_reason": self.cancel_reason,
            "max_attempts": self.max_attempts,
            "timeout_seconds": self.timeout_seconds,
            "max_steps": self.max_steps,
            "max_tokens": self.max_tokens,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "PlanNode":
        return cls(
            id=str(raw.get("id") or ""),
            objective=str(raw.get("objective") or raw.get("step") or ""),
            status=str(raw.get("status") or "pending"),
            depends_on=_string_tuple(raw.get("depends_on")),
            parallel_group=str(raw.get("parallel_group") or ""),
            owner=str(raw.get("owner") or ""),
            context_isolation=str(raw.get("context_isolation") or "inherit"),
            write_paths=_string_tuple(raw.get("write_paths")),
            acceptance_checks=_string_tuple(raw.get("acceptance_checks")),
            evidence_refs=_string_tuple(raw.get("evidence_refs")),
            metadata=_mapping(raw.get("metadata")),
            dependency_policy=str(
                raw.get("dependency_policy") or "all_success"),
            min_successful_dependencies=int(str(
                raw.get("min_successful_dependencies") or 0)),
            runtime_task_id=str(raw.get("runtime_task_id") or ""),
            checkpoint_id=str(raw.get("checkpoint_id") or ""),
            wait_id=str(raw.get("wait_id") or ""),
            approval_case_id=str(raw.get("approval_case_id") or ""),
            started_at=_coerce_float(raw.get("started_at")),
            completed_at=_coerce_float(raw.get("completed_at")),
            retry_count=max(0, int(str(raw.get("retry_count") or 0))),
            cancel_reason=str(raw.get("cancel_reason") or ""),
            max_attempts=max(1, int(str(raw.get("max_attempts") or 1))),
            timeout_seconds=max(
                0.0, float(str(raw.get("timeout_seconds") or 0.0))),
            max_steps=max(0, int(str(raw.get("max_steps") or 0))),
            max_tokens=max(0, int(str(raw.get("max_tokens") or 0))),
        )

@dataclass(frozen=True)
class PlanJoinDecision:
    """Deterministic readiness and branch-control result for one node."""

    node_id: str
    policy: PlanDependencyPolicy | str
    ready: bool
    dependency_statuses: Mapping[str, PlanNodeStatus] = field(
        default_factory=dict)
    selected_dependency_ids: tuple[str, ...] = ()
    cancellation_node_ids: tuple[str, ...] = ()
    required_successes: int = 0
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "node_id", str(self.node_id or "").strip())
        if not self.node_id:
            raise ValueError("PlanJoinDecision.node_id 不能为空")
        object.__setattr__(
            self, "policy", PlanDependencyPolicy(self.policy))
        object.__setattr__(
            self,
            "dependency_statuses",
            MappingProxyType({
                str(key): PlanNodeStatus(value)
                for key, value in self.dependency_statuses.items()
            }),
        )
        for name in (
            "selected_dependency_ids",
            "cancellation_node_ids",
        ):
            object.__setattr__(
                self, name, _string_tuple(getattr(self, name)))
        object.__setattr__(
            self,
            "required_successes",
            max(0, int(self.required_successes)),
        )
        object.__setattr__(self, "ready", bool(self.ready))
        object.__setattr__(self, "reason", str(self.reason or ""))

    def to_dict(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "policy": PlanDependencyPolicy(self.policy).value,
            "ready": self.ready,
            "dependency_statuses": {
                key: PlanNodeStatus(value).value
                for key, value in self.dependency_statuses.items()
            },
            "selected_dependency_ids": list(
                self.selected_dependency_ids),
            "cancellation_node_ids": list(self.cancellation_node_ids),
            "required_successes": self.required_successes,
            "reason": self.reason,
        }

@dataclass(frozen=True)
class PlanRevision:
    revision_id: str
    parent_revision_id: str = ""
    trigger_observation_id: str = ""
    trigger_fact: str = ""
    preserved_completed_ids: tuple[str, ...] = ()
    added_ids: tuple[str, ...] = ()
    removed_ids: tuple[str, ...] = ()
    modified_ids: tuple[str, ...] = ()
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "revision_id", "parent_revision_id", "trigger_observation_id",
            "trigger_fact",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.revision_id:
            raise ValueError("PlanRevision.revision_id 不能为空")
        for name in (
            "preserved_completed_ids", "added_ids", "removed_ids",
            "modified_ids",
        ):
            object.__setattr__(
                self, name, _string_tuple(getattr(self, name)))
        object.__setattr__(self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def as_dict(self) -> dict[str, object]:
        return {
            "revision_id": self.revision_id,
            "parent_revision_id": self.parent_revision_id,
            "trigger_observation_id": self.trigger_observation_id,
            "trigger_fact": self.trigger_fact,
            "preserved_completed_ids": list(self.preserved_completed_ids),
            "added_ids": list(self.added_ids),
            "removed_ids": list(self.removed_ids),
            "modified_ids": list(self.modified_ids),
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "PlanRevision":
        return cls(
            revision_id=str(raw.get("revision_id") or ""),
            parent_revision_id=str(raw.get("parent_revision_id") or ""),
            trigger_observation_id=str(
                raw.get("trigger_observation_id") or ""),
            trigger_fact=str(raw.get("trigger_fact") or ""),
            preserved_completed_ids=_string_tuple(
                raw.get("preserved_completed_ids")),
            added_ids=_string_tuple(raw.get("added_ids")),
            removed_ids=_string_tuple(raw.get("removed_ids")),
            modified_ids=_string_tuple(raw.get("modified_ids")),
            created_at=_coerce_float(raw.get("created_at")),
            metadata=_mapping(raw.get("metadata")),
        )



def _plan_join_decision(
    node: PlanNode,
    nodes: Sequence[PlanNode],
) -> PlanJoinDecision:
    by_id = {item.id: item for item in nodes}
    missing = tuple(
        dependency for dependency in node.depends_on
        if dependency not in by_id
    )
    if missing:
        raise ValueError(
            f"PlanNode {node.id} 依赖未知节点: "
            + ", ".join(missing))
    statuses = MappingProxyType({
        dependency: PlanNodeStatus(by_id[dependency].status)
        for dependency in node.depends_on
    })
    policy = PlanDependencyPolicy(node.dependency_policy)
    if not statuses:
        return PlanJoinDecision(
            node_id=node.id,
            policy=policy,
            ready=True,
            dependency_statuses=statuses,
            reason="root node",
        )
    completed = [
        dependency for dependency in node.depends_on
        if statuses[dependency] is PlanNodeStatus.COMPLETED
    ]
    completed.sort(key=lambda dependency: (
        by_id[dependency].completed_at
        if by_id[dependency].completed_at > 0 else float("inf"),
        dependency,
    ))
    if policy is PlanDependencyPolicy.ALL_SUCCESS:
        missing_success = [
            dependency for dependency in node.depends_on
            if statuses[dependency] is not PlanNodeStatus.COMPLETED
        ]
        return PlanJoinDecision(
            node_id=node.id,
            policy=policy,
            ready=not missing_success,
            dependency_statuses=statuses,
            selected_dependency_ids=(
                tuple(node.depends_on) if not missing_success else ()),
            required_successes=len(node.depends_on),
            reason=(
                "all dependencies succeeded"
                if not missing_success else
                "waiting for dependencies: " + ", ".join(missing_success)
            ),
        )
    required = (
        max(1, node.min_successful_dependencies)
        if policy is PlanDependencyPolicy.ANY_SUCCESS
        else node.min_successful_dependencies
    )
    if policy is PlanDependencyPolicy.ANY_SUCCESS:
        pinned = _string_tuple(node.metadata.get("join_winner_ids"))
        selected = (
            tuple(
                dependency for dependency in pinned
                if dependency in statuses
                and statuses[dependency] is PlanNodeStatus.COMPLETED
            )
            if pinned else tuple(completed[:required])
        )
        ready = len(selected) >= required
        selected_set = set(selected)
        persisted_cancellations = _string_tuple(
            node.metadata.get("join_cancelled_branch_ids"))
        cancellations = (
            tuple(
                dependency for dependency in persisted_cancellations
                if dependency in statuses
                and dependency not in selected_set
            )
            if persisted_cancellations and ready else
            tuple(
                dependency for dependency in node.depends_on
                if dependency not in selected_set
                and not statuses[dependency].terminal
            ) if ready else ()
        )
        if ready:
            reason = (
                (
                    "pinned any-success join selected branch: "
                    if pinned else
                    "any-success join selected branch: "
                )
                + ", ".join(selected))
        elif all(status.terminal for status in statuses.values()):
            reason = "all dependency branches terminated without enough success"
        else:
            reason = "waiting for at least one successful branch"
        return PlanJoinDecision(
            node_id=node.id,
            policy=policy,
            ready=ready,
            dependency_statuses=statuses,
            selected_dependency_ids=selected,
            cancellation_node_ids=cancellations,
            required_successes=required,
            reason=reason,
        )
    all_terminal = all(status.terminal for status in statuses.values())
    enough_success = len(completed) >= required
    return PlanJoinDecision(
        node_id=node.id,
        policy=policy,
        ready=all_terminal and enough_success,
        dependency_statuses=statuses,
        selected_dependency_ids=(
            tuple(completed) if all_terminal and enough_success else ()),
        required_successes=required,
        reason=(
            "all dependencies reached terminal state"
            if all_terminal and enough_success else
            (
                "waiting for all dependency branches to terminate"
                if not all_terminal else
                "not enough dependency branches succeeded"
            )
        ),
    )

def _validate_nodes(
    nodes: tuple[PlanNode, ...],
    mode: PlanControlMode,
) -> None:
    ids = [node.id for node in nodes]
    if len(ids) != len(set(ids)):
        raise ValueError("PlanNode.id 必须唯一")
    known = set(ids)
    for node in nodes:
        missing = set(node.depends_on) - known
        if missing:
            raise ValueError(
                f"PlanNode {node.id} 依赖未知节点: "
                + ", ".join(sorted(missing)))
        if node.status in {
            PlanNodeStatus.WAITING,
            PlanNodeStatus.IN_PROGRESS,
            PlanNodeStatus.COMPLETED,
        } and not _plan_join_decision(node, nodes).ready:
            dependencies = ", ".join(node.depends_on)
            if dependencies:
                raise ValueError(
                    f"PlanNode {node.id} 已开始但依赖策略未满足: "
                    + dependencies)
    visiting: set[str] = set()
    visited: set[str] = set()
    by_id = {node.id: node for node in nodes}

    def visit(node_id: str) -> None:
        if node_id in visiting:
            raise ValueError(f"计划依赖存在环: {node_id}")
        if node_id in visited:
            return
        visiting.add(node_id)
        for dep in by_id[node_id].depends_on:
            visit(dep)
        visiting.remove(node_id)
        visited.add(node_id)

    for node_id in ids:
        visit(node_id)
    active = [
        node for node in nodes
        if node.status is PlanNodeStatus.IN_PROGRESS
    ]
    if len(active) > 1:
        groups = {node.parallel_group for node in active}
        if (
            mode is not PlanControlMode.PLANNER_EXECUTOR
            or "" in groups
            or len(groups) != 1
        ):
            raise ValueError(
                "计划最多一个 in_progress；并行执行必须属于同一 "
                "parallel_group 且使用 planner_executor 模式")
    if mode is PlanControlMode.PLANNER_EXECUTOR and any(
        not node.owner for node in nodes
    ):
        raise ValueError("planner_executor 节点必须设置 owner")
    parallel_groups: dict[str, list[PlanNode]] = {}
    for node in nodes:
        if node.parallel_group:
            parallel_groups.setdefault(node.parallel_group, []).append(node)
    for group, members in parallel_groups.items():
        for index, left in enumerate(members):
            for right in members[index + 1:]:
                if _write_paths_overlap(left.write_paths, right.write_paths):
                    raise ValueError(
                        f"parallel_group {group} 节点写路径重叠: "
                        f"{left.id} <-> {right.id}")
    if mode is PlanControlMode.PLANNER_EXECUTOR:
        missing_evidence = [
            node.id for node in nodes
            if node.status is PlanNodeStatus.COMPLETED
            and not node.evidence_refs
        ]
        if missing_evidence:
            raise ValueError(
                "planner_executor 已完成节点缺少 evidence_refs: "
                + ", ".join(missing_evidence))
    if mode is PlanControlMode.PLANNER_EXECUTOR and nodes:
        roles = {node.role for node in nodes}
        required = {
            PlanRole.PLANNER,
            PlanRole.EXECUTOR,
            PlanRole.VERIFIER,
        }
        role_missing = required - roles
        if role_missing:
            raise ValueError(
                "planner_executor 计划缺少角色 owner: "
                + ", ".join(
                    sorted(role.value for role in role_missing)))

def by_id_status(
    nodes: Sequence[PlanNode],
    node_id: str,
) -> PlanNodeStatus:
    for node in nodes:
        if node.id == node_id:
            return PlanNodeStatus(node.status)
    raise ValueError(f"未知 PlanNode.id: {node_id}")

def _mapping(raw: object) -> dict[str, object]:
    return dict(raw) if isinstance(raw, MappingABC) else {}

def _string_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, SequenceABC) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(
        text for item in values
        if (text := str(item).strip())
    )

def _coerce_float(value: object) -> float:
    try:
        return max(0.0, float(str(value)))
    except (TypeError, ValueError):
        return 0.0

def _write_paths_overlap(
    left: tuple[str, ...],
    right: tuple[str, ...],
) -> bool:
    if not left or not right:
        return False

    def norm(path: str) -> str:
        value = str(path or "").strip().replace("\\", "/")
        while value.startswith("./"):
            value = value[2:]
        return value.rstrip("/")

    for a in left:
        na = norm(a)
        if not na:
            continue
        for b in right:
            nb = norm(b)
            if not nb:
                continue
            if na == nb or na.startswith(nb + "/") or nb.startswith(na + "/"):
                return True
    return False


__all__ = [
    "PlanApprovalStatus",
    "PlanControlMode",
    "PlanDependencyPolicy",
    "PlanJoinDecision",
    "PlanNode",
    "PlanNodeStatus",
    "PlanRevision",
    "PlanRole",
]

