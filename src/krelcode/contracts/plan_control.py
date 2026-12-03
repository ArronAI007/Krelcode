"""Structured plan control surface exposed to tools and the user."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional, Sequence

from krelcode.contracts.plan import PlanApprovalStatus, PlanControlMode, PlanJoinDecision, PlanNode, PlanNodeStatus, PlanRevision, PlanRole, _coerce_float, _plan_join_decision, _validate_nodes
def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


@dataclass(frozen=True)
class PlanControl:
    mode: PlanControlMode | str
    revision: PlanRevision
    nodes: tuple[PlanNode, ...] = ()
    approval: PlanApprovalStatus | str = PlanApprovalStatus.NONE
    revision_history: tuple[PlanRevision, ...] = ()
    updated_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", PlanControlMode(self.mode))
        object.__setattr__(self, "approval", PlanApprovalStatus(self.approval))
        object.__setattr__(self, "nodes", tuple(self.nodes))
        object.__setattr__(
            self, "revision_history", tuple(self.revision_history))
        _validate_nodes(self.nodes, PlanControlMode(self.mode))
        object.__setattr__(self, "updated_at", max(0.0, float(self.updated_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def active_nodes(self) -> tuple[PlanNode, ...]:
        return tuple(
            node for node in self.nodes
            if node.status in {
                PlanNodeStatus.WAITING,
                PlanNodeStatus.IN_PROGRESS,
            })

    @property
    def completed_ids(self) -> tuple[str, ...]:
        return tuple(
            node.id for node in self.nodes
            if node.status is PlanNodeStatus.COMPLETED)

    def nodes_for_role(self, role: PlanRole | str) -> tuple[PlanNode, ...]:
        resolved = PlanRole(role)
        return tuple(node for node in self.nodes if node.role is resolved)

    @property
    def planner_nodes(self) -> tuple[PlanNode, ...]:
        return self.nodes_for_role(PlanRole.PLANNER)

    @property
    def executor_nodes(self) -> tuple[PlanNode, ...]:
        return self.nodes_for_role(PlanRole.EXECUTOR)

    @property
    def verifier_nodes(self) -> tuple[PlanNode, ...]:
        return self.nodes_for_role(PlanRole.VERIFIER)

    def with_approval(
        self,
        approval: PlanApprovalStatus | str,
    ) -> "PlanControl":
        return PlanControl(
            mode=self.mode,
            revision=self.revision,
            nodes=self.nodes,
            approval=PlanApprovalStatus(approval),
            revision_history=self.revision_history,
            updated_at=self.updated_at,
            metadata=self.metadata,
        )

    def revise(
        self,
        nodes: Sequence[PlanNode],
        *,
        trigger_observation_id: str = "",
        trigger_fact: str = "",
        mode: Optional[PlanControlMode | str] = None,
        approval: Optional[PlanApprovalStatus | str] = None,
    ) -> "PlanControl":
        new_nodes = tuple(nodes)
        previous = {
            node.id: node for node in self.nodes
        }
        current = {
            node.id: node for node in new_nodes
        }
        previous_completed = set(self.completed_ids)
        missing_completed = previous_completed - {
            node_id for node_id, node in current.items()
            if node.status is PlanNodeStatus.COMPLETED
        }
        if missing_completed:
            raise ValueError(
                "重规划不能删除或回退已完成节点: "
                + ", ".join(sorted(missing_completed)))
        for node_id in previous_completed & set(current):
            old = previous[node_id]
            new = current[node_id]
            immutable = (
                "objective", "depends_on", "parallel_group", "owner",
                "acceptance_checks", "dependency_policy",
                "min_successful_dependencies",
            )
            changed = tuple(
                name for name in immutable
                if getattr(new, name) != getattr(old, name)
            )
            if changed:
                raise ValueError(
                    "重规划不能改写已完成节点 "
                    f"{node_id} 的字段: {', '.join(changed)}")
            if not set(old.evidence_refs).issubset(new.evidence_refs):
                raise ValueError(
                    f"重规划不能删除已完成节点 {node_id} 的 evidence_refs")
        added = tuple(sorted(set(current) - set(previous)))
        removed = tuple(sorted(set(previous) - set(current)))
        modified = tuple(sorted(
            node_id for node_id in set(previous) & set(current)
            if previous[node_id] != current[node_id]
        ))
        resolved_mode = PlanControlMode(mode or self.mode)
        if (
            self.nodes
            and (
                added or removed or modified
                or resolved_mode is not PlanControlMode(self.mode)
            )
            and not trigger_fact.strip()
        ):
            raise ValueError("计划修订必须提供 trigger_fact")
        payload = {
            "mode": resolved_mode.value,
            "parent": self.revision.revision_id,
            "trigger_observation_id": trigger_observation_id,
            "trigger_fact": trigger_fact,
            "nodes": [node.as_dict() for node in new_nodes],
        }
        revision_hash = hashlib.sha256(json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()
        revision = PlanRevision(
            revision_id=f"plan-{revision_hash[:16]}",
            parent_revision_id=self.revision.revision_id,
            trigger_observation_id=trigger_observation_id,
            trigger_fact=trigger_fact,
            preserved_completed_ids=tuple(sorted(
                previous_completed & set(current))),
            added_ids=added,
            removed_ids=removed,
            modified_ids=modified,
            created_at=time.time(),
        )
        history = (
            *self.revision_history,
            self.revision,
        )
        return PlanControl(
            mode=resolved_mode,
            revision=revision,
            nodes=new_nodes,
            approval=(
                self.approval if approval is None
                else PlanApprovalStatus(approval)
            ),
            revision_history=history,
            updated_at=revision.created_at,
            metadata=self.metadata,
        )

    @classmethod
    def empty(
        cls,
        mode: PlanControlMode | str = PlanControlMode.TODO,
    ) -> "PlanControl":
        return cls(
            mode=mode,
            revision=PlanRevision(
                revision_id="plan-root",
                trigger_fact="plan initialized",
                created_at=time.time(),
            ),
            nodes=(),
            approval=PlanApprovalStatus.NONE,
            updated_at=time.time(),
        )

    @classmethod
    def from_nodes(
        cls,
        nodes: Sequence[PlanNode],
        *,
        mode: PlanControlMode | str = PlanControlMode.TODO,
        approval: PlanApprovalStatus | str = PlanApprovalStatus.NONE,
        trigger_observation_id: str = "",
        trigger_fact: str = "",
    ) -> "PlanControl":
        control = cls.empty(mode)
        return control.revise(
            nodes,
            mode=mode,
            approval=approval,
            trigger_observation_id=trigger_observation_id,
            trigger_fact=trigger_fact,
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "mode": PlanControlMode(self.mode).value,
            "revision": self.revision.as_dict(),
            "nodes": [node.as_dict() for node in self.nodes],
            "approval": PlanApprovalStatus(self.approval).value,
            "revision_history": [
                item.as_dict() for item in self.revision_history
            ],
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "PlanControl":
        revision_raw = raw.get("revision")
        revision = (
            PlanRevision.from_mapping(revision_raw)
            if isinstance(revision_raw, Mapping)
            else PlanRevision(revision_id="plan-root")
        )
        nodes_raw = raw.get("nodes")
        nodes = tuple(
            PlanNode.from_mapping(item)
            for item in (nodes_raw if isinstance(nodes_raw, list) else ())
            if isinstance(item, Mapping)
        )
        history_raw = raw.get("revision_history")
        history = tuple(
            PlanRevision.from_mapping(item)
            for item in (
                history_raw if isinstance(history_raw, list) else ()
            )
            if isinstance(item, Mapping)
        )
        return cls(
            mode=str(raw.get("mode") or "todo"),
            revision=revision,
            nodes=nodes,
            approval=str(raw.get("approval") or "none"),
            revision_history=history,
            updated_at=_coerce_float(raw.get("updated_at")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TodoControl:
    """Lightweight ordered control for short, feedback-heavy tasks."""

    control: PlanControl
    mode = PlanControlMode.TODO
    requires_approval = False
    supports_parallel = False

    def __post_init__(self) -> None:
        if PlanControlMode(self.control.mode) is not self.mode:
            raise ValueError("TodoControl 只接受 todo 计划")

    def ready_nodes(self) -> tuple[PlanNode, ...]:
        return PlanScheduler().runnable_nodes(self.control)


@dataclass(frozen=True)
class PlanModeControl:
    """Read-only exploration followed by explicit human approval."""

    control: PlanControl
    mode = PlanControlMode.PLAN_MODE
    requires_approval = True
    supports_parallel = False

    def __post_init__(self) -> None:
        if PlanControlMode(self.control.mode) is not self.mode:
            raise ValueError("PlanModeControl 只接受 plan_mode 计划")

    def ready_nodes(self) -> tuple[PlanNode, ...]:
        if self.control.approval is not PlanApprovalStatus.APPROVED:
            return ()
        return PlanScheduler().runnable_nodes(self.control)[:1]


@dataclass(frozen=True)
class PlannerExecutorControl:
    """Role-aware planner/executor/verifier control for complex tasks."""

    control: PlanControl
    mode = PlanControlMode.PLANNER_EXECUTOR
    requires_approval = False
    supports_parallel = True

    def __post_init__(self) -> None:
        if PlanControlMode(self.control.mode) is not self.mode:
            raise ValueError(
                "PlannerExecutorControl 只接受 planner_executor 计划")
        roles = {node.role for node in self.control.nodes}
        required = {
            PlanRole.PLANNER,
            PlanRole.EXECUTOR,
            PlanRole.VERIFIER,
        }
        if self.control.nodes and not required.issubset(roles):
            missing = ", ".join(sorted(role.value for role in required - roles))
            raise ValueError(
                "planner_executor 计划缺少角色 owner: " + missing)

    def ready_nodes(self) -> tuple[PlanNode, ...]:
        if self.control.approval is PlanApprovalStatus.PENDING:
            return ()
        return PlanScheduler().runnable_nodes(self.control)


class PlanScheduler:
    """Return nodes that can run under dependency and parallel constraints."""

    def dependency_decision(
        self,
        control: PlanControl,
        node: PlanNode,
    ) -> PlanJoinDecision:
        return _plan_join_decision(node, control.nodes)

    def ready_nodes(self, control: PlanControl) -> tuple[PlanNode, ...]:
        ready = [
            node for node in control.nodes
            if node.status is PlanNodeStatus.PENDING
            and self.dependency_decision(control, node).ready
        ]
        return tuple(sorted(
            ready,
            key=lambda node: (
                node.parallel_group,
                node.id,
            ),
        ))

    def runnable_nodes(self, control: PlanControl) -> tuple[PlanNode, ...]:
        if control.approval is PlanApprovalStatus.PENDING:
            return ()
        ready = self.ready_nodes(control)
        if PlanControlMode(control.mode) is PlanControlMode.PLANNER_EXECUTOR:
            return ready
        return ready[:1]

    def parallel_groups(self, control: PlanControl) -> Mapping[str, tuple[str, ...]]:
        groups: dict[str, list[str]] = {}
        for node in control.nodes:
            if node.parallel_group:
                groups.setdefault(node.parallel_group, []).append(node.id)
        return MappingProxyType({
            key: tuple(sorted(value)) for key, value in groups.items()
        })

    def execution_wave(self, control: PlanControl) -> tuple[PlanNode, ...]:
        """Return one dependency-safe frontier, including parallel siblings."""
        return self.runnable_nodes(control)
