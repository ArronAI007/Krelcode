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

from ...contracts.checkpoint import CheckpointTrigger
from ...contracts.application import AcceptanceContract
from ...contracts.observability_metrics import (
    DEFAULT_LATENCY_BUCKETS_MS,
    MetricExporterPort,
    MetricObservation,
)
from ...contracts.plan import (
    PlanApprovalStatus,
    PlanControl,
    PlanControlMode,
    PlanDependencyPolicy,
    PlanJoinDecision,
    PlanNode,
    PlanNodeStatus,
    PlanScheduler,
)
from ...contracts.runtime import (
    AcceptanceContractReference,
    RuntimeCheckpointRef,
    RuntimeTaskExecutorPort,
    RuntimeTaskRuntimePort,
    RuntimeTaskState,
    RuntimeTaskStatus,
    TaskSubmission,
    acceptance_contract_digest,
)
from ...contracts.task_lifecycle import (
    SideEffectStatus,
    TaskSideEffectRecord,
)
from ...contracts.workflow_checkpoint import (
    WorkflowCheckpointBindingStorePort,
    WorkflowCheckpointReuseDecision,
    WorkflowCheckpointReuseStatus,
    WorkflowNodeCheckpointBinding,
    bind_plan_node_checkpoint,
    evaluate_workflow_checkpoint_reuse,
)
from ...contracts.workflow_execution import (
    WorkflowBranchCancellation,
    WorkflowBranchCancellationStatus,
    WorkflowExecutionCycle,
    WorkflowLateResult,
    WorkflowNodeExecution,
    WorkflowNodeExecutionStatus,
    WorkflowNodeExecutionStorePort,
    WorkflowNodeOutputProjectorPort,
    WorkflowNodeSubmissionFactoryPort,
    WorkflowWaitResolverPort,
)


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


class LocalWorkflowRunner:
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
            for item in self.execution_store.list_for_run(self.run_id)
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
        for node in self.scheduler.runnable_nodes(working):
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

    def _reconcile_execution(
        self,
        control: PlanControl,
        node: PlanNode,
        execution: WorkflowNodeExecution,
        inputs: Mapping[str, object],
    ) -> WorkflowNodeExecution:
        state = self.runtime.inspect(execution.runtime_task_id)
        status = RuntimeTaskStatus(state.status)
        if execution.metadata.get("late_result_recorded") is True:
            return replace(
                execution,
                metadata={
                    **dict(execution.metadata),
                    "attempts": state.attempts,
                    "last_runtime_status": status.value,
                },
            )
        wait_id = ""
        approval_case_id = ""
        if self.wait_resolver is not None:
            wait_id, approval_case_id = self.wait_resolver.resolve(
                task_id=execution.runtime_task_id,
                state=state,
            )
        execution_status = _workflow_status(status)
        checkpoint_id = execution.checkpoint_id
        result = ""
        if status is RuntimeTaskStatus.COMPLETED:
            result = state.result.summary if state.result is not None else ""
            binding = self._ensure_checkpoint_binding(
                control, node, execution, state, inputs, result)
            checkpoint_id = binding.checkpoint_id
            execution_status = WorkflowNodeExecutionStatus.COMPLETED
        updated = replace(
            execution,
            status=execution_status,
            wait_id=wait_id,
            approval_case_id=approval_case_id,
            checkpoint_id=checkpoint_id,
            updated_at=time.time(),
            metadata={
                **dict(execution.metadata),
                "attempts": state.attempts,
                "last_runtime_status": status.value,
            },
        )
        previous_status = str(
            execution.metadata.get("last_runtime_status") or "")
        if (
            execution_status is WorkflowNodeExecutionStatus.WAITING
            and previous_status != RuntimeTaskStatus.WAITING.value
        ):
            self._counter(
                "krelcode.workflow.waiting_transitions",
                role=node.role.value,
                status=execution_status.value,
            )
        if (
            status is RuntimeTaskStatus.INTERRUPTED
            and updated.metadata.get("recovery_failure_recorded") is not True
        ):
            self._counter(
                "krelcode.workflow.recovery_failures",
                role=node.role.value,
                status="interrupted",
            )
            updated = replace(
                updated,
                metadata={
                    **dict(updated.metadata),
                    "recovery_failure_recorded": True,
                },
            )
        if (
            status in {
                RuntimeTaskStatus.COMPLETED,
                RuntimeTaskStatus.FAILED,
                RuntimeTaskStatus.CANCELLED,
                RuntimeTaskStatus.TIMED_OUT,
            }
            and WorkflowNodeExecutionStatus(execution.status)
            is not WorkflowNodeExecutionStatus.COMPLETED
            and updated.metadata.get("duration_recorded") is not True
        ):
            started = state.started_at or execution.submitted_at
            if started > 0:
                self._histogram(
                    "krelcode.workflow.node_duration",
                    max(0.0, time.time() - started) * 1000.0,
                    role=node.role.value,
                    status=WorkflowNodeExecutionStatus(
                        updated.status).value,
                )
            updated = replace(
                updated,
                metadata={
                    **dict(updated.metadata),
                    "duration_recorded": True,
                },
            )
        return updated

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

    def _bind_submission(
        self,
        control: PlanControl,
        node: PlanNode,
        submission: TaskSubmission,
    ) -> TaskSubmission:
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
            parent_task_id=self.run_id,
            root_task_id=self.run_id,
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

    async def _cancel_branch(
        self,
        control: PlanControl,
        join_node_id: str,
        branch_node_id: str,
        execution: WorkflowNodeExecution | None,
        nodes: dict[str, PlanNode],
    ) -> WorkflowBranchCancellation:
        now = time.time()
        if execution is None or not execution.runtime_task_id:
            branch = nodes[branch_node_id]
            nodes[branch_node_id] = replace(
                branch,
                status=PlanNodeStatus.CANCELLED,
                completed_at=now,
                cancel_reason="not selected by any-success join",
            )
            return WorkflowBranchCancellation(
                run_id=self.run_id,
                join_node_id=join_node_id,
                branch_node_id=branch_node_id,
                status=WorkflowBranchCancellationStatus.NOT_STARTED,
                reason="branch had not started",
            )
        try:
            state = self.runtime.inspect(execution.runtime_task_id)
        except KeyError:
            return WorkflowBranchCancellation(
                run_id=self.run_id,
                join_node_id=join_node_id,
                branch_node_id=branch_node_id,
                status=WorkflowBranchCancellationStatus.FAILED,
                runtime_task_id=execution.runtime_task_id,
                reason="runtime task state is unavailable",
                compensation_required=True,
            )
        if RuntimeTaskStatus(state.status).terminal:
            result = WorkflowBranchCancellation(
                run_id=self.run_id,
                join_node_id=join_node_id,
                branch_node_id=branch_node_id,
                status=WorkflowBranchCancellationStatus.ALREADY_TERMINAL,
                runtime_task_id=state.task_id,
                reason=f"branch already {state.status.value}",
                side_effect_ids=tuple(
                    item.effect_id for item in state.side_effects),
                compensation_required=_compensation_required(state),
            )
            self.execution_store.put(replace(
                execution,
                status=_workflow_status(RuntimeTaskStatus(state.status)),
                updated_at=time.time(),
                metadata={
                    **dict(execution.metadata),
                    "last_cancellation": result.to_dict(),
                },
            ))
            return result
        cancelled = await self.runtime.cancel(state.task_id)
        state = self.runtime.inspect(state.task_id)
        if cancelled and state.status is RuntimeTaskStatus.CANCELLED:
            branch = nodes[branch_node_id]
            nodes[branch_node_id] = replace(
                branch,
                status=PlanNodeStatus.CANCELLED,
                completed_at=state.updated_at or now,
                cancel_reason="not selected by any-success join",
            )
            result = WorkflowBranchCancellation(
                run_id=self.run_id,
                join_node_id=join_node_id,
                branch_node_id=branch_node_id,
                status=WorkflowBranchCancellationStatus.CANCELLED,
                runtime_task_id=state.task_id,
                resolved_at=state.updated_at or now,
                reason="branch cancellation confirmed",
                side_effect_ids=tuple(
                    item.effect_id for item in state.side_effects),
                compensation_required=_compensation_required(state),
            )
            self.execution_store.put(replace(
                execution,
                status=WorkflowNodeExecutionStatus.CANCELLED,
                updated_at=now,
                metadata={
                    **dict(execution.metadata),
                    "last_cancellation": result.to_dict(),
                },
            ))
            return result
        branch = nodes[branch_node_id]
        nodes[branch_node_id] = replace(
            branch,
            status=PlanNodeStatus.BLOCKED,
            cancel_reason="any-success branch cancellation failed",
        )
        result = WorkflowBranchCancellation(
            run_id=self.run_id,
            join_node_id=join_node_id,
            branch_node_id=branch_node_id,
            status=WorkflowBranchCancellationStatus.FAILED,
            runtime_task_id=state.task_id,
            resolved_at=now,
            reason=f"cancel returned {state.status.value}",
            side_effect_ids=tuple(
                item.effect_id for item in state.side_effects),
            compensation_required=True,
        )
        self.execution_store.put(replace(
            execution,
            status=WorkflowNodeExecutionStatus.CANCELLATION_FAILED,
            updated_at=now,
            metadata={
                **dict(execution.metadata),
                "last_cancellation": result.to_dict(),
            },
        ))
        return result

    def _audit_cancellation(
        self,
        cancellation: WorkflowBranchCancellation,
    ) -> None:
        try:
            self.runtime.record_event(
                self.run_id,
                cancellation.to_dict(),
                event_type="workflow_branch_cancellation",
            )
        except (KeyError, RuntimeError):
            pass

    def _collect_late_results(
        self,
        nodes: dict[str, PlanNode],
        executions: dict[str, WorkflowNodeExecution],
    ) -> tuple[WorkflowLateResult, ...]:
        output: list[WorkflowLateResult] = []
        for join in nodes.values():
            winner_value = join.metadata.get("join_winner_ids")
            winners = (
                tuple(str(item) for item in winner_value)
                if isinstance(winner_value, (list, tuple)) else ()
            )
            if not winners:
                continue
            for branch_id in join.depends_on:
                if branch_id in winners:
                    continue
                execution = executions.get(branch_id)
                if (
                    execution is None
                    or not execution.runtime_task_id
                    or execution.metadata.get("late_result_recorded") is True
                ):
                    continue
                try:
                    state = self.runtime.inspect(execution.runtime_task_id)
                except KeyError:
                    continue
                if (
                    state.status not in {
                        RuntimeTaskStatus.COMPLETED,
                        RuntimeTaskStatus.FAILED,
                        RuntimeTaskStatus.TIMED_OUT,
                    }
                ):
                    continue
                late = WorkflowLateResult(
                    run_id=self.run_id,
                    join_node_id=join.id,
                    branch_node_id=branch_id,
                    runtime_task_id=state.task_id,
                    runtime_status=state.status.value,
                    observed_at=time.time(),
                    message="late branch result archived after join decision",
                )
                self._counter(
                    "krelcode.workflow.late_results",
                    policy="any_success",
                    outcome=state.status.value,
                )
                self.execution_store.put(replace(
                    execution,
                    status=WorkflowNodeExecutionStatus.LATE,
                    updated_at=late.observed_at,
                    metadata={
                        **dict(execution.metadata),
                        "late_result_recorded": True,
                        "last_late_result": late.to_dict(),
                    },
                ))
                executions[branch_id] = replace(
                    execution,
                    status=WorkflowNodeExecutionStatus.LATE,
                    updated_at=late.observed_at,
                    metadata={
                        **dict(execution.metadata),
                        "late_result_recorded": True,
                        "last_late_result": late.to_dict(),
                    },
                )
                branch = nodes.get(branch_id)
                if branch is not None:
                    nodes[branch_id] = replace(
                        branch,
                        status=PlanNodeStatus.CANCELLED,
                        cancel_reason="late result archived after join decision",
                    )
                try:
                    self.runtime.record_event(
                        self.run_id,
                        late.to_dict(),
                        event_type="workflow_branch_late_result",
                    )
                except (KeyError, RuntimeError):
                    pass
                output.append(late)
        return tuple(output)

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
        return replace(
            node,
            status=mapped,
            runtime_task_id=execution.runtime_task_id,
            checkpoint_id=execution.checkpoint_id,
            wait_id=execution.wait_id,
            approval_case_id=execution.approval_case_id,
            completed_at=(
                execution.updated_at
                if mapped.terminal else node.completed_at),
            retry_count=max(0, attempts - 1),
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


def _workflow_status(
    status: RuntimeTaskStatus,
) -> WorkflowNodeExecutionStatus:
    if status in {
        RuntimeTaskStatus.WAITING,
        RuntimeTaskStatus.WAITING_STORAGE,
    }:
        return WorkflowNodeExecutionStatus.WAITING
    if status is RuntimeTaskStatus.COMPLETED:
        return WorkflowNodeExecutionStatus.COMPLETED
    if status is RuntimeTaskStatus.CANCELLED:
        return WorkflowNodeExecutionStatus.CANCELLED
    if status in {
        RuntimeTaskStatus.FAILED,
        RuntimeTaskStatus.TIMED_OUT,
    }:
        return WorkflowNodeExecutionStatus.FAILED
    if status is RuntimeTaskStatus.INTERRUPTED:
        return WorkflowNodeExecutionStatus.BLOCKED
    if status is RuntimeTaskStatus.PAUSED:
        return WorkflowNodeExecutionStatus.BLOCKED
    return WorkflowNodeExecutionStatus.RUNNING


def _compensation_required(state: RuntimeTaskState) -> bool:
    return any(
        SideEffectStatus(item.status) not in {
            SideEffectStatus.NOT_APPLIED,
            SideEffectStatus.COMPENSATED,
        }
        for item in state.side_effects
    )


__all__ = [
    "InMemoryWorkflowNodeExecutionStore",
    "LocalWorkflowNodeExecutionStore",
    "LocalWorkflowRunner",
    "ResultReferenceOutputProjector",
    "TemplateWorkflowSubmissionFactory",
    "WaitStoreWorkflowWaitResolver",
]
