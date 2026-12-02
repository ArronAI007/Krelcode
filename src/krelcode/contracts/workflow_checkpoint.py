"""Workflow node input/output bindings to durable checkpoints."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Protocol

from .runtime import RuntimeCheckpointRef
from .plan import PlanNode


@dataclass(frozen=True)
class WorkflowNodeCheckpointBinding:
    binding_id: str
    task_id: str
    plan_id: str
    plan_revision_id: str
    node_id: str
    checkpoint_id: str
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
    ) -> WorkflowNodeCheckpointBinding | None: ...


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
    plan_id: str,
    plan_revision_id: str,
    node: PlanNode,
    checkpoint: RuntimeCheckpointRef,
    inputs: Mapping[str, object],
    outputs: Mapping[str, object],
    metadata: Mapping[str, object] | None = None,
) -> WorkflowNodeCheckpointBinding:
    """Create a deterministic node checkpoint binding from exact I/O."""

    if checkpoint.task_id and checkpoint.task_id != task_id:
        raise ValueError("Checkpoint task 与 Workflow node 不匹配")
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
    "WorkflowCheckpointBindingStorePort",
    "WorkflowNodeCheckpointBinding",
    "bind_plan_node_checkpoint",
    "input_digest",
]
