"""Workflow node input/output bindings to durable checkpoints."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol

from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from krelcode.contracts.plan import PlanNode
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord


@dataclass(frozen=True)
class WorkflowNodeCheckpointBinding:
    binding_id: str
    task_id: str
    plan_id: str
    plan_revision_id: str
    node_id: str
    checkpoint_id: str
    runtime_task_id: str = ""
    input_digest: str = ""
    output_digest: str = ""
    input_refs: tuple[str, ...] = ()
    output_refs: tuple[str, ...] = ()
    state_digest: str = ""
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "binding_id", "task_id", "plan_id", "plan_revision_id",
            "runtime_task_id",
            "node_id", "checkpoint_id", "input_digest", "output_digest",
            "state_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.binding_id, self.task_id, self.plan_id,
            self.node_id, self.checkpoint_id,
        )):
            raise ValueError("WorkflowNodeCheckpointBinding 缺少必要字段")
        for name in ("input_refs", "output_refs"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_id": self.binding_id,
            "task_id": self.task_id,
            "runtime_task_id": self.runtime_task_id,
            "plan_id": self.plan_id,
            "plan_revision_id": self.plan_revision_id,
            "node_id": self.node_id,
            "checkpoint_id": self.checkpoint_id,
            "input_digest": self.input_digest,
            "output_digest": self.output_digest,
            "input_refs": list(self.input_refs),
            "output_refs": list(self.output_refs),
            "state_digest": self.state_digest,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object],
    ) -> "WorkflowNodeCheckpointBinding":
        metadata = raw.get("metadata")
        input_refs_raw = raw.get("input_refs")
        output_refs_raw = raw.get("output_refs")
        if input_refs_raw is not None and not isinstance(input_refs_raw, list):
            raise ValueError(
                "WorkflowNodeCheckpointBinding.input_refs 必须是列表")
        if output_refs_raw is not None and not isinstance(
            output_refs_raw, list
        ):
            raise ValueError(
                "WorkflowNodeCheckpointBinding.output_refs 必须是列表")
        return cls(
            binding_id=str(raw.get("binding_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            runtime_task_id=str(raw.get("runtime_task_id") or ""),
            plan_id=str(raw.get("plan_id") or ""),
            plan_revision_id=str(raw.get("plan_revision_id") or ""),
            node_id=str(raw.get("node_id") or ""),
            checkpoint_id=str(raw.get("checkpoint_id") or ""),
            input_digest=str(raw.get("input_digest") or ""),
            output_digest=str(raw.get("output_digest") or ""),
            input_refs=tuple(
                str(item) for item in (
                    input_refs_raw
                    if isinstance(input_refs_raw, list) else ())),
            output_refs=tuple(
                str(item) for item in (
                    output_refs_raw
                    if isinstance(output_refs_raw, list) else ())),
            state_digest=str(raw.get("state_digest") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}
            ),
        )


class WorkflowCheckpointBindingStorePort(Protocol):
    def bind(
        self,
        binding: WorkflowNodeCheckpointBinding,
        checkpoint: RuntimeCheckpointRef,
    ) -> WorkflowNodeCheckpointBinding: ...

    def get(self, binding_id: str) -> WorkflowNodeCheckpointBinding | None: ...

    def for_node(
        self,
        task_id: str,
        node_id: str,
        plan_revision_id: str = "",
    ) -> WorkflowNodeCheckpointBinding | None: ...


class WorkflowCheckpointReuseStatus(str, Enum):
    REUSE = "reuse"
    REEXECUTE = "reexecute"
    QUERY_SIDE_EFFECT = "query_side_effect"


@dataclass(frozen=True)
class WorkflowCheckpointReuseDecision:
    node_id: str
    status: WorkflowCheckpointReuseStatus | str
    reason: str
    binding_id: str = ""
    checkpoint_id: str = ""
    input_digest: str = ""
    output_digest: str = ""
    output_refs: tuple[str, ...] = ()
    side_effect_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "node_id", "reason", "binding_id", "checkpoint_id",
            "input_digest", "output_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.node_id:
            raise ValueError(
                "WorkflowCheckpointReuseDecision.node_id 不能为空")
        object.__setattr__(
            self,
            "status",
            WorkflowCheckpointReuseStatus(self.status),
        )
        object.__setattr__(
            self,
            "output_refs",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.output_refs
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "side_effect_ids",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.side_effect_ids
                if str(item).strip()
            )),
        )

    @property
    def reusable(self) -> bool:
        return (
            WorkflowCheckpointReuseStatus(self.status)
            is WorkflowCheckpointReuseStatus.REUSE
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "status": WorkflowCheckpointReuseStatus(self.status).value,
            "reason": self.reason,
            "binding_id": self.binding_id,
            "checkpoint_id": self.checkpoint_id,
            "input_digest": self.input_digest,
            "output_digest": self.output_digest,
            "output_refs": list(self.output_refs),
            "side_effect_ids": list(self.side_effect_ids),
        }


def evaluate_workflow_checkpoint_reuse(
    *,
    node_id: str,
    binding: WorkflowNodeCheckpointBinding | None,
    checkpoint: RuntimeCheckpointRef | None,
    plan_id: str,
    plan_revision_id: str,
    inputs: Mapping[str, object],
    side_effects: tuple[TaskSideEffectRecord, ...] = (),
) -> WorkflowCheckpointReuseDecision:
    """Decide whether one node result can be reused without re-execution."""

    if binding is None:
        return WorkflowCheckpointReuseDecision(
            node_id=node_id,
            status=WorkflowCheckpointReuseStatus.REEXECUTE,
            reason="no workflow checkpoint binding",
        )
    unresolved_effects = tuple(
        effect for effect in side_effects
        if SideEffectStatus(effect.status) in {
            SideEffectStatus.PENDING,
            SideEffectStatus.UNKNOWN,
            SideEffectStatus.COMPENSATION_FAILED,
        }
    )
    if unresolved_effects:
        return WorkflowCheckpointReuseDecision(
            node_id=node_id,
            status=WorkflowCheckpointReuseStatus.QUERY_SIDE_EFFECT,
            reason="side effects require authoritative reconciliation",
            binding_id=binding.binding_id,
            checkpoint_id=binding.checkpoint_id,
            input_digest=binding.input_digest,
            output_digest=binding.output_digest,
            output_refs=binding.output_refs,
            side_effect_ids=tuple(
                effect.effect_id for effect in unresolved_effects),
        )
    if (
        binding.plan_id != str(plan_id or "").strip()
        or binding.plan_revision_id != str(
            plan_revision_id or "").strip()
    ):
        return WorkflowCheckpointReuseDecision(
            node_id=node_id,
            status=WorkflowCheckpointReuseStatus.REEXECUTE,
            reason="workflow binding belongs to another plan revision",
            binding_id=binding.binding_id,
            checkpoint_id=binding.checkpoint_id,
        )
    current_input_digest = input_digest(inputs)
    if binding.input_digest != current_input_digest:
        return WorkflowCheckpointReuseDecision(
            node_id=node_id,
            status=WorkflowCheckpointReuseStatus.REEXECUTE,
            reason="workflow node input digest changed",
            binding_id=binding.binding_id,
            checkpoint_id=binding.checkpoint_id,
            input_digest=binding.input_digest,
        )
    if checkpoint is None:
        return WorkflowCheckpointReuseDecision(
            node_id=node_id,
            status=WorkflowCheckpointReuseStatus.REEXECUTE,
            reason="workflow checkpoint is unavailable",
            binding_id=binding.binding_id,
            checkpoint_id=binding.checkpoint_id,
            input_digest=binding.input_digest,
        )
    if checkpoint.checkpoint_id != binding.checkpoint_id:
        return WorkflowCheckpointReuseDecision(
            node_id=node_id,
            status=WorkflowCheckpointReuseStatus.REEXECUTE,
            reason="workflow checkpoint identity changed",
            binding_id=binding.binding_id,
            checkpoint_id=binding.checkpoint_id,
        )
    if not checkpoint.safe_to_resume:
        return WorkflowCheckpointReuseDecision(
            node_id=node_id,
            status=WorkflowCheckpointReuseStatus.REEXECUTE,
            reason="workflow checkpoint is not safe to reuse",
            binding_id=binding.binding_id,
            checkpoint_id=binding.checkpoint_id,
        )
    if binding.state_digest and checkpoint.digest and (
        binding.state_digest != checkpoint.digest
    ):
        return WorkflowCheckpointReuseDecision(
            node_id=node_id,
            status=WorkflowCheckpointReuseStatus.REEXECUTE,
            reason="workflow checkpoint digest changed",
            binding_id=binding.binding_id,
            checkpoint_id=binding.checkpoint_id,
        )
    if not binding.output_digest:
        return WorkflowCheckpointReuseDecision(
            node_id=node_id,
            status=WorkflowCheckpointReuseStatus.REEXECUTE,
            reason="workflow output is missing",
            binding_id=binding.binding_id,
            checkpoint_id=binding.checkpoint_id,
        )
    return WorkflowCheckpointReuseDecision(
        node_id=node_id,
        status=WorkflowCheckpointReuseStatus.REUSE,
        reason="matching workflow checkpoint and input digest",
        binding_id=binding.binding_id,
        checkpoint_id=binding.checkpoint_id,
        input_digest=binding.input_digest,
        output_digest=binding.output_digest,
        output_refs=binding.output_refs,
    )


def input_digest(value: Mapping[str, object]) -> str:
    return hashlib.sha256(json.dumps(
        dict(value),
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    ).encode("utf-8")).hexdigest()


def bind_plan_node_checkpoint(
    *,
    task_id: str,
    runtime_task_id: str = "",
    plan_id: str,
    plan_revision_id: str,
    node: PlanNode,
    checkpoint: RuntimeCheckpointRef,
    inputs: Mapping[str, object],
    outputs: Mapping[str, object],
    metadata: Mapping[str, object] | None = None,
) -> WorkflowNodeCheckpointBinding:
    """Create a deterministic node checkpoint binding from exact I/O."""

    effective_runtime_task_id = str(
        runtime_task_id or checkpoint.task_id or "").strip()
    if (
        checkpoint.task_id
        and effective_runtime_task_id
        and checkpoint.task_id != effective_runtime_task_id
    ):
        raise ValueError("Checkpoint task 与 Workflow runtime task 不匹配")
    identity = ":".join((
        task_id,
        plan_id,
        plan_revision_id,
        node.id,
        checkpoint.checkpoint_id,
    ))
    binding_id = "workflow-binding-" + hashlib.sha256(
        identity.encode("utf-8")).hexdigest()[:24]
    return WorkflowNodeCheckpointBinding(
        binding_id=binding_id,
        task_id=task_id,
        runtime_task_id=effective_runtime_task_id,
        plan_id=plan_id,
        plan_revision_id=plan_revision_id,
        node_id=node.id,
        checkpoint_id=checkpoint.checkpoint_id,
        input_digest=input_digest(inputs),
        output_digest=input_digest(outputs),
        input_refs=tuple(sorted(inputs)),
        output_refs=tuple(sorted(outputs)),
        state_digest=checkpoint.digest,
        metadata=metadata or {},
    )


__all__ = [
    "WorkflowCheckpointReuseDecision",
    "WorkflowCheckpointReuseStatus",
    "WorkflowCheckpointBindingStorePort",
    "WorkflowNodeCheckpointBinding",
    "bind_plan_node_checkpoint",
    "evaluate_workflow_checkpoint_reuse",
    "input_digest",
]
