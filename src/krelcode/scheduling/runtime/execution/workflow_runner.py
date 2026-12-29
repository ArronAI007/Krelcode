"""Execute ready Plan nodes through the existing Runtime task boundary."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator, Mapping, Sequence, cast

from krelcode.contracts.checkpoint import CheckpointTrigger
from krelcode.contracts.application import AcceptanceContract
from krelcode.contracts.observability_metrics import DEFAULT_LATENCY_BUCKETS_MS, MetricExporterPort, MetricObservation
from krelcode.contracts.plan import PlanDependencyPolicy
from krelcode.contracts.plan import PlanApprovalStatus, PlanControlMode, PlanJoinDecision, PlanNode, PlanNodeStatus
from krelcode.contracts.plan_control import PlanScheduler
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_task import (
    AcceptanceContractReference,
    acceptance_contract_digest,
)
from krelcode.contracts.runtime_state import RuntimeCheckpointRef, RuntimeTaskState
from krelcode.contracts.runtime_task import TaskSubmission
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskRuntimePort
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.contracts.workflow_checkpoint import WorkflowCheckpointBindingStorePort, WorkflowCheckpointReuseDecision, WorkflowCheckpointReuseStatus, WorkflowNodeCheckpointBinding, bind_plan_node_checkpoint, evaluate_workflow_checkpoint_reuse
from krelcode.contracts.workflow_execution import WorkflowBranchCancellation, WorkflowBranchCancellationStatus, WorkflowExecutionCycle, WorkflowLateResult, WorkflowNodeExecution, WorkflowNodeExecutionStatus, WorkflowNodeExecutionStorePort, WorkflowNodeOutputProjectorPort, WorkflowNodeSubmissionFactoryPort, WorkflowWaitResolverPort

from .workflow_recovery import WorkflowBranchRecoveryMixin

from .workflow_status import _compensation_required, _workflow_status

from .workflow_checkpoint_binding import WorkflowCheckpointMixin

class InMemoryWorkflowNodeExecutionStore:
    def __init__(self) -> None:
        self._records: dict[str, WorkflowNodeExecution] = {}
        self._lock = threading.RLock()

    def put(
        self,
        execution: WorkflowNodeExecution,
    ) -> WorkflowNodeExecution:
        with self._lock:
            self._records[execution.execution_id] = execution
            return execution

    def get(
        self,
        execution_id: str,
    ) -> WorkflowNodeExecution | None:
        with self._lock:
            return self._records.get(str(execution_id or ""))

    def for_node(
        self,
        run_id: str,
        plan_revision_id: str,
        node_id: str,
    ) -> WorkflowNodeExecution | None:
        with self._lock:
            for execution in self._records.values():
                if (
                    execution.run_id == str(run_id)
                    and execution.plan_revision_id
                    == str(plan_revision_id)
                    and execution.node_id == str(node_id)
                ):
                    return execution
            return None

    def list_for_run(
        self,
        run_id: str,
    ) -> tuple[WorkflowNodeExecution, ...]:
        with self._lock:
            return tuple(sorted(
                (
                    item for item in self._records.values()
                    if item.run_id == str(run_id)
                ),
                key=lambda item: (
                    item.plan_revision_id,
                    item.node_id,
                ),
            ))

class LocalWorkflowNodeExecutionStore:
    """Persistent host-local workflow node to Runtime Task index."""

    VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._records: dict[str, WorkflowNodeExecution] = {}
        self._load()

    def put(
        self,
        execution: WorkflowNodeExecution,
    ) -> WorkflowNodeExecution:
        with self._serialized():
            self._records[execution.execution_id] = execution
            self._save()
            return execution

    def get(
        self,
        execution_id: str,
    ) -> WorkflowNodeExecution | None:
        with self._serialized():
            return self._records.get(str(execution_id or ""))

    def for_node(
        self,
        run_id: str,
        plan_revision_id: str,
        node_id: str,
    ) -> WorkflowNodeExecution | None:
        with self._serialized():
            return next((
                item for item in self._records.values()
                if item.run_id == str(run_id)
                and item.plan_revision_id == str(plan_revision_id)
                and item.node_id == str(node_id)
            ), None)

    def list_for_run(
        self,
        run_id: str,
    ) -> tuple[WorkflowNodeExecution, ...]:
        with self._serialized():
            return tuple(sorted(
                (
                    item for item in self._records.values()
                    if item.run_id == str(run_id)
                ),
                key=lambda item: (
                    item.plan_revision_id,
                    item.node_id,
                ),
            ))

    @contextmanager
    def _serialized(self) -> Iterator[None]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            descriptor = os.open(
                lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                try:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                except (ImportError, OSError):
                    pass
                self._load()
                yield
            finally:
                try:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                os.close(descriptor)

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._records = {}
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"读取 Workflow Node Execution Store 失败: {exc}") from exc
        if not isinstance(raw, Mapping) or raw.get("version") != self.VERSION:
            raise RuntimeError("Workflow Node Execution Store 版本不兼容")
        records = raw.get("executions")
        self._records = {}
        if isinstance(records, list):
            for item in records:
                if not isinstance(item, Mapping):
                    continue
                execution = WorkflowNodeExecution.from_mapping(item)
                self._records[execution.execution_id] = execution

    def _save(self) -> None:
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": self.VERSION,
                    "executions": [
                        execution.to_dict()
                        for execution in sorted(
                            self._records.values(),
                            key=lambda item: item.execution_id,
                        )
                    ],
                    "updated_at": time.time(),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)

class WaitStoreWorkflowWaitResolver:
    """Resolve existing WaitRecord/ApprovalCase IDs without duplicating state."""

    def __init__(self, wait_store: object) -> None:
        self.wait_store = wait_store

    def resolve(
        self,
        *,
        task_id: str,
        state: RuntimeTaskState,
    ) -> tuple[str, str]:
        if RuntimeTaskStatus(state.status) not in {
            RuntimeTaskStatus.WAITING,
            RuntimeTaskStatus.WAITING_STORAGE,
        }:
            return "", ""
        find_pending = getattr(self.wait_store, "find_pending", None)
        if not callable(find_pending):
            return "", ""
        records = find_pending(task_id=str(task_id or ""))
        if not records:
            return "", ""
        wait = records[0]
        return (
            str(getattr(wait, "wait_id", "") or ""),
            str(getattr(wait, "approval_case_id", "") or ""),
        )

class ResultReferenceOutputProjector:
    """Keep node binding content-free; only persist stable result references."""

    def project(
        self,
        *,
        node: PlanNode,
        state: RuntimeTaskState,
        result: str,
    ) -> Mapping[str, object]:
        del result
        return {
            "node_id": node.id,
            "task_id": state.task_id,
            "result_uri": state.result.uri if state.result is not None else "",
            "result_digest": (
                state.result.digest if state.result is not None else ""),
            "artifact_ids": (
                state.result.artifact_ids
                if state.result is not None else ()),
        }

class TemplateWorkflowSubmissionFactory:
    """Clone an existing TaskSubmission while replacing only node intent."""

    def __init__(self, template: TaskSubmission) -> None:
        self.template = template

    def build_submission(
        self,
        *,
        run_id: str,
        plan: PlanControl,
        node: PlanNode,
        inputs: Mapping[str, object],
        prior_executions: Sequence[WorkflowNodeExecution],
        existing_task_id: str = "",
    ) -> TaskSubmission:
        del run_id, plan, inputs, prior_executions, existing_task_id
        template = self.template
        acceptance = (
            AcceptanceContract(
                criteria=node.acceptance_checks,
                required_evidence=(
                    template.task.application.acceptance.required_evidence),
                allow_manual_review=(
                    template.task.application.acceptance.allow_manual_review),
            )
            if node.acceptance_checks
            else template.task.application.acceptance
        )
        application = replace(
            template.task.application,
            goal=node.objective,
            acceptance=acceptance,
            metadata={
                **dict(template.task.application.metadata),
                "workflow_node_id": node.id,
                "workflow_node_role": node.role.value,
            },
        )
        task = replace(
            template.task,
            turn_id="",
            message=node.objective,
            application=application,
            task_id="",
            business_task_id="",
            runtime_execution_id="",
            parent_task_id="",
            root_task_id="",
            idempotency_key="",
            acceptance_ref=None,
            metadata={
                **dict(template.task.metadata),
                "workflow_node_id": node.id,
            },
        )
        return replace(
            template,
            name=node.objective,
            task=task,
            acceptance_ref=AcceptanceContractReference(
                contract_id=f"workflow-node:{node.id}",
                digest=acceptance_contract_digest(acceptance),
            ),
            not_before=None,
            resume_on_restart=True,
        )


class LocalWorkflowRunner(
    WorkflowCheckpointMixin,
WorkflowBranchRecoveryMixin):
    """Advance a Plan DAG one reconciliation and dispatch cycle at a time."""

    def __init__(
        self,
        runtime: RuntimeTaskRuntimePort,
        *,
        run_id: str,
        binding_store: WorkflowCheckpointBindingStorePort,
        execution_store: WorkflowNodeExecutionStorePort,
        submission_factory: WorkflowNodeSubmissionFactoryPort,
        executors: Mapping[str, RuntimeTaskExecutorPort],
        wait_resolver: WorkflowWaitResolverPort | None = None,
        output_projector: WorkflowNodeOutputProjectorPort | None = None,
        metric_exporter: MetricExporterPort | None = None,
    ) -> None:
        self.runtime = runtime
        self.run_id = str(run_id or "").strip()
        if not self.run_id:
            raise ValueError("Workflow run_id 不能为空")
        self.binding_store = binding_store
        self.execution_store = execution_store
        self.submission_factory = submission_factory
        self.executors = dict(executors)
        self.wait_resolver = wait_resolver
        self.output_projector = (
            output_projector or ResultReferenceOutputProjector())
        self.metric_exporter = metric_exporter
        self.scheduler = PlanScheduler()

    async def run_once(
        self,
        control: PlanControl,
        *,
        inputs_by_node: Mapping[str, Mapping[str, object]] | None = None,
    ) -> WorkflowExecutionCycle:
        inputs = {
            str(key): dict(value)
            for key, value in (inputs_by_node or {}).items()
        }
        all_executions = tuple(self.execution_store.list_for_run(self.run_id))
        await self._cancel_stale_revision_executions(control, all_executions)
        approval = PlanApprovalStatus(control.approval)
        if (
            approval is PlanApprovalStatus.PENDING
            or (
                PlanControlMode(control.mode) is PlanControlMode.PLAN_MODE
                and approval is not PlanApprovalStatus.APPROVED
            )
        ):
            return WorkflowExecutionCycle(
                plan=control,
                reason="workflow approval is not executable",
            )
        nodes = {node.id: node for node in control.nodes}
        executions = {
            item.node_id: item
            for item in all_executions
            if item.plan_revision_id == control.revision.revision_id
        }
        cancellations: list[WorkflowBranchCancellation] = []
        for node_id, execution in tuple(executions.items()):
            node = nodes.get(node_id)
            if node is None or not execution.runtime_task_id:
                continue
            updated_execution = self._reconcile_execution(
                control, node, execution, inputs.get(node_id, {}))
            executions[node_id] = updated_execution
            nodes[node_id] = self._node_from_execution(
                node, updated_execution)

        working = self._with_nodes(control, nodes)
        cascaded = await self._apply_failure_cascade(
            control, nodes, executions)
        if cascaded:
            cancellations.extend(cascaded)
        working = self._with_nodes(control, nodes)
        for node in self.scheduler.runnable_nodes(working):
            if self._write_conflict(node, nodes, executions):
                continue
            current = nodes[node.id]
            join = self.scheduler.dependency_decision(working, current)
            self._counter(
                "krelcode.workflow.join_decisions",
                policy=PlanDependencyPolicy(join.policy).value,
                outcome="ready" if join.ready else "waiting",
            )
            if (
                PlanDependencyPolicy(join.policy)
                is PlanDependencyPolicy.ANY_SUCCESS
            ):
                current = self._pin_join_decision(
                    control, current, join)
                nodes[current.id] = current
                for branch_id in join.cancellation_node_ids:
                    cancellation = await self._cancel_branch(
                        control,
                        current.id,
                        branch_id,
                        executions.get(branch_id),
                        nodes,
                    )
                    cancellations.append(cancellation)
                    stored = self.execution_store.for_node(
                        self.run_id,
                        control.revision.revision_id,
                        branch_id,
                    )
                    if stored is not None:
                        executions[branch_id] = stored
                    self._audit_cancellation(cancellation)
                    self._counter(
                        "krelcode.workflow.branch_cancellations",
                        policy="any_success",
                        outcome=WorkflowBranchCancellationStatus(
                            cancellation.status).value,
                    )
                working = self._with_nodes(control, nodes)

            existing = executions.get(current.id)
            if existing is not None and (
                WorkflowNodeExecutionStatus(existing.status)
                not in {
                    WorkflowNodeExecutionStatus.FAILED,
                    WorkflowNodeExecutionStatus.CANCELLED,
                    WorkflowNodeExecutionStatus.LATE,
                    WorkflowNodeExecutionStatus.CANCELLATION_FAILED,
                }
            ):
                continue
            reuse = self._checkpoint_decision(
                control, current, inputs.get(current.id, {}))
            self._counter(
                "krelcode.workflow.checkpoint_decisions",
                policy="checkpoint",
                outcome=WorkflowCheckpointReuseStatus(reuse.status).value,
            )
            if reuse.status is WorkflowCheckpointReuseStatus.REUSE:
                reused = WorkflowNodeExecution(
                    run_id=self.run_id,
                    plan_id=self._plan_id(control),
                    plan_revision_id=control.revision.revision_id,
                    node_id=current.id,
                    status=WorkflowNodeExecutionStatus.REUSED,
                    checkpoint_id=reuse.checkpoint_id,
                    reuse_binding_id=reuse.binding_id,
                    updated_at=time.time(),
                )
                self.execution_store.put(reused)
                executions[current.id] = reused
                nodes[current.id] = replace(
                    current,
                    status=PlanNodeStatus.COMPLETED,
                    checkpoint_id=reuse.checkpoint_id,
                    completed_at=time.time(),
                    evidence_refs=tuple(dict.fromkeys((
                        *current.evidence_refs,
                        reuse.checkpoint_id,
                        *reuse.output_refs,
                    ))),
                )
                working = self._with_nodes(control, nodes)
                continue
            if (
                reuse.status
                is WorkflowCheckpointReuseStatus.QUERY_SIDE_EFFECT
            ):
                blocked = WorkflowNodeExecution(
                    run_id=self.run_id,
                    plan_id=self._plan_id(control),
                    plan_revision_id=control.revision.revision_id,
                    node_id=current.id,
                    status=WorkflowNodeExecutionStatus.WAITING,
                    checkpoint_id=reuse.checkpoint_id,
                    reuse_binding_id=reuse.binding_id,
                    updated_at=time.time(),
                    metadata={
                        "side_effect_query_required": True,
                        "side_effect_ids": list(reuse.side_effect_ids),
                    },
                )
                self.execution_store.put(blocked)
                executions[current.id] = blocked
                nodes[current.id] = replace(
                    current,
                    status=PlanNodeStatus.BLOCKED,
                    cancel_reason="side-effect reconciliation required",
                )
                working = self._with_nodes(control, nodes)
                continue
            submission = self.submission_factory.build_submission(
                run_id=self.run_id,
                plan=control,
                node=current,
                inputs=inputs.get(current.id, {}),
                prior_executions=tuple(executions.values()),
                existing_task_id=(
                    existing.runtime_task_id
                    if existing is not None else ""),
            )
            executor = self.executors.get(current.id)
            if submission is None or executor is None:
                nodes[current.id] = replace(
                    current,
                    status=PlanNodeStatus.BLOCKED,
                    cancel_reason=(
                        "workflow node submission is missing"
                        if submission is None else
                        "workflow node executor is missing"),
                )
                working = self._with_nodes(control, nodes)
                continue
            bound = self._bind_submission(control, current, submission)
            handle = self.runtime.submit_submission(bound, executor)
            now = time.time()
            execution = WorkflowNodeExecution(
                run_id=self.run_id,
                plan_id=self._plan_id(control),
                plan_revision_id=control.revision.revision_id,
                node_id=current.id,
                status=WorkflowNodeExecutionStatus.SUBMITTED,
                runtime_task_id=str(handle.task_id),
                submitted_at=now,
                updated_at=now,
            )
            self.execution_store.put(execution)
            executions[current.id] = execution
            nodes[current.id] = replace(
                current,
                status=PlanNodeStatus.IN_PROGRESS,
                runtime_task_id=str(handle.task_id),
                started_at=current.started_at or now,
            )
            working = self._with_nodes(control, nodes)
        late_results = self._collect_late_results(
            nodes, executions)
        return WorkflowExecutionCycle(
            plan=self._with_nodes(control, nodes),
            executions=tuple(executions.values()),
            cancellations=tuple(cancellations),
            late_results=late_results,
        )





    def _bind_submission(
        self,
        control: PlanControl,
        node: PlanNode,
        submission: TaskSubmission,
    ) -> TaskSubmission:
        submission = self._apply_node_execution_constraints(node, submission)
        task = submission.task
        if task.parent_task_id and task.parent_task_id != self.run_id:
            raise ValueError(
                "workflow node submission 的 parent_task_id 与 run_id 不一致")
        if task.root_task_id and task.root_task_id != self.run_id:
            raise ValueError(
                "workflow node submission 的 root_task_id 与 run_id 不一致")
        node_task_id = "workflow-node-" + hashlib.sha256(
            (
                f"{self.run_id}:{control.revision.revision_id}:{node.id}"
            ).encode("utf-8")
        ).hexdigest()[:24]
        task = replace(
            task,
            task_id=node_task_id,
            runtime_execution_id=node_task_id,
            business_task_id=f"{self.run_id}:{node.id}",
            idempotency_key=task.idempotency_key or (
                "workflow:"
                f"{self.run_id}:{control.revision.revision_id}:{node.id}"),
            resume_on_restart=True,
            turn_id=task.turn_id or f"{self.run_id}:{node.id}",
            metadata={
                **dict(task.metadata),
                "workflow_run_id": self.run_id,
                "workflow_plan_id": self._plan_id(control),
                "workflow_plan_revision_id": control.revision.revision_id,
                "workflow_node_id": node.id,
                "workflow_node_role": node.role.value,
            },
        )
        return replace(
            submission,
            task=task,
            resume_on_restart=True,
            metadata={
                **dict(submission.metadata),
                "workflow_node_execution": True,
            },
        )

    @staticmethod
    def _plan_id(control: PlanControl) -> str:
        return str(
            control.metadata.get("plan_id")
            or control.revision.revision_id).strip()




    def _counter(self, name: str, **labels: str) -> None:
        if self.metric_exporter is None:
            return
        try:
            self.metric_exporter.export(MetricObservation(
                name,
                value=1,
                labels=labels,
            ))
        except Exception:
            pass

    def _histogram(
        self,
        name: str,
        value: float,
        **labels: str,
    ) -> None:
        if self.metric_exporter is None:
            return
        try:
            self.metric_exporter.export(MetricObservation(
                name,
                value=value,
                labels=labels,
                buckets=DEFAULT_LATENCY_BUCKETS_MS,
            ))
        except Exception:
            pass

    def _pin_join_decision(
        self,
        control: PlanControl,
        node: PlanNode,
        decision: PlanJoinDecision,
    ) -> PlanNode:
        if node.metadata.get("join_winner_ids"):
            return node
        winner_bindings = tuple(
            binding
            for dependency in decision.selected_dependency_ids
            if (
                binding := self.binding_store.for_node(
                    self.run_id,
                    dependency,
                    control.revision.revision_id,
                )
            ) is not None
        )
        return replace(
            node,
            metadata={
                **dict(node.metadata),
                "join_winner_ids": list(decision.selected_dependency_ids),
                "join_winner_binding_ids": [
                    binding.binding_id for binding in winner_bindings
                ],
                "join_winner_checkpoint_ids": [
                    binding.checkpoint_id for binding in winner_bindings
                ],
                "join_winner_output_digests": [
                    binding.output_digest for binding in winner_bindings
                ],
                "join_cancelled_branch_ids": list(
                    decision.cancellation_node_ids),
                "join_decision_basis": decision.reason,
                "join_decided_at": time.time(),
            },
        )

    def _node_from_execution(
        self,
        node: PlanNode,
        execution: WorkflowNodeExecution,
    ) -> PlanNode:
        status = execution.status
        if status is WorkflowNodeExecutionStatus.REUSED:
            mapped = PlanNodeStatus.COMPLETED
        elif status is WorkflowNodeExecutionStatus.COMPLETED:
            mapped = PlanNodeStatus.COMPLETED
        elif status is WorkflowNodeExecutionStatus.WAITING:
            mapped = PlanNodeStatus.WAITING
        elif status is WorkflowNodeExecutionStatus.BLOCKED:
            mapped = PlanNodeStatus.BLOCKED
        elif status in {
            WorkflowNodeExecutionStatus.FAILED,
            WorkflowNodeExecutionStatus.CANCELLATION_FAILED,
        }:
            mapped = PlanNodeStatus.FAILED
        elif status is WorkflowNodeExecutionStatus.CANCELLED:
            mapped = PlanNodeStatus.CANCELLED
        elif status is WorkflowNodeExecutionStatus.LATE:
            mapped = PlanNodeStatus.CANCELLED
        else:
            mapped = PlanNodeStatus.IN_PROGRESS
        attempts = int(str(execution.metadata.get("attempts") or 0))
        evidence_refs = node.evidence_refs
        if mapped is PlanNodeStatus.COMPLETED:
            additions = tuple(
                ref for ref in (
                    f"workflow-checkpoint:{execution.checkpoint_id}"
                    if execution.checkpoint_id else "",
                    f"runtime-task:{execution.runtime_task_id}"
                    if execution.runtime_task_id else "",
                ) if ref)
            evidence_refs = tuple(dict.fromkeys((*evidence_refs, *additions)))
        return replace(
            node,
            status=mapped,
            runtime_task_id=execution.runtime_task_id,
            checkpoint_id=execution.checkpoint_id,
            wait_id=execution.wait_id,
            approval_case_id=execution.approval_case_id,
            evidence_refs=evidence_refs,
            completed_at=(
                execution.updated_at
                if mapped.terminal else node.completed_at),
            retry_count=max(0, attempts - 1),
        )


# re-exported from .workflow_status (public surface preserved)
from .workflow_status import (
    _compensation_required as _compensation_required,
    _workflow_status as _workflow_status,
)



__all__ = [
    "InMemoryWorkflowNodeExecutionStore",
    "LocalWorkflowNodeExecutionStore",
    "LocalWorkflowRunner",
    "ResultReferenceOutputProjector",
    "TemplateWorkflowSubmissionFactory",
    "WaitStoreWorkflowWaitResolver",
]
