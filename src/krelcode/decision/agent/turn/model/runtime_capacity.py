"""Capacity snapshots, HITL metrics and bookkeeping for the harness runtime."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override,misc"

from __future__ import annotations

from dataclasses import replace
from typing import Callable, Mapping, cast
from krelcode.contracts.capacity import (
    CapacityResourceSnapshot,
    CapacitySnapshot,
    TaskReadyTimeline,
)
from krelcode.contracts.runtime_ports import (
    ExecutionFenceValidatorPort,
    RuntimeSnapshot,
)
from krelcode.contracts.task_phase import TaskPhaseDescriptor, TaskPhaseStatus
from krelcode.contracts.tool_invocation import ModelToolDispatch, ToolInvocationStatus
from krelcode.contracts.side_effects import SideEffectStatus, SideEffectSubmissionCertainty
from krelcode.contracts.model_phase import ModelAttemptLimitExceeded, ModelPhaseRecord, ModelPhaseStatus
from krelcode.contracts.hitl_metrics import HITLMetricsSnapshot, build_hitl_metrics
from krelcode.contracts.tool import DurableToolOperation
from krelcode.contracts.tool_execution import ToolExecutionResult
from krelcode.contracts.workspace_storage import (
    WorkspaceMaterializationResult,
    WorkspaceView,
)


from .capacity_values import _active_count, _float_value, _int_value, _ratio


class RuntimeCapacityAndMetricsMixin:
        def capacity_snapshot(self) -> CapacitySnapshot:
            environment: dict[str, object] = {}
            counts = getattr(self.environment_pool, "capacity_counts", None)
            if callable(counts):
                raw = counts()
                if isinstance(raw, Mapping):
                    environment = dict(raw)
            environment["suspended"] = len(self._suspended_environments)
            ready = _int_value(environment.get("ready"), 0)
            per_template = environment.get("per_template_ready")
            env_metrics = {
                "warm_hit_rate": float(
                    _float_value(environment.get("warm_hit_rate"), 0.0)),
                "environment_ready_ratio": _float_value(
                    environment.get("environment_ready_ratio"), 0.0),
                "capacity_saturation_ratio": _float_value(
                    environment.get("capacity_saturation_ratio"), 0.0),
                "environment_warm": float(
                    _int_value(environment.get("warm"), 0)),
                "environment_idle": float(
                    _int_value(environment.get("idle"), 0)),
                "environment_leased": float(
                    _int_value(environment.get("leased"), 0)),
                "environment_creating": float(
                    _int_value(environment.get("creating"), 0)),
                "environment_suspended": float(
                    _int_value(environment.get("suspended"), 0)),
            }
            controller = getattr(self.task_runtime, "capacity", None)
            limits = getattr(controller, "limits", None)
            extra = [
                CapacityResourceSnapshot(
                    name="subagents",
                    active=_active_count(self.subagents),
                    limit=int(getattr(limits, "max_subagents", 0) or 0),
                    saturation=_ratio(
                        _active_count(self.subagents),
                        int(getattr(limits, "max_subagents", 0) or 0),
                    ),
                ),
                CapacityResourceSnapshot(
                    name="mcp",
                    active=sum(
                        1 for item in self.mcp_supervisor.status()
                        if item.get("alive")
                    ) if self.mcp_supervisor is not None else 0,
                    limit=int(
                        getattr(limits, "max_mcp_connections", 0) or 0),
                    saturation=_ratio(
                        sum(
                            1 for item in self.mcp_supervisor.status()
                            if item.get("alive")
                        ) if self.mcp_supervisor is not None else 0,
                        int(getattr(limits, "max_mcp_connections", 0) or 0),
                    ),
                ),
                CapacityResourceSnapshot(
                    name="shell_jobs",
                    active=_active_count(self.shell_jobs),
                    limit=int(getattr(limits, "max_shell_jobs", 0) or 0),
                    saturation=_ratio(
                        _active_count(self.shell_jobs),
                        int(getattr(limits, "max_shell_jobs", 0) or 0),
                    ),
                ),
                CapacityResourceSnapshot(
                    name="browser_sessions",
                    active=0,
                    limit=int(
                        getattr(limits, "max_browser_sessions", 0) or 0),
                    saturation=0.0,
                ),
                CapacityResourceSnapshot(
                    name="storage",
                    limit=1,
                    saturation=float(
                        getattr(limits, "storage_pressure", 0.0) or 0.0),
                ),
                CapacityResourceSnapshot(
                    name="control_plane",
                    limit=1,
                    saturation=float(
                        getattr(
                            limits, "control_plane_pressure", 0.0) or 0.0),
                ),
            ]
            builder = getattr(
                self.task_runtime, "capacity_snapshot", None)
            if not callable(builder):
                return CapacitySnapshot(
                    snapshot_id="",
                    resources=tuple(extra),
                    metrics=env_metrics,
                    per_template_ready=(
                        {
                            str(key): int(value)
                            for key, value in per_template.items()
                        }
                        if isinstance(per_template, Mapping) else {}
                    ),
                )
            return cast(CapacitySnapshot, builder(
                environment_ready=ready,
                per_template_ready=(
                    {
                        str(key): int(value)
                        for key, value in per_template.items()
                    }
                    if isinstance(per_template, Mapping) else {}
                ),
                extra_resources=tuple(extra),
                env_metrics=env_metrics,
            ))


        def hitl_metrics(
            self,
            *,
            workflow_total_seconds: float | None = None,
            now: float | None = None,
        ) -> HITLMetricsSnapshot:
            list_waits = getattr(self.wait_store, "list_all", None)
            wait_records = (
                tuple(list_waits()) if callable(list_waits) else ())
            list_cases = getattr(self.approval_case_store, "list_all", None)
            approval_cases = (
                tuple(list_cases()) if callable(list_cases) else ())
            shell_jobs = _active_count(self.shell_jobs)
            subagents = _active_count(self.subagents)
            connections = (
                sum(
                    1 for item in self.mcp_supervisor.status()
                    if item.get("alive")
                )
                if self.mcp_supervisor is not None else 0
            )
            return build_hitl_metrics(
                wait_records=wait_records,
                approval_cases=approval_cases,
                failure_counts=self._hitl_failure_counts,
                live_processes=shell_jobs,
                live_environments=(
                    len(self._environment_leases)
                    + len(self._suspended_environments)
                ),
                live_connections=connections,
                live_background_tasks=shell_jobs + subagents,
                workflow_total_seconds=workflow_total_seconds,
                now=now,
            )


        def approval_metrics(self, *, now: float | None = None) -> object | None:
            metrics = getattr(self.approval_case_store, "metrics", None)
            return metrics(now=now) if callable(metrics) else None


        async def _record_model_phase(
            self,
            record: ModelPhaseRecord,
        ) -> None:
            if self.task_runtime is None or self._query is None:
                return
            attempts = self._model_phase_attempts(
                self._query.task_id, record.request_id)
            if record.phase is ModelPhaseStatus.REQUEST_PREPARED:
                attempts += 1
                if attempts > self.max_model_phase_restarts:
                    raise ModelAttemptLimitExceeded(
                        self._query.task_id,
                        record.request_id,
                        attempts,
                    )
            record = replace(record, attempt=max(1, attempts))
            if (
                record.phase is ModelPhaseStatus.RESPONSE_COMMITTED
                and record.tool_invocations
            ):
                state = self.task_runtime.inspect(self._query.task_id)
                descriptor = state.phase or TaskPhaseDescriptor(
                    kind="agent-loop",
                    version=1,
                    phase="model",
                    status=TaskPhaseStatus.RUNNING,
                    session_id=self._session_id,
                )
                checkpoint = {
                    **dict(descriptor.checkpoint),
                    "model_tool_dispatch": ModelToolDispatch(
                        step=record.step,
                        request_id=record.request_id,
                        response=record.response,
                        finish_reason=record.finish_reason,
                        invocations=record.tool_invocations,
                    ).to_dict(),
                }
                self.task_runtime.record_task_phase(
                    self._query.task_id,
                    descriptor.advance(
                        phase=descriptor.phase,
                        status=TaskPhaseStatus.WAITING,
                        checkpoint=checkpoint,
                    ).with_join(
                        dependency_task_ids=tuple(
                            item.invocation_id
                            for item in record.tool_invocations
                        ),
                        join_policy="all_terminal",
                    ),
                    event_id=record.record_id,
                    event_type="model_phase",
                    payload=record.to_dict(),
                )
                return
            self.task_runtime.record_event(
                self._query.task_id,
                record.to_dict(),
                event_type="model_phase",
            )


        def _model_phase_attempts(
            self,
            task_id: str,
            request_id: str,
        ) -> int:
            if self.task_runtime is None:
                return 0
            matching = 0
            for event in self.task_runtime.read_events(
                    task_id,
                    after_sequence=0,
                    limit=100_000,
            ):
                payload = event.get("payload")
                if not (
                    event.get("event_type") == "model_phase"
                    and isinstance(payload, Mapping)
                    and str(payload.get("phase") or "")
                    == ModelPhaseStatus.REQUEST_PREPARED.value
                    and str(payload.get("request_id") or "") == request_id
                ):
                    continue
                matching += 1
            return matching


        async def _record_durable_tool_operation(
            self,
            tool_call: object,
            operation: DurableToolOperation,
        ) -> None:
            if self.task_runtime is None or self._query is None:
                return
            task_id = self._query.task_id
            state = self.task_runtime.inspect(task_id)
            call_id = str(getattr(tool_call, "id", "") or "")
            effect = next((
                item for item in state.side_effects
                if str(item.metadata.get("tool_call_id") or "") == call_id
            ), None)
            reference = operation.external_ref
            if effect is not None:
                certainty = (
                    SideEffectSubmissionCertainty.CONFIRMED
                    if operation.resolved_status.accepted
                    else SideEffectSubmissionCertainty.UNKNOWN
                )
                self.task_runtime.update_side_effect(
                    task_id,
                    effect.effect_id,
                    SideEffectStatus.PENDING,
                    external_object_id=(
                        reference.object_id if reference is not None else ""),
                    external_object_type=(
                        reference.object_type if reference is not None else ""),
                    external_system=(
                        reference.system if reference is not None else ""),
                    submission_certainty=certainty,
                    authoritative_query=(
                        {
                            "operation": reference.query_operation,
                            "arguments": dict(reference.query_arguments),
                        }
                        if reference is not None else None
                    ),
                    evidence={
                        "durable_operation": operation.to_dict(),
                    },
                    preflight={
                        "status": operation.resolved_status.value,
                        "durable_operation_id": operation.operation_id,
                        "poll_after": operation.poll_after,
                    },
                )
            self.task_runtime.record_event(
                task_id,
                {
                    "tool_call_id": call_id,
                    "operation": operation.to_dict(),
                },
                event_type="durable_tool_operation",
            )


        async def _record_tool_invocation_result(
            self,
            tool_call: object,
            result: ToolExecutionResult,
        ) -> None:
            if self.task_runtime is None or self._query is None:
                return
            tool_call_id = str(getattr(tool_call, "id", "") or "")
            phase = self.task_runtime.inspect(self._query.task_id).phase
            if phase is None:
                return
            raw_dispatch = phase.checkpoint.get("model_tool_dispatch")
            if not isinstance(raw_dispatch, Mapping):
                return
            dispatch = ModelToolDispatch.from_dict(raw_dispatch)
            invocations = list(dispatch.invocations)
            target = next((
                item for item in invocations
                if item.tool_call_id == tool_call_id
            ), None)
            if target is None:
                return
            completed = target.complete(result)
            resolved = tuple(
                completed if item.tool_call_id == tool_call_id else item
                for item in invocations
            )
            all_terminal = all(
                ToolInvocationStatus(item.status).terminal
                for item in resolved
            )
            checkpoint = {
                **dict(phase.checkpoint),
                "model_tool_dispatch": ModelToolDispatch(
                    step=dispatch.step,
                    request_id=dispatch.request_id,
                    response=dispatch.response,
                    finish_reason=dispatch.finish_reason,
                    invocations=resolved,
                ).to_dict(),
            }
            advanced = phase.advance(
                phase=phase.phase,
                status=(
                    TaskPhaseStatus.RUNNING
                    if all_terminal else TaskPhaseStatus.WAITING
                ),
                checkpoint=checkpoint,
            )
            if all_terminal:
                advanced = advanced.with_join(
                    dependency_task_ids=(), join_policy="")
            self.task_runtime.record_task_phase(
                self._query.task_id,
                advanced,
                event_id=(
                    f"{self._query.task_id}:tool:{tool_call_id}:result"),
                event_type="tool_invocation_result",
                payload={
                    "invocation": completed.to_dict(),
                    "all_terminal": all_terminal,
                },
            )


        def _record_hitl_failure(self, kind: str) -> None:
            key = str(kind or "").strip()
            if not key:
                return
            self._hitl_failure_counts[key] = (
                self._hitl_failure_counts.get(key, 0) + 1)


        def _runtime_snapshot(self, base: RuntimeSnapshot) -> RuntimeSnapshot:
            """每轮开始时刷新 MCP 健康状态，其余配置保持不可变快照。"""
            alive: frozenset[str] = frozenset()
            health_known = self.mcp_supervisor is not None
            if self.mcp_supervisor is not None:
                alive = frozenset(
                    str(item["name"]) for item in self.mcp_supervisor.status()
                    if item.get("alive"))
            snapshot = replace(
                base,
                alive_mcp_servers=alive,
                mcp_health_known=health_known,
            )
            task_id = str(
                getattr(self._query, "task_id", "")
                or getattr(self._turn, "current_task_id", "")
                or ""
            )
            if not task_id:
                return snapshot
            task_runtime = self.task_runtime
            if task_runtime is None:
                return snapshot
            try:
                state = task_runtime.inspect(task_id)
            except (KeyError, RuntimeError):
                return snapshot
            validator = getattr(
                task_runtime, "validate_execution_fence", None)
            return replace(
                snapshot,
                workspace_id=state.workspace_id,
                execution_epoch=state.execution_epoch,
                fence_token=state.fence_token,
                capability_grant=state.capability_grant,
                execution_fence_validator=(
                    cast(ExecutionFenceValidatorPort, validator)
                    if callable(validator) else None
                ),
            )

        def resolve_workspace_view(
            self,
            workspace_id: str,
            *,
            generation: int = 0,
        ) -> WorkspaceView:
            resolver = self.workspace_view_resolver
            resolve = getattr(resolver, "resolve", None)
            if not callable(resolve):
                raise RuntimeError("Workspace View Resolver unavailable")
            return cast(WorkspaceView, resolve(
                workspace_id,
                generation=generation,
            ))

        async def materialize_workspace_view(
            self,
            view: WorkspaceView,
            destination: str,
        ) -> WorkspaceMaterializationResult:
            materializer = self.workspace_materializer
            materialize = getattr(materializer, "materialize", None)
            if not callable(materialize):
                raise RuntimeError("Workspace Materializer unavailable")
            return cast(
                WorkspaceMaterializationResult,
                await materialize(
                    view,
                    destination,
                    cache=self.shared_workspace_cache,
                ),
            )


        def request_branch_publication(
            self,
            proposal: object,
        ) -> object:
            service = self.workspace_publication_service
            request = getattr(service, "request", None)
            if not callable(request):
                raise RuntimeError("Workspace Publication Service unavailable")
            return request(proposal)

        def approve_branch_publication(
            self,
            proposal_id: str,
            *,
            approved_by: str,
            reason: str = "",
        ) -> object:
            service = self.workspace_publication_service
            approve = getattr(service, "approve", None)
            if not callable(approve):
                raise RuntimeError("Workspace Publication Service unavailable")
            return approve(
                proposal_id,
                approved_by=approved_by,
                reason=reason,
            )

        def publish_branch_publication(self, proposal_id: str) -> object:
            service = self.workspace_publication_service
            publish = getattr(service, "publish", None)
            if not callable(publish):
                raise RuntimeError("Workspace Publication Service unavailable")
            return publish(proposal_id)

        def workspace_fencing_metrics(
            self,
            *,
            task_id: str = "",
            workspace_id: str = "",
        ) -> Mapping[str, object]:
            store = self.workspace_fencing_metrics_store
            summary = getattr(store, "summary", None)
            if not callable(summary):
                return {}
            return cast(Mapping[str, object], summary(
                task_id=task_id,
                workspace_id=workspace_id,
            ).to_dict())

        def storage_lifecycle_metrics(
            self,
            *,
            tenant_id: str = "",
        ) -> Mapping[str, object]:
            store = self.storage_lifecycle_metrics_store
            summary = getattr(store, "summary", None)
            if not callable(summary):
                return {}
            return cast(Mapping[str, object], summary(
                tenant_id=tenant_id,
            ).to_dict())

        def task_ready_timeline(
            self,
            task_id: str,
        ) -> TaskReadyTimeline | None:
            if self.task_runtime is None:
                return None
            getter = getattr(self.task_runtime, "task_ready_timeline", None)
            return getter(task_id) if callable(getter) else None


        def begin_drain(self) -> None:
            begin = getattr(self.task_runtime, "begin_drain", None)
            if callable(begin):
                begin()

        async def drain(self, timeout_seconds: float = 30.0) -> tuple[str, ...]:
            drain = getattr(self.task_runtime, "drain", None)
            interrupted = (
                tuple(await drain(timeout_seconds))
                if callable(drain) else ()
            )
            close = getattr(self.environment_pool, "close", None)
            if callable(close):
                await close()
            clear_all = getattr(
                self.affinity_store, "clear_all_active", None)
            if callable(clear_all):
                clear_all()
            else:
                clear_active = getattr(
                    self.affinity_store, "clear_active", None)
                if callable(clear_active) and self._session_id:
                    clear_active(self._session_id)
            return interrupted
