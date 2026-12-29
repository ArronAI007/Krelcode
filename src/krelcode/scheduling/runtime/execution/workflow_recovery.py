"""Branch cancellation, reconciliation and late-result collection for workflow runs."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

import time
from dataclasses import replace
from typing import Mapping
from krelcode.contracts.plan import PlanNode, PlanNodeStatus
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_task import TaskSubmission
from krelcode.contracts.workflow_execution import WorkflowBranchCancellation, WorkflowBranchCancellationStatus, WorkflowCascadePolicy, WorkflowLateResult, WorkflowNodeExecution, WorkflowNodeExecutionStatus, plan_workflow_cascade


from .workflow_status import _compensation_required, _workflow_status


class WorkflowBranchRecoveryMixin:
        def _write_conflict(
            self,
            candidate: PlanNode,
            nodes: dict[str, PlanNode],
            executions: Mapping[str, WorkflowNodeExecution],
        ) -> bool:
            """候选节点写路径与当前已激活节点重叠时延后，避免并发写冲突。"""
            paths = tuple(candidate.write_paths)
            if not paths:
                return False
            active = {
                WorkflowNodeExecutionStatus.SUBMITTED,
                WorkflowNodeExecutionStatus.RUNNING,
                WorkflowNodeExecutionStatus.WAITING,
            }
            active_paths: list[str] = []
            for execution in executions.values():
                if WorkflowNodeExecutionStatus(execution.status) not in active:
                    continue
                node = nodes.get(execution.node_id)
                if node is not None:
                    active_paths.extend(node.write_paths)
            if not active_paths:
                return False
            from krelcode.contracts.plan import _write_paths_overlap

            if not _write_paths_overlap(tuple(active_paths), paths):
                return False
            self._counter("krelcode.workflow.write_conflicts", outcome="deferred")
            return True


        def _apply_node_execution_constraints(
            self,
            node: PlanNode,
            submission: TaskSubmission,
        ) -> TaskSubmission:
            task = submission.task
            application = task.application
            if node.max_steps > 0 or node.max_tokens > 0:
                budget = replace(
                    application.budget,
                    max_steps=node.max_steps or application.budget.max_steps,
                    max_tokens=node.max_tokens or application.budget.max_tokens,
                )
                application = replace(application, budget=budget)
            retry_policy = task.retry_policy
            if node.max_attempts > 1:
                retry_policy = replace(
                    retry_policy,
                    max_attempts=max(
                        retry_policy.max_attempts, node.max_attempts),
                    retry_on_failure=True,
                )
            deadline_at = task.deadline_at
            if node.timeout_seconds > 0:
                candidate = time.time() + float(node.timeout_seconds)
                deadline_at = (
                    min(deadline_at, candidate)
                    if deadline_at is not None else candidate)
            if (
                application is task.application
                and retry_policy is task.retry_policy
                and deadline_at == task.deadline_at
            ):
                return submission
            return replace(
                submission,
                task=replace(
                    task,
                    application=application,
                    retry_policy=retry_policy,
                    deadline_at=deadline_at,
                ),
            )


        async def _cancel_stale_revision_executions(
            self,
            control: PlanControl,
            executions: tuple[WorkflowNodeExecution, ...],
        ) -> None:
            """计划修订后收尾旧 revision 的在飞节点任务，避免孤儿 RuntimeTask。"""
            current = control.revision.revision_id
            terminal = {
                WorkflowNodeExecutionStatus.COMPLETED,
                WorkflowNodeExecutionStatus.FAILED,
                WorkflowNodeExecutionStatus.CANCELLED,
                WorkflowNodeExecutionStatus.LATE,
                WorkflowNodeExecutionStatus.CANCELLATION_FAILED,
                WorkflowNodeExecutionStatus.REUSED,
            }
            for execution in executions:
                if execution.plan_revision_id == current:
                    continue
                if WorkflowNodeExecutionStatus(execution.status) in terminal:
                    continue
                canceled = True
                if execution.runtime_task_id:
                    try:
                        state = self.runtime.inspect(execution.runtime_task_id)
                        if not RuntimeTaskStatus(state.status).terminal:
                            cancel = getattr(self.runtime, "cancel", None)
                            canceled = (
                                bool(await cancel(state.task_id))
                                if callable(cancel) else False)
                    except (KeyError, RuntimeError):
                        canceled = True
                self.execution_store.put(replace(
                    execution,
                    status=(
                        WorkflowNodeExecutionStatus.CANCELLED
                        if canceled else execution.status),
                    updated_at=time.time(),
                    metadata={
                        **dict(execution.metadata),
                        "stale_plan_revision": execution.plan_revision_id,
                        "stale_revision_cleanup": (
                            "cancelled" if canceled else "cancel_failed"),
                    },
                ))
                self._counter(
                    "krelcode.workflow.stale_revision_cleanups",
                    outcome="cancelled" if canceled else "cancel_failed",
                )


        async def _cancel_branch(
            self,
            control: PlanControl,
            join_node_id: str,
            branch_node_id: str,
            execution: WorkflowNodeExecution | None,
            nodes: dict[str, PlanNode],
            *,
            reason: str = "",
            policy: str = "any_success",
        ) -> WorkflowBranchCancellation:
            now = time.time()
            cancel_reason = reason or "not selected by any-success join"
            if execution is None or not execution.runtime_task_id:
                branch = nodes[branch_node_id]
                nodes[branch_node_id] = replace(
                    branch,
                    status=PlanNodeStatus.CANCELLED,
                    completed_at=now,
                    cancel_reason=cancel_reason,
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
                    cancel_reason=cancel_reason,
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


        async def _apply_failure_cascade(
            self,
            control: PlanControl,
            nodes: dict[str, PlanNode],
            executions: dict[str, WorkflowNodeExecution],
        ) -> tuple[WorkflowBranchCancellation, ...]:
            """Apply L4 failure cascade policy to failed nodes and siblings."""
            raw_policy = (
                control.metadata.get("workflow_failure_policy")
                or control.metadata.get("failure_policy")
            )
            try:
                policy = (
                    WorkflowCascadePolicy(str(raw_policy).strip().lower())
                    if raw_policy is not None else WorkflowCascadePolicy.CONTINUE
                )
            except ValueError:
                policy = WorkflowCascadePolicy.CONTINUE
            failed = tuple(
                node.id for node in nodes.values()
                if PlanNodeStatus(node.status) is PlanNodeStatus.FAILED
            )
            if not failed:
                return ()
            in_flight = tuple(
                node_id for node_id, execution in executions.items()
                if WorkflowNodeExecutionStatus(execution.status) in {
                    WorkflowNodeExecutionStatus.SUBMITTED,
                    WorkflowNodeExecutionStatus.RUNNING,
                    WorkflowNodeExecutionStatus.WAITING,
                }
            )
            compensation = False
            for node_id in failed:
                execution = executions.get(node_id)
                if execution is None or not execution.runtime_task_id:
                    continue
                try:
                    state = self.runtime.inspect(execution.runtime_task_id)
                except KeyError:
                    continue
                if _compensation_required(state):
                    compensation = True
                    break
            decision = plan_workflow_cascade(
                failed_node_ids=failed,
                nodes=tuple(nodes.values()),
                in_flight_node_ids=in_flight,
                policy=policy,
                compensation_required=compensation,
            )
            self._counter(
                "krelcode.workflow.cascade_decisions",
                policy=decision.policy.value,
                outcome=(
                    "blocked" if decision.block_node_ids else "continue"),
            )
            cancellations: list[WorkflowBranchCancellation] = []
            for node_id in decision.cancel_node_ids:
                cancellation = await self._cancel_branch(
                    control,
                    decision.failed_node_ids[0],
                    node_id,
                    executions.get(node_id),
                    nodes,
                    reason=(
                        f"workflow {decision.policy.value}: "
                        f"failed node {decision.failed_node_ids[0]}"),
                    policy=decision.policy.value,
                )
                cancellations.append(cancellation)
                stored = self.execution_store.for_node(
                    self.run_id,
                    control.revision.revision_id,
                    node_id,
                )
                if stored is not None:
                    executions[node_id] = stored
                self._audit_cancellation(cancellation)
                self._counter(
                    "krelcode.workflow.branch_cancellations",
                    policy=decision.policy.value,
                    outcome=WorkflowBranchCancellationStatus(
                        cancellation.status).value,
                )
            for node_id in decision.block_node_ids:
                node = nodes.get(node_id)
                if node is None:
                    continue
                status = PlanNodeStatus(node.status)
                if status in {
                    PlanNodeStatus.COMPLETED,
                    PlanNodeStatus.FAILED,
                    PlanNodeStatus.CANCELLED,
                    PlanNodeStatus.SKIPPED,
                    PlanNodeStatus.BLOCKED,
                }:
                    continue
                nodes[node_id] = replace(
                    node,
                    status=PlanNodeStatus.BLOCKED,
                    cancel_reason=(
                        "downstream of failed node: "
                        + ",".join(decision.failed_node_ids)),
                    metadata={
                        **dict(node.metadata),
                        "cascade_policy": decision.policy.value,
                        "cascade_failed_nodes": list(
                            decision.failed_node_ids),
                    },
                )
            return tuple(cancellations)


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
