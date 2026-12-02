"""Agent gateway: tenant task admission, routing and session continuity."""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from dataclasses import replace
from collections.abc import Set
from typing import Callable, Mapping, Optional, Sequence

from krelcode.contracts.application import (
    RiskLevel,
    TaskBudget,
)
from krelcode.contracts.agent import AgentContractFactory
from krelcode.contracts.attribution import stable_project_id
from krelcode.contracts.concurrency import ConcurrencySnapshot
from krelcode.contracts.dependency_policy import (
    DependencyFailurePolicy,
    DependencyKind,
    default_dependency_failure_policy,
)
from krelcode.contracts.gateway import (
    AgentGatewayPort,
    AgentGatewayRequest,
    AgentGatewayResult,
    GatewayDependencyMode,
    GatewayAuditPort,
    GatewayDecision,
    GatewayCorrelation,
    GatewayLayer,
    TenantQuotaPort,
)
from krelcode.contracts.runtime import (
    HarnessReleaseIdentity,
    RuntimeIdentity,
    RuntimeRetryPolicy,
    RuntimeTask,
    RuntimeTaskExecutorPort,
    RuntimeTaskRuntimePort,
    RuntimeTaskState,
    RuntimeSandboxBinding,
)
from krelcode.contracts.release_rollback import (
    ReleaseRollbackRuntimeSnapshot,
    RollbackBudgetSummary,
    RollbackSideEffectSummary,
    RollbackTaskMode,
)
from krelcode.contracts.task_observability import (
    TaskRuntimeMetrics,
    TaskRuntimeObservation,
)
from .agent_routing import AgentRoute, AgentRouteHealth, select_agent_route
from .audit import NullGatewayAudit, StrictGatewayAudit
from .attempt_diagnostics import record_gateway_decision
from .dependency import blocking_dependency_reason
from .principal import (
    PrincipalVerificationError,
    resolve_gateway_principal,
)
from .quota import normalize_quota_decision
from .runtime_metrics import build_task_runtime_metrics


class AgentGatewayError(RuntimeError):
    """Base error for agent-task gateway execution."""


class _QuotaReleasingExecutor(RuntimeTaskExecutorPort):
    def __init__(
        self,
        executor: RuntimeTaskExecutorPort,
        quota: Optional[TenantQuotaPort],
        tenant_id: str,
        reservation_id: str = "",
        on_settled: Optional[
            Callable[[RuntimeTask, Optional[str], Optional[BaseException]], None]
        ] = None,
    ) -> None:
        self.executor = executor
        self.quota = quota
        self.tenant_id = tenant_id
        self.reservation_id = reservation_id
        self.on_settled = on_settled
        self._released = False

    async def execute(self, task: RuntimeTask) -> str:
        try:
            result = await self.executor.execute(task)
        except BaseException as exc:
            if self.on_settled is not None:
                self.on_settled(task, None, exc)
            raise
        else:
            if self.on_settled is not None:
                self.on_settled(task, result, None)
            return result
        finally:
            self.release()

    def release(self) -> None:
        if self.quota is None or self._released:
            return
        self._released = True
        settle = getattr(self.quota, "settle", None)
        if self.reservation_id and callable(settle):
            try:
                settle(
                    self.reservation_id,
                    tokens=0,
                    cost_usd=0.0,
                    usage_known=True,
                )
                return
            except KeyError:
                pass
        release = getattr(self.quota, "release", None)
        if not callable(release):
            return
        try:
            release(self.tenant_id, layer=GatewayLayer.AGENT)
        except TypeError:
            release(self.tenant_id)


class AgentGateway(AgentGatewayPort):
    """Task-scoped gateway over a production ``RuntimeTaskRuntimePort``.

    It does not assemble prompts, execute tools or inspect Sandbox internals.
    It admits a task, selects an agent route and hands a ``RuntimeTask`` to the
    runtime, which owns queueing, leases, timeout and recovery.
    """

    def __init__(
        self,
        runtime: RuntimeTaskRuntimePort,
        *,
        default_executor: Optional[RuntimeTaskExecutorPort] = None,
        routes: Optional[
            Mapping[str, RuntimeTaskExecutorPort | AgentRoute]
        ] = None,
        allowed_agents: Optional[Sequence[str]] = None,
        quota: Optional[TenantQuotaPort] = None,
        audit: Optional[GatewayAuditPort] = None,
        identity: Optional[RuntimeIdentity] = None,
        harness_release: Optional[HarnessReleaseIdentity] = None,
        retry_policy: Optional[RuntimeRetryPolicy] = None,
        sandbox_binding: Optional[RuntimeSandboxBinding] = None,
        affinity_store: Optional[object] = None,
        release_control: Optional[object] = None,
        dependency_policy: Optional[DependencyFailurePolicy] = None,
        dependency_mode: GatewayDependencyMode | str = (
            GatewayDependencyMode.BEST_EFFORT),
        enterprise_mode: bool = False,
        metrics: Optional[object] = None,
    ) -> None:
        self.runtime = runtime
        self.default_executor = default_executor
        self.routes = {
            str(key): (
                value if isinstance(value, AgentRoute)
                else AgentRoute(name=str(key), executor=value)
            )
            for key, value in (routes or {}).items()
        }
        self.allowed_agents = (
            tuple(dict.fromkeys(
                str(item).strip()
                for item in allowed_agents or ()
                if str(item).strip()
            ))
            if allowed_agents is not None else None
        )
        self.quota = quota
        self.dependency_mode = GatewayDependencyMode(dependency_mode)
        self.enterprise_mode = bool(enterprise_mode)
        self.metrics = metrics
        self.dependency_policy = (
            dependency_policy
            or default_dependency_failure_policy(
                strict=(
                    self.dependency_mode is GatewayDependencyMode.STRICT))
        )
        resolved_audit = audit or NullGatewayAudit()
        self.audit = (
            StrictGatewayAudit(resolved_audit)
            if self.dependency_mode is GatewayDependencyMode.STRICT
            else resolved_audit
        )
        self.identity = identity or RuntimeIdentity()
        self.harness_release = harness_release or HarnessReleaseIdentity()
        self.retry_policy = retry_policy or RuntimeRetryPolicy()
        self.sandbox_binding = sandbox_binding or RuntimeSandboxBinding()
        self.affinity_store = affinity_store
        self.release_control = release_control
        self._task_correlations: dict[str, GatewayCorrelation] = {}
        self._task_releases: dict[str, HarnessReleaseIdentity] = {}
        self.last_execution_audit_error = ""

    async def submit(
        self,
        request: AgentGatewayRequest,
    ) -> AgentGatewayResult:
        try:
            context, principal = resolve_gateway_principal(
                request.context,
                fallback_identity=self.identity,
                enterprise_mode=self.enterprise_mode,
            )
        except PrincipalVerificationError as exc:
            decision = GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=False,
                reason=str(exc),
                route=request.route_key or request.agent_definition,
            )
            self._audit(request, "agent.identity_deny", decision, {})
            return AgentGatewayResult(
                accepted=False,
                route=decision.route,
                reason=decision.reason,
                decision=decision,
            )
        request = replace(
            request,
            context=replace(
                context,
                metadata={
                    **dict(context.metadata),
                    "principal_identity_digest": principal.identity_digest,
                    "principal_source": str(getattr(
                        principal.source, "value", principal.source)),
                },
            ),
        )
        dependency = self._dependency_reason(request)
        if dependency:
            decision = GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=False,
                reason=dependency,
                route=request.route_key or request.agent_definition,
            )
            self._audit(request, "agent.dependency_deny", decision, {})
            return AgentGatewayResult(
                accepted=False,
                route=decision.route,
                reason=decision.reason,
                decision=decision,
            )
        release_routing = self._release_routing(request)
        if release_routing:
            required_batch_id = str(
                release_routing.get("selected_batch_id") or "")
            request = replace(
                request,
                context=replace(
                    request.context,
                    metadata={
                        **dict(request.context.metadata),
                        "release_routing": release_routing,
                        "required_release_batch_id": required_batch_id,
                        "required_runtime_release_id": str(
                            release_routing.get(
                                "selected_release_id") or ""),
                        "required_runtime_release_hash": str(
                            release_routing.get(
                                "selected_release_hash") or ""),
                    },
                ),
            )
        route, routing = self._select_route(request)
        if release_routing:
            routing = {**routing, "release_routing": release_routing}
        if route is None:
            decision = GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=False,
                reason=str(routing.get(
                    "reason", "没有兼容的 agent route")),
                route=request.route_key or request.agent_definition,
                metadata={"routing": routing},
            )
            self._audit(request, "agent.route", decision, {
                "routing": routing,
            })
            return AgentGatewayResult(
                accepted=False,
                route=decision.route,
                reason=decision.reason,
                decision=decision,
                metadata={"routing": routing},
            )
        policy_reason = self._policy_reason(request, route)
        if policy_reason:
            decision = GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=False,
                reason=policy_reason,
                route=route.name,
            )
            self._audit(request, "agent.deny", decision, {})
            return AgentGatewayResult(
                accepted=False,
                route=route.name,
                reason=policy_reason,
                decision=decision,
            )
        application = request.application
        contract = request.agent_contract
        if (
            contract is not None
            and application is not None
            and contract.intent != application
        ):
            decision = GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=False,
                reason="application 与 agent_contract.intent 不一致",
                route=route.name,
            )
            self._audit(request, "agent.deny", decision, {})
            return AgentGatewayResult(
                accepted=False,
                route=route.name,
                reason=decision.reason,
                decision=decision,
            )
        if contract is not None:
            application = contract.intent
            request_identity = self._request_identity(request)
            if (
                contract.principal.principal_id
                != request_identity.principal_id
                or contract.principal.tenant_id != request_identity.tenant_id
            ):
                decision = GatewayDecision(
                    layer=GatewayLayer.AGENT,
                    allowed=False,
                    reason="AgentContract 身份与 GatewayContext 不一致",
                    route=route.name,
                )
                self._audit(request, "agent.deny", decision, {})
                return AgentGatewayResult(
                    accepted=False,
                    route=route.name,
                    reason=decision.reason,
                    decision=decision,
                )
        if application is None:
            decision = GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=False,
                reason="AgentGateway 必须提交显式 ApplicationRequest",
                route=route.name,
            )
            self._audit(request, "agent.deny", decision, {
                "reason": "missing_application_request",
            })
            return AgentGatewayResult(
                accepted=False,
                route=route.name,
                reason=decision.reason,
                decision=decision,
            )
        selected_release = self._route_release(route)
        if (
            contract is not None
            and selected_release.release_batch_id
            and (
                contract.harness_release.release_id
                != selected_release.release_id
                or contract.harness_release.release_hash
                != selected_release.release_hash
                or contract.harness_release.release_batch_id
                != selected_release.release_batch_id
            )
        ):
            decision = GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=False,
                reason="AgentContract 固定 Release 与选中 Route 不一致",
                route=route.name,
                metadata={"routing": routing},
            )
            self._audit(request, "agent.release_deny", decision, {
                "routing": routing,
            })
            return AgentGatewayResult(
                accepted=False,
                route=route.name,
                reason=decision.reason,
                decision=decision,
                metadata={"routing": routing},
            )
        contract = contract or AgentContractFactory.from_application(
            application,
            principal=self._request_identity(request),
            harness_release=selected_release,
            sandbox=self.sandbox_binding,
            tool_allowlist=request.tool_allowlist,
            metadata={
                "gateway_request_id": request.context.request_id,
                **dict(request.metadata),
            },
        )
        input_errors = contract.validate_inputs(
            request.message, request.images)
        if input_errors:
            decision = GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=False,
                reason="AgentContract 输入无效: " + "; ".join(input_errors),
                route=route.name,
            )
            self._audit(request, "agent.deny", decision, {})
            return AgentGatewayResult(
                accepted=False,
                route=route.name,
                reason=decision.reason,
                decision=decision,
            )
        route_decision = GatewayDecision(
            layer=GatewayLayer.AGENT,
            allowed=True,
            route=route.name,
            metadata={
                "agent_definition": route.agent_definition,
                "session_id": request.session_id,
                "routing": routing,
            },
        )
        reserved = self._reserve(request, application.budget)
        if not reserved.allowed:
            self._audit(request, "agent.admit", reserved, {
                "route": route.name,
            })
            return AgentGatewayResult(
                accepted=False,
                route=route.name,
                reason=reserved.reason,
                decision=reserved,
            )
        turn_id = f"turn-{uuid.uuid4().hex}"
        resolved_tool_allowlist = (
            request.tool_allowlist
            if request.tool_allowlist is not None
            else contract.authority.allowed_tools
        )
        deadline_at = _deadline(
            application.budget.timeout_seconds,
            request.context.budget.timeout_seconds,
        )
        attribution = request.context.usage_attribution(
            agent_id=route.agent_definition,
            task_type=str(
                request.metadata.get("task_type")
                or application.metadata.get("task_type")
                or ""
            ),
        )
        if not attribution.project_id:
            workspace_hint = str(
                request.metadata.get("workspace_root")
                or application.metadata.get("workspace_root")
                or ""
            )
            if workspace_hint:
                attribution = attribution.merged(
                    project_id=stable_project_id(workspace_hint))
        task = RuntimeTask(
            turn_id=turn_id,
            message=request.message,
            application=application,
            images=request.images,
            tool_allowlist=resolved_tool_allowlist,
            reminder_ids=request.reminder_ids,
            identity=contract.principal,
            attribution=attribution,
            harness_release=contract.harness_release,
            retry_policy=self.retry_policy,
            sandbox=contract.sandbox,
            deadline_at=deadline_at,
            agent_contract=contract,
            business_task_id=request.context.task_id,
            runtime_execution_id=request.context.execution_id,
            metadata={
                "gateway_request_id": request.context.request_id,
                "gateway_trace_id": request.context.trace_id,
                "gateway_traceparent": request.context.traceparent,
                "gateway_trace_state": dict(request.context.trace_state),
                "release_pinned_at": time.time(),
                "release_batch_id": (
                    contract.harness_release.release_batch_id),
                "release_stage": contract.harness_release.release_stage,
                "release_routing": release_routing,
                "session_id": request.session_id,
                "agent_definition": route.agent_definition,
                "gateway_route": route.name,
                "gateway_route_version": route.version,
                "gateway_routing": routing,
                "project_id": attribution.project_id,
                "workload_id": attribution.workload_id,
                "task_type": attribution.task_type,
                **dict(route.metadata),
                **dict(request.metadata),
                "agent_contract_id": contract.contract_id,
            },
        )
        executor = _QuotaReleasingExecutor(
            route.executor,
            self.quota,
            request.context.tenant_id,
            reservation_id=str(
                reserved.metadata.get("reservation_id") or ""),
            on_settled=lambda task, result, error: (
                self._audit_execution_settled_safe(
                    request,
                    route.name,
                    task,
                    result,
                    error,
                    reservation_id=str(
                        reserved.metadata.get("reservation_id") or ""),
                )
            ),
        )
        try:
            handle = self.runtime.submit(task, executor)
        except Exception as exc:
            executor.release()
            rejected = GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=False,
                reason=(
                    "runtime submit failed: "
                    f"{type(exc).__name__}"),
                route=route.name,
            )
            self._audit(
                request,
                "agent.submit_error",
                rejected,
                {"route": route.name, "error_type": type(exc).__name__},
            )
            raise
        task_id = handle.task_id
        self._task_releases[task_id] = contract.harness_release
        state = handle.state
        business_task_id = state.business_task_id
        runtime_execution_id = state.runtime_execution_id or task_id
        attribution = attribution.merged(
            task_id=business_task_id,
            business_task_id=business_task_id,
            runtime_execution_id=runtime_execution_id,
            attribution_status=state.attribution_status,
        )
        self.register_task_correlation(
            replace(request.context, turn_id=turn_id).correlation(
                task_id=business_task_id,
                execution_id=runtime_execution_id,
                agent_id=route.agent_definition,
            )
        )
        self._audit(
            request,
            "agent.submit",
            route_decision,
            {
                "task_id": task_id,
                "business_task_id": business_task_id,
                "runtime_execution_id": runtime_execution_id,
                "turn_id": turn_id,
                "route": route.name,
                "agent_definition": route.agent_definition,
                "release_id": contract.harness_release.release_id,
                "release_hash": contract.harness_release.release_hash,
                "release_batch_id": (
                    contract.harness_release.release_batch_id),
                "release_stage": contract.harness_release.release_stage,
            },
        )
        return AgentGatewayResult(
            accepted=True,
            task_id=task_id,
            business_task_id=business_task_id,
            runtime_execution_id=runtime_execution_id,
            route=route.name,
            handle=handle,
            decision=route_decision,
            metadata={
                "turn_id": turn_id,
                "business_task_id": business_task_id,
                "runtime_execution_id": runtime_execution_id,
                "attribution_status": str(getattr(
                    state.attribution_status,
                    "value",
                    state.attribution_status,
                )),
                "agent_definition": route.agent_definition,
                "session_id": request.session_id,
                "routing": routing,
                "usage_attribution": attribution.to_dict(),
            },
        )

    def inspect(self, task_id: str) -> RuntimeTaskState:
        return self.runtime.inspect(task_id)

    def bind_affinity_store(self, affinity_store: object) -> None:
        self.affinity_store = affinity_store

    def register_task_correlation(
        self,
        correlation: GatewayCorrelation,
    ) -> None:
        runtime_execution_id = str(
            correlation.execution_id or correlation.task_id).strip()
        if not runtime_execution_id:
            raise ValueError(
                "Gateway task correlation 需要 "
                "runtime_execution_id 或 task_id")
        self._task_correlations[runtime_execution_id] = correlation

    def runtime_metrics(
        self,
        *,
        now: float | None = None,
        long_waiting_seconds: float = 300.0,
        event_limit: int = 1_000,
    ) -> TaskRuntimeMetrics:
        observations: list[TaskRuntimeObservation] = []
        event_window_limited_tasks = 0
        for runtime_execution_id, correlation in sorted(
            self._task_correlations.items()
        ):
            try:
                state = self.runtime.inspect(runtime_execution_id)
            except KeyError:
                continue
            events: Sequence[Mapping[str, object]] = ()
            reader = getattr(self.runtime, "read_events", None)
            if callable(reader):
                events = reader(
                    runtime_execution_id,
                    after_sequence=0,
                    limit=max(1, int(event_limit)),
                )
                if len(events) >= max(1, int(event_limit)):
                    event_window_limited_tasks += 1
            observations.append(TaskRuntimeObservation(
                correlation=correlation,
                state=state,
                events=tuple(events),
                observed_at=time.time() if now is None else float(now),
            ))
        metrics = build_task_runtime_metrics(
            observations,
            now=now,
            long_waiting_seconds=long_waiting_seconds,
        )
        return replace(metrics, metadata={
            **dict(metrics.metadata),
            "event_window_limited_tasks": event_window_limited_tasks,
            "event_window_limit": max(1, int(event_limit)),
        })

    def concurrency_snapshot(self) -> ConcurrencySnapshot:
        runtime_metrics = self.runtime_metrics()
        runtime_queued = runtime_metrics.queued_tasks
        runtime_active_leases = runtime_metrics.active_leases
        fairness = ()
        runtime_snapshot_method = getattr(
            self.runtime, "concurrency_snapshot", None)
        runtime_snapshot = (
            runtime_snapshot_method()
            if callable(runtime_snapshot_method) else None
        )
        if runtime_snapshot is not None:
            runtime_queued = runtime_snapshot.runtime_queued_tasks
            runtime_active_leases = (
                runtime_snapshot.runtime_active_leases)
            fairness = runtime_snapshot.fairness
        capacity_snapshot = getattr(self.runtime, "capacity_snapshot", None)
        if callable(capacity_snapshot) and runtime_snapshot is None:
            snapshot = capacity_snapshot()
            fairness = tuple(getattr(snapshot, "fairness", ()))
            for resource in getattr(snapshot, "resources", ()):
                if str(getattr(resource, "name", "")) == "tasks":
                    runtime_queued = int(getattr(resource, "queued", 0))
                    break
        quota_snapshot_method = getattr(
            self.quota, "concurrency_snapshot", None)
        quota_snapshot = (
            quota_snapshot_method()
            if callable(quota_snapshot_method) else None
        )
        return ConcurrencySnapshot(
            gateway_inflight_requests=(
                quota_snapshot.gateway_inflight_requests
                if quota_snapshot is not None else 0
            ),
            runtime_queued_tasks=runtime_queued,
            runtime_active_leases=runtime_active_leases,
            fairness=fairness,
            metadata={
                "runtime_scope": (
                    "all_runtime_tasks"
                    if runtime_snapshot is not None
                    else "gateway_correlated_runtime_tasks"
                ),
                "gateway_scope": (
                    dict(quota_snapshot.metadata)
                    if quota_snapshot is not None else {}
                ),
            },
        )

    async def cancel(self, task_id: str) -> bool:
        return await self.runtime.cancel(task_id)

    async def pause(self, task_id: str) -> bool:
        return await self.runtime.pause(task_id)

    async def resume(self, task_id: str) -> bool:
        return await self.runtime.resume(task_id)

    async def prepare_release_rollback(
        self,
        batch_id: str,
        *,
        mode: RollbackTaskMode | str,
    ) -> ReleaseRollbackRuntimeSnapshot:
        selected_mode = RollbackTaskMode(mode)
        affected: list[str] = []
        cancelled: list[str] = []
        paused: list[str] = []
        running: list[str] = []
        side_effect_tasks: list[str] = []
        counts = {
            "committed": 0,
            "pending": 0,
            "unknown": 0,
            "compensation_failed": 0,
        }
        errors: list[str] = []
        for task_id, release in sorted(self._task_releases.items()):
            if release.release_batch_id != batch_id:
                continue
            affected.append(task_id)
            try:
                state = self.runtime.inspect(task_id)
            except Exception as exc:
                errors.append(
                    f"{task_id}:inspect:{type(exc).__name__}:{exc}")
                running.append(task_id)
                continue
            for effect in state.side_effects:
                status = str(getattr(effect.status, "value", effect.status))
                if status in counts:
                    counts[status] += 1
            if state.side_effects:
                side_effect_tasks.append(task_id)
            if state.status.terminal:
                continue
            try:
                if selected_mode is RollbackTaskMode.CANCEL:
                    if await self.cancel(task_id):
                        cancelled.append(task_id)
                elif selected_mode is RollbackTaskMode.PAUSE:
                    if await self.pause(task_id):
                        paused.append(task_id)
            except Exception as exc:
                errors.append(
                    f"{task_id}:{selected_mode.value}:"
                    f"{type(exc).__name__}:{exc}")
            try:
                updated = self.runtime.inspect(task_id)
            except Exception:
                updated = state
            if not updated.status.terminal:
                running.append(task_id)
        budget = RollbackBudgetSummary(
            status="settled" if not affected else "unknown",
            task_ids=tuple(dict.fromkeys((*affected, *side_effect_tasks))),
        )
        return ReleaseRollbackRuntimeSnapshot(
            batch_id=batch_id,
            affected_task_ids=tuple(affected),
            cancelled_task_ids=tuple(cancelled),
            paused_task_ids=tuple(paused),
            running_task_ids=tuple(dict.fromkeys(running)),
            side_effects=RollbackSideEffectSummary(
                committed=counts["committed"],
                pending=counts["pending"],
                unknown=counts["unknown"],
                compensation_failed=counts["compensation_failed"],
                task_ids=tuple(dict.fromkeys(side_effect_tasks)),
            ),
            budget=budget,
            errors=tuple(errors),
            metadata={
                "mode": selected_mode.value,
                "budget_source": (
                    "unavailable_per_task" if affected else "not_applicable"),
            },
        )

    def _select_route(
        self,
        request: AgentGatewayRequest,
    ) -> tuple[Optional[AgentRoute], dict[str, object]]:
        return select_agent_route(
            self.routes,
            self.default_executor,
            request,
            policy_reason=lambda route: self._policy_reason(request, route),
            affinity_store=self.affinity_store,
        )

    def _release_routing(
        self,
        request: AgentGatewayRequest,
    ) -> dict[str, object]:
        controller = self.release_control
        route_release = getattr(controller, "route", None)
        if controller is None or not callable(route_release):
            return {}
        metadata = dict(request.context.metadata)
        batch_id = str(metadata.get("release_canary_batch_id") or "")
        if not batch_id:
            return {}
        routing_key, routing_source = self._trusted_release_routing_key(request)
        try:
            decision = route_release(
                batch_id,
                routing_key=routing_key,
                current_batch_id=str(
                    metadata.get("current_release_batch_id") or ""),
                current_release_id=str(
                    metadata.get("current_runtime_release_id")
                    or self.harness_release.release_id),
                current_release_hash=str(
                    metadata.get("current_runtime_release_hash")
                    or self.harness_release.release_hash),
            )
            payload = decision.to_dict()
            if not isinstance(payload, dict):
                return {}
            payload["routing_key_source"] = routing_source
            payload["assignment_digest"] = routing_key
            return payload
        except Exception as exc:
            return {
                "requested_batch_id": batch_id,
                "selected_batch_id": batch_id,
                "error_type": type(exc).__name__,
                "reason": str(exc),
            }

    @staticmethod
    def _trusted_release_routing_key(
        request: AgentGatewayRequest,
    ) -> tuple[str, str]:
        context = request.context
        principal = context.verified_principal
        principal_digest = (
            principal.identity_digest
            if principal is not None
            else str(context.metadata.get(
                "principal_identity_digest") or context.principal_id)
        )
        if context.task_id:
            subject, source = context.task_id, "authenticated_task_id"
        elif context.session_id or request.session_id:
            subject = context.session_id or request.session_id
            source = "authenticated_session_id"
        else:
            subject, source = context.request_id, "authenticated_request_id"
        material = "\x1f".join((
            "release-canary-v1",
            principal_digest,
            context.tenant_id,
            context.project_id,
            context.workspace_id,
            subject,
        ))
        return hashlib.sha256(material.encode("utf-8")).hexdigest(), source

    def _route_release(
        self,
        route: AgentRoute,
    ) -> HarnessReleaseIdentity:
        if not route.release_batch_id:
            return self.harness_release
        if route.harness_release is None:
            raise RuntimeError("Canary AgentRoute 缺少完整 Release 身份")
        return route.harness_release

    def _policy_reason(
        self,
        request: AgentGatewayRequest,
        route: AgentRoute,
    ) -> str:
        context_allowed = _string_values(
            request.context.metadata.get("agent_allowlist"))
        candidates = {
            route.name,
            route.agent_definition,
            request.agent_definition,
            request.route_key,
        }
        candidates.discard("")
        if context_allowed and not candidates.intersection(context_allowed):
            return "agent 不在租户允许列表"
        if (
            self.allowed_agents is not None
            and not candidates.intersection(self.allowed_agents)
        ):
            return "agent 不在 gateway 允许列表"
        return ""

    def _request_identity(self, request: AgentGatewayRequest) -> RuntimeIdentity:
        verified = request.context.verified_principal
        principal_id = (
            verified.principal_id if verified is not None else ""
        ) or request.context.principal_id or "local"
        tenant_id = (
            verified.tenant_id if verified is not None else ""
        ) or request.context.tenant_id or "local"
        if principal_id == "local" and self.identity.principal_id:
            principal_id = self.identity.principal_id
        if tenant_id == "local" and self.identity.tenant_id:
            tenant_id = self.identity.tenant_id
        return RuntimeIdentity(
            principal_id=principal_id,
            tenant_id=tenant_id,
            organization_id=self.identity.organization_id,
            auth_method=(
                verified.auth_method if verified is not None
                else self.identity.auth_method
            ),
            scopes=(verified.scopes if verified is not None else ()),
        )

    def _reserve(
        self,
        request: AgentGatewayRequest,
        budget: TaskBudget,
    ) -> GatewayDecision:
        if self.quota is None:
            return GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=True,
                route=f"tenant:{request.context.tenant_id}",
            )
        reserve = getattr(self.quota, "reserve", None)
        if not callable(reserve):
            return GatewayDecision(
                layer=GatewayLayer.AGENT,
                allowed=True,
                route="quota:unavailable",
            )
        try:
            decision = reserve(
                request.context.tenant_id,
                # Task budget is enforced by the Harness. Agent admission is
                # task-granular and must not charge the LLM token window.
                tokens=0,
                cost_usd=max(0.0, float(budget.max_cost_usd or 0.0)),
                layer=GatewayLayer.AGENT,
                task_id=(
                    request.context.task_id
                    or request.context.request_id
                ),
                attribution=request.context.usage_attribution(
                    agent_id=request.agent_definition,
                    task_type=str(
                        request.metadata.get("task_type") or ""),
                ),
            )
        except TypeError:
            decision = reserve(
                request.context.tenant_id,
                tokens=0,
                cost_usd=max(0.0, float(budget.max_cost_usd or 0.0)),
                task_id=(
                    request.context.task_id
                    or request.context.request_id
                ),
            )
        return normalize_quota_decision(decision, GatewayLayer.AGENT)

    def _dependency_reason(
        self,
        request: AgentGatewayRequest,
    ) -> str:
        risk_profile = (
            request.application.risk
            if request.application is not None else None)
        risk = RiskLevel(
            getattr(risk_profile, "level", risk_profile)
            or request.context.metadata.get("risk", "medium")
        )
        return blocking_dependency_reason(
            self.dependency_policy,
            (
                (
                    DependencyKind.AUDIT,
                    bool(getattr(self.audit, "available", True)),
                    "audit",
                ),
                (
                    DependencyKind.QUOTA,
                    bool(
                        self.quota is not None
                        and callable(getattr(self.quota, "reserve", None))
                        and callable(getattr(self.quota, "settle", None))
                    ),
                    "quota",
                ),
                (
                    DependencyKind.POLICY,
                    bool(
                        self.allowed_agents is not None
                        or _string_values(request.context.metadata.get(
                            "agent_allowlist"))
                    ),
                    "agent policy",
                ),
            ),
            risk=risk,
            enterprise_mode=self.enterprise_mode,
            prefix=(
                "strict gateway dependency unavailable"
                if self.dependency_mode is GatewayDependencyMode.STRICT
                else "gateway dependency unavailable"
            ),
        )

    def _audit(
        self,
        request: AgentGatewayRequest,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
    ) -> None:
        record_gateway_decision(
            self.metrics,
            GatewayLayer.AGENT,
            action,
            decision,
            route_id=decision.route,
        )
        self.audit.record(
            GatewayLayer.AGENT,
            request.context,
            action,
            decision,
            metadata,
            correlation=request.context.correlation(
                task_id=str(metadata.get("task_id") or ""),
                agent_id=(
                    request.agent_definition
                    or str(metadata.get("agent_definition") or "")
                ),
                execution_id=str(
                    metadata.get("runtime_execution_id") or ""),
            ),
        )

    def _audit_execution_settled(
        self,
        request: AgentGatewayRequest,
        route: str,
        task: RuntimeTask,
        result: Optional[str],
        error: Optional[BaseException],
        *,
        reservation_id: str,
    ) -> None:
        execution_status = (
            "unknown"
            if isinstance(error, asyncio.CancelledError)
            else "failed"
            if error is not None
            else "succeeded"
        )
        side_effect_status = ""
        try:
            state = self.runtime.inspect(task.task_id)
            statuses = {
                str(getattr(item.status, "value", item.status))
                for item in state.side_effects
            }
            side_effect_status = (
                "unknown" if statuses.intersection({"unknown", "pending"})
                else "failed" if statuses.intersection({
                    "failed", "compensation_failed",
                })
                else "committed" if "committed" in statuses
                else "not_applied"
            )
        except (KeyError, RuntimeError):
            pass
        decision = GatewayDecision(
            layer=GatewayLayer.AGENT,
            allowed=True,
            reason=(
                f"{type(error).__name__}: {error}"
                if error is not None else ""
            ),
            route=route,
        )
        self.audit.record(
            GatewayLayer.AGENT,
            request.context,
            "agent.execution_settled",
            decision,
            {
                "task_id": task.business_task_id,
                "business_task_id": task.business_task_id,
                "runtime_execution_id": task.runtime_execution_id,
                "execution_status": execution_status,
                "result_digest": (
                    hashlib.sha256(result.encode("utf-8")).hexdigest()
                    if result is not None else ""),
                "side_effect_status": side_effect_status,
                "idempotency_key": task.idempotency_key,
                "reservation_id": reservation_id,
                "release_id": task.harness_release.release_id,
                "release_hash": task.harness_release.release_hash,
                "release_batch_id": (
                    task.harness_release.release_batch_id),
                "release_stage": task.harness_release.release_stage,
                "error_type": (
                    type(error).__name__ if error is not None else ""),
                "approval_case_id": str(
                    task.metadata.get("approval_case_id") or ""),
            },
            correlation=request.context.correlation(
                task_id=task.business_task_id,
                execution_id=task.runtime_execution_id,
                agent_id=route,
            ),
        )

    def _audit_execution_settled_safe(
        self,
        request: AgentGatewayRequest,
        route: str,
        task: RuntimeTask,
        result: Optional[str],
        error: Optional[BaseException],
        *,
        reservation_id: str,
    ) -> None:
        try:
            self._audit_execution_settled(
                request, route, task, result, error,
                reservation_id=reservation_id)
        except Exception as exc:
            self.last_execution_audit_error = (
                f"{type(exc).__name__}: {exc}")


def _deadline(*timeouts: Optional[float]) -> Optional[float]:
    resolved = [
        float(value) for value in timeouts
        if value is not None and float(value) > 0
    ]
    if not resolved:
        return None
    return time.time() + min(resolved)


def _string_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if (
        isinstance(value, (Sequence, Set))
        and not isinstance(value, (bytes, bytearray, str))
    ):
        return tuple(str(item) for item in value if str(item))
    return ()


__all__ = [
    "AgentGateway",
    "AgentGatewayError",
    "AgentRoute",
    "AgentRouteHealth",
]
