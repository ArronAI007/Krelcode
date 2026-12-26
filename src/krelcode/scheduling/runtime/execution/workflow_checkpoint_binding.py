"""Checkpoint binding and fallback decisions for workflow runs."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

import hashlib
import time
from typing import Mapping
from krelcode.contracts.checkpoint import CheckpointTrigger
from krelcode.contracts.plan import PlanNode
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_state import RuntimeCheckpointRef, RuntimeTaskState
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.contracts.workflow_checkpoint import WorkflowCheckpointReuseDecision, WorkflowNodeCheckpointBinding, bind_plan_node_checkpoint, evaluate_workflow_checkpoint_reuse
from krelcode.contracts.workflow_execution import WorkflowNodeExecution


class WorkflowCheckpointMixin:
        def _ensure_checkpoint_binding(
            self,
            control: PlanControl,
            node: PlanNode,
            execution: WorkflowNodeExecution,
            state: RuntimeTaskState,
            inputs: Mapping[str, object],
            result: str,
        ) -> WorkflowNodeCheckpointBinding:
            existing = self.binding_store.for_node(
                self.run_id,
                node.id,
                control.revision.revision_id,
            )
            if (
                existing is not None
                and existing.plan_revision_id == control.revision.revision_id
                and existing.runtime_task_id == state.task_id
            ):
                return existing
            checkpoint = state.checkpoint
            if checkpoint is None:
                checkpoint = self.runtime.request_checkpoint(
                    state.task_id,
                    CheckpointTrigger.SIDE_EFFECT_AFTER,
                    reason="workflow node completed",
                    metadata={
                        "workflow_run_id": self.run_id,
                        "workflow_node_id": node.id,
                    },
                )
            if checkpoint is None:
                checkpoint = self._fallback_checkpoint(state, node, result)
                state = self.runtime.record_checkpoint(state.task_id, checkpoint)
                checkpoint = state.checkpoint or checkpoint
            outputs = self.output_projector.project(
                node=node, state=state, result=result)
            binding = bind_plan_node_checkpoint(
                task_id=self.run_id,
                runtime_task_id=state.task_id,
                plan_id=self._plan_id(control),
                plan_revision_id=control.revision.revision_id,
                node=node,
                checkpoint=checkpoint,
                inputs=inputs,
                outputs=outputs,
                metadata={
                    "workflow_run_id": self.run_id,
                    "workflow_node_id": node.id,
                },
            )
            return self.binding_store.bind(binding, checkpoint)


        def _checkpoint_decision(
            self,
            control: PlanControl,
            node: PlanNode,
            inputs: Mapping[str, object],
        ) -> WorkflowCheckpointReuseDecision:
            binding = self.binding_store.for_node(
                self.run_id,
                node.id,
                control.revision.revision_id,
            )
            checkpoint: RuntimeCheckpointRef | None = None
            side_effects: tuple[TaskSideEffectRecord, ...] = ()
            if binding is not None and binding.runtime_task_id:
                try:
                    state = self.runtime.inspect(binding.runtime_task_id)
                except KeyError:
                    state = None
                if state is not None:
                    checkpoint = state.checkpoint
                    side_effects = state.side_effects
            return evaluate_workflow_checkpoint_reuse(
                node_id=node.id,
                binding=binding,
                checkpoint=checkpoint,
                plan_id=self._plan_id(control),
                plan_revision_id=control.revision.revision_id,
                inputs=inputs,
                side_effects=side_effects,
            )


        def _fallback_checkpoint(
            self,
            state: RuntimeTaskState,
            node: PlanNode,
            result: str,
        ) -> RuntimeCheckpointRef:
            pending = tuple(
                item.effect_id for item in state.side_effects
                if SideEffectStatus(item.status) in {
                    SideEffectStatus.PENDING,
                    SideEffectStatus.UNKNOWN,
                    SideEffectStatus.COMPENSATION_FAILED,
                }
            )
            return RuntimeCheckpointRef(
                checkpoint_id=(
                    f"workflow-node-{state.task_id}-{state.sequence}"),
                kind="workflow_node",
                session_id="",
                turn_id=state.turn_id,
                task_id=state.task_id,
                digest=hashlib.sha256(
                    result.encode("utf-8")).hexdigest(),
                safe_to_resume=not pending,
                state_snapshot_id=self.runtime.state_ref(state.task_id).state_id,
                pending_side_effects=pending,
                created_at=time.time(),
                metadata={"workflow_node_id": node.id},
            )


        @staticmethod
        def _with_nodes(
            control: PlanControl,
            nodes: Mapping[str, PlanNode],
        ) -> PlanControl:
            return PlanControl(
                mode=control.mode,
                revision=control.revision,
                nodes=tuple(nodes[node.id] for node in control.nodes),
                approval=control.approval,
                revision_history=control.revision_history,
                updated_at=time.time(),
                metadata=control.metadata,
            )
