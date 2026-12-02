"""LLM gateway: model-call routing, tenant quotas and provider fallback."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import AsyncIterator, Optional

from krelcode.contracts.application import TaskBudget
from krelcode.contracts.application import RiskLevel
from krelcode.contracts.budget import (
    BillingEstimate,
    BudgetGuarantee,
    BudgetReconciliationRecord,
    BudgetScopeKind,
    BudgetScopeRef,
    PriceVersion,
)
from krelcode.contracts.gateway import (
    AdaptiveEndpointSelectionPolicy,
    EndpointRouteDecision,
    GatewayAuditPort,
    GatewayContext,
    GatewayDecision,
    GatewayDependencyMode,
    GatewayAttemptMetrics,
    GatewayLayer,
    GatewayMetricsPort,
    GatewayRecoveryEvent,
    GatewayRecoveryEventKind,
    GatewayStreamMetrics,
    LLMCallBudget,
    LLMErrorClassification,
    LLMErrorKind,
    LLMGatewayRequest,
    LLMGatewayRoute,
    LLMRecoveryAction,
    LLMRecoveryDecision,
    ModelAlias,
    ModelRouteCandidate,
    ModelRouteDecision,
    ModelRouteRejection,
    ModelRouteTarget,
    ProviderHealthPort,
    QuotaReservation,
    QuotaReservationDenied,
    QuotaReservationStatus,
    TenantQuota,
    TenantQuotaPort,
)
from krelcode.contracts.outcome import BusinessOutcome
from krelcode.contracts.gateway_routing_policy import (
    ModelRouteSwitchReason,
    ModelRouteTier,
    ModelRoutingMode,
    ModelRoutingPlan,
    RouteAutonomyReport,
    StepRoutingDecision,
    StepRoutingOutcome,
    StepRoutingSignals,
    TurnModelPin,
)
from krelcode.contracts.dependency_policy import (
    DependencyFailurePolicy,
    DependencyKind,
    default_dependency_failure_policy,
)
from krelcode.core.messages import Message
from krelcode.core.pricing import price_quote as _price_quote
from krelcode.llm.base import (
    EvidenceChannel,
    LLMEvent,
    LLMProvider,
    PreparedLLMRequest,
    ProviderCapabilities,
    StreamFinished,
    ToolSpec,
    supports_keyword_argument,
)
from krelcode.llm.error_policy import (
    budget_exhausted as _budget_exhausted,
    classify_llm_error as _classify_llm_error,
)
from krelcode.llm.retry import RetryingProvider
from krelcode.llm.streaming import (
    ContentAccumulator,
    ContentRetentionPolicy,
    LLMStreamTruncatedError,
    SSEParseLimits,
    StreamDeadlineExceeded,
    StreamIdleTimeout,
    StreamRetentionStats,
    StreamTermination,
    StreamTimingEvent,
    StreamTimingPhase,
    controlled_stream,
)
from .audit import NullGatewayAudit, StrictGatewayAudit
from .attempt_diagnostics import record_gateway_decision
from .dependency import blocking_dependency_reason
from .principal import (
    PrincipalVerificationError,
    resolve_gateway_principal,
)
from .llm_support import (
    adapter_version as _adapter_version,
    eligible_candidates,
    estimate_input_tokens as _estimate_input_tokens,
    estimated_output_tokens as _estimated_output_tokens,
    fallback_names,
    is_first_token as _is_first_token,
    prepare_provider,
    RequestPolicy,
    request_capabilities,
    requested_quality_floor,
    settle_quota as _settle_quota,
    ttft_ms as _ttft_ms,
    with_idle_timeout as _with_idle_timeout,
)
from .llm_errors import (
    LLMGatewayBudgetExhausted,
    LLMGatewayContextLengthError,
    LLMGatewayDenied,
    LLMGatewayError,
)
from .metrics import NullGatewayMetrics
from .model_routing import (
    assess_route_switch_cost,
    decide_step_route,
)
from .quota import InMemoryTenantQuota, normalize_quota_decision


@dataclass(frozen=True)
class _AttemptRouting:
    candidate: ModelRouteCandidate
    endpoint: EndpointRouteDecision


class LLMGateway:
    """Provider-compatible gateway with explicit model-call boundaries.

    The class implements the existing ``LLMProvider`` surface so AgentLoop can
    consume it without a second execution path.  Quota and audit decisions are
    scoped to this one model call; MCP ACLs and task budgets remain in their own
    gateway planes.
    """

    def __init__(
        self,
        providers: Mapping[str, LLMProvider] | LLMProvider,
        *,
        default_provider: str = "",
        routes: Optional[Mapping[str, str]] = None,
        model_aliases: Optional[Mapping[str, ModelAlias]] = None,
        model_routing_plans: Optional[
            Mapping[str, ModelRoutingPlan]
        ] = None,
        routing_mode: ModelRoutingMode | str = ModelRoutingMode.ENABLED,
        fallback_providers: (
            Mapping[str, Sequence[str]] | Sequence[str] | None
        ) = None,
        quota: Optional[TenantQuotaPort] = None,
        quota_policy: Optional[TenantQuota] = None,
        audit: Optional[GatewayAuditPort] = None,
        context: Optional[GatewayContext] = None,
        metrics: Optional[GatewayMetricsPort] = None,
        health: Optional[ProviderHealthPort] = None,
        adaptive_endpoint_policy: Optional[
            AdaptiveEndpointSelectionPolicy
        ] = None,
        dependency_policy: Optional[DependencyFailurePolicy] = None,
        dependency_mode: GatewayDependencyMode | str = (
            GatewayDependencyMode.BEST_EFFORT),
        enterprise_mode: bool = False,
        request_policy: Optional[RequestPolicy] = None,
        stream_idle_timeout_seconds: float = 120.0,
        request_timeout_seconds: Optional[float] = None,
        max_total_attempts: int = 4,
        max_attempts_per_target: Optional[int] = None,
        retry_base_delay_seconds: float = 0.5,
        retry_max_delay_seconds: float = 8.0,
        max_retry_after_seconds: float = 120.0,
        sse_parse_limits: Optional[SSEParseLimits] = None,
        content_retention_policy: Optional[ContentRetentionPolicy] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        if isinstance(providers, Mapping):
            if not providers:
                raise ValueError("LLMGateway 至少需要一个 provider")
            raw_providers = {
                str(name): provider for name, provider in providers.items()
            }
            resolved_default = str(default_provider or "").strip()
        else:
            name = str(getattr(providers, "name", "") or "default")
            raw_providers = {name: providers}
            resolved_default = str(default_provider or name).strip()
        self.providers: dict[str, LLMProvider] = {}
        self._provider_attempt_limits: dict[str, int] = {}
        for name, provider in raw_providers.items():
            self.providers[name] = self._gateway_provider(provider)
            self._provider_attempt_limits[name] = (
                max(1, max_attempts_per_target)
                if max_attempts_per_target is not None
                else self._wrapped_attempt_limit(provider)
            )
        if resolved_default not in self.providers:
            if default_provider:
                raise ValueError(f"未知默认 provider: {resolved_default}")
            resolved_default = sorted(self.providers)[0]
        self.default_provider = resolved_default
        self.routes = {
            str(key): str(value)
            for key, value in (routes or {}).items()
            if str(key) and str(value)
        }
        self.model_aliases = dict(model_aliases or {})
        self.model_routing_plans = dict(model_routing_plans or {})
        self.routing_mode = ModelRoutingMode(routing_mode)
        self._validate_model_aliases()
        self._validate_model_routing_plans()
        self._turn_model_pins: dict[str, TurnModelPin] = {}
        self._task_model_routing_plans: dict[str, ModelRoutingPlan] = {}
        self._task_last_model_pins: dict[str, TurnModelPin] = {}
        self._economy_route_enabled: dict[str, bool] = {}
        self._model_routing_lock = threading.RLock()
        self._fallback_config = fallback_providers
        self.quota = quota
        if self.quota is None and quota_policy is not None:
            self.quota = InMemoryTenantQuota(quota_policy)
        self.dependency_mode = GatewayDependencyMode(dependency_mode)
        self.enterprise_mode = bool(enterprise_mode)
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
        self.metrics = metrics or NullGatewayMetrics()
        self.health = health
        self.adaptive_endpoint_policy = (
            adaptive_endpoint_policy
            or AdaptiveEndpointSelectionPolicy())
        self.request_policy = request_policy
        self.stream_idle_timeout_seconds = max(
            0.0, float(stream_idle_timeout_seconds))
        self.request_timeout_seconds = (
            max(0.0, float(request_timeout_seconds))
            if request_timeout_seconds is not None else None
        )
        self.max_total_attempts = max(1, int(max_total_attempts))
        self.max_attempts_per_target = (
            max(1, int(max_attempts_per_target))
            if max_attempts_per_target is not None else None
        )
        self.retry_base_delay_seconds = max(
            0.0, float(retry_base_delay_seconds))
        self.retry_max_delay_seconds = max(
            self.retry_base_delay_seconds,
            float(retry_max_delay_seconds),
        )
        self.max_retry_after_seconds = max(
            0.0, float(max_retry_after_seconds))
        self.sse_parse_limits = sse_parse_limits or SSEParseLimits()
        self.content_retention_policy = (
            content_retention_policy or ContentRetentionPolicy())
        self._clock = clock or time.time
        self.last_execution_audit_error = ""
        self._sleep = sleep or asyncio.sleep
        self.context = context or GatewayContext(
            request_id=f"llm-{uuid.uuid4().hex}",
            budget=TaskBudget(),
        )
        self._prepared_fallbacks: dict[
            str, dict[str, PreparedLLMRequest]] = {}
        self._prepared_sources: dict[
            str,
            tuple[
                tuple[Message, ...],
                Optional[tuple[ToolSpec, ...]],
                Optional[EvidenceChannel],
            ],
        ] = {}
        self._prepared_model_routes: dict[
            str, ModelRouteDecision] = {}
        self.last_model_route: ModelRouteDecision | None = None
        self._model_route_callback: (
            Callable[[ModelRouteDecision], None] | None
        ) = None

    @property
    def name(self) -> str:
        return self._primary.name

    @property
    def model(self) -> str:
        return self._primary.model

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._primary.capabilities

    @property
    def provider_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.providers))

    @property
    def api_keys(self) -> tuple[str, ...]:
        values = {
            str(getattr(provider, "api_key", "") or "")
            for provider in self.providers.values()
        }
        return tuple(sorted(value for value in values if value))

    @property
    def _primary(self) -> LLMProvider:
        return self.providers[self.default_provider]

    def set_context(self, context: GatewayContext) -> None:
        self.context = context

    def set_model_route_callback(
        self,
        callback: Callable[[ModelRouteDecision], None] | None,
    ) -> None:
        self._model_route_callback = callback

    def _publish_model_route(
        self,
        route: ModelRouteDecision,
    ) -> None:
        self.last_model_route = route
        if self._model_route_callback is not None:
            self._model_route_callback(route)

    def route(self, request: LLMGatewayRequest) -> LLMGatewayRoute:
        request = replace(
            request,
            context=self._resolve_context_principal(request.context),
        )
        request, turn_pin = self._apply_model_routing_plan(request)
        signal_at = self._now()
        alias = (
            self.model_aliases.get(request.model)
            if request.model and not request.provider else None
        )
        targets, rejections, logical_model, logical_version = (
            self._model_route_targets(request, alias)
        )
        candidates = tuple(
            self._model_route_candidate(target)
            for target in targets
            if target.enabled and target.provider in self.providers
        )
        quality_floor = requested_quality_floor(request)
        if alias is not None:
            quality_floor = max(
                quality_floor, alias.minimum_quality_score)
        if not candidates:
            provider_name = (
                targets[0].provider if targets else request.provider)
            model_route = ModelRouteDecision(
                requested_model=request.model,
                logical_model=logical_model,
                logical_version=logical_version,
                candidates=candidates,
                rejected_candidates=tuple(rejections),
                quality_floor=quality_floor,
                selection_reason="no_model_candidate",
                signal_at=signal_at,
                alias_applied=alias is not None,
            )
            model_route = self._annotate_turn_route(model_route, turn_pin)
            self._publish_model_route(model_route)
            decision = GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=False,
                reason="没有可用的逻辑模型候选",
                route=f"model:{logical_model}@{logical_version}",
            )
            self._audit(
                request.context,
                "llm.route",
                decision,
                {"model_route": model_route.to_dict()},
            )
            return LLMGatewayRoute(
                provider_name=provider_name,
                model="",
                decision=decision,
                model_route=model_route,
            )

        candidate_by_provider = {
            item.provider: item for item in candidates
        }
        initial = candidates[0]
        initial_route = LLMGatewayRoute(
            provider_name=initial.provider,
            model=initial.model,
            fallback_providers=tuple(
                item.provider for item in candidates[1:]),
            model_route=ModelRouteDecision(
                requested_model=request.model,
                logical_model=logical_model,
                logical_version=logical_version,
                candidates=candidates,
                rejected_candidates=tuple(rejections),
                quality_floor=quality_floor,
                selection_reason="pending_capability_quality_gate",
                signal_at=signal_at,
                alias_applied=alias is not None,
            ),
        )
        eligible = self._eligible_candidates(initial_route, request)
        eligible_set = set(eligible)
        gate_rejections = tuple(
            ModelRouteRejection(
                provider=item.provider,
                model=item.model,
                reason=(
                    "did_not_pass_capability_health_or_quality_gate"),
            )
            for item in candidates
            if item.provider not in eligible_set
        )
        all_rejections = (*rejections, *gate_rejections)
        ordered = tuple(
            candidate_by_provider[name]
            for name in eligible
            if name in candidate_by_provider
        )
        if not ordered:
            model_route = ModelRouteDecision(
                requested_model=request.model,
                logical_model=logical_model,
                logical_version=logical_version,
                rejected_candidates=all_rejections,
                quality_floor=quality_floor,
                selection_reason=(
                    "rejected_by_capability_health_or_quality"),
                signal_at=signal_at,
                alias_applied=alias is not None,
            )
            model_route = self._annotate_turn_route(model_route, turn_pin)
            self._publish_model_route(model_route)
            decision = GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=False,
                reason="没有满足 capability、健康或质量门槛的模型候选",
                route=f"model:{logical_model}@{logical_version}",
            )
            self._audit(
                request.context,
                "llm.route",
                decision,
                {"model_route": model_route.to_dict()},
            )
            return LLMGatewayRoute(
                provider_name=initial.provider,
                model=initial.model,
                decision=decision,
                model_route=model_route,
            )

        selected = ordered[0]
        selection_reason = (
            "static_alias_then_capability_quality_cost_history"
            if alias is not None
            else "static_provider_then_capability_quality_cost_history"
        )
        model_route = ModelRouteDecision(
            requested_model=request.model,
            logical_model=logical_model,
            logical_version=logical_version,
            selected_provider=selected.provider,
            selected_model=selected.model,
            selected_model_version=selected.model_version,
            candidates=ordered,
            rejected_candidates=all_rejections,
            quality_floor=quality_floor,
            selection_reason=selection_reason,
            signal_at=signal_at,
            alias_applied=alias is not None,
            fallback_chain=tuple(
                item.route_id for item in ordered[1:]),
            metadata={"router": "static_model_alias"},
        )
        model_route = self._annotate_turn_route(model_route, turn_pin)
        self._publish_model_route(model_route)
        fallbacks = tuple(
            item.provider for item in ordered[1:])
        decision = GatewayDecision(
            layer=GatewayLayer.LLM,
            allowed=True,
            route=(
                f"{selected.provider}/{selected.model_version}"
                if selected.model_version else
                f"{selected.provider}/{selected.model}"
            ),
            metadata={
                "provider": selected.provider,
                "model": selected.model,
                "fallback_providers": list(fallbacks),
                "logical_model": logical_model,
                "logical_version": logical_version,
                "selection_reason": selection_reason,
            },
        )
        self._audit(
            request.context,
            "llm.route",
            decision,
            {"model_route": model_route.to_dict()},
        )
        return LLMGatewayRoute(
            provider_name=selected.provider,
            model=selected.model,
            fallback_providers=fallbacks,
            decision=decision,
            model_route=model_route,
        )

    def record_step_outcome(self, outcome: StepRoutingOutcome) -> None:
        record = getattr(self.metrics, "record_step_outcome", None)
        if callable(record):
            record(outcome)

    def set_economy_route_enabled(
        self,
        plan_id: str,
        enabled: bool,
        *,
        task_family: str = "",
    ) -> None:
        selected = str(plan_id or "").strip()
        if selected not in self.model_routing_plans:
            raise ValueError(f"未知模型路由计划: {selected}")
        with self._model_routing_lock:
            key = (
                f"{selected}\0{str(task_family).strip()}"
                if str(task_family).strip() else selected
            )
            self._economy_route_enabled[key] = bool(enabled)

    def restore_turn_model_pin(self, pin: TurnModelPin) -> None:
        with self._model_routing_lock:
            self._turn_model_pins[pin.turn_route_key] = pin
            if pin.task_binding_key:
                self._task_last_model_pins[pin.task_binding_key] = pin
                plan = self.model_routing_plans.get(pin.plan_id)
                if plan is not None and plan.version == pin.plan_version:
                    self._task_model_routing_plans[
                        pin.task_binding_key
                    ] = plan

    def apply_route_autonomy_report(
        self,
        plan_id: str,
        report: RouteAutonomyReport,
    ) -> bool | None:
        family = str(report.task_family or "").strip()
        if not family:
            raise ValueError(
                "自动应用放权结果必须提供 task_family")
        if report.revoke:
            self.set_economy_route_enabled(
                plan_id, False, task_family=family)
            return False
        if report.promote:
            self.set_economy_route_enabled(
                plan_id, True, task_family=family)
            return True
        return None

    def _apply_model_routing_plan(
        self,
        request: LLMGatewayRequest,
    ) -> tuple[LLMGatewayRequest, TurnModelPin | None]:
        plan = self._selected_model_routing_plan(request)
        if plan is None:
            return request, None
        task_plan_key = self._task_plan_key(request.context)
        with self._model_routing_lock:
            if task_plan_key:
                pinned_plan = self._task_model_routing_plans.get(
                    task_plan_key)
                if pinned_plan is None:
                    self._task_model_routing_plans[task_plan_key] = plan
                elif pinned_plan.plan_id != plan.plan_id:
                    raise LLMGatewayDenied(
                        "Task 已固定其他模型路由计划: "
                        f"{pinned_plan.plan_id} != {plan.plan_id}")
                else:
                    plan = pinned_plan
        requested_model = request.model
        signal_payload = self._metadata_mapping(
            request, "step_routing_signals")
        signals = StepRoutingSignals.from_mapping(signal_payload)
        step_id = (
            signals.step_id
            or self._metadata_text(request, "step_id")
            or request.context.step_id
            or "step-0"
        )
        cache_epoch = (
            signals.cache_epoch
            or self._metadata_text(request, "context_cache_epoch")
            or "0"
        )
        task_family = (
            signals.task_family
            or self._metadata_text(request, "routing_task_family")
        )
        signals = replace(
            signals,
            step_id=step_id,
            cache_epoch=cache_epoch,
            task_family=task_family,
        )
        turn_key = self._turn_route_key(request.context, plan)
        requested_switch_reason = self._metadata_text(
            request, "route_switch_reason")
        economy_flag = self._metadata_optional_bool(
            request, "economy_enabled")
        if (
            economy_flag is None
            and self.routing_mode is ModelRoutingMode.SHADOW
        ):
            economy_flag = True
        elif economy_flag is None:
            economy_flag = self._economy_route_enabled.get(
                f"{plan.plan_id}\0{task_family}",
                self._economy_route_enabled.get(plan.plan_id, False),
            )
        with self._model_routing_lock:
            existing = (
                self._turn_model_pins.get(turn_key)
                if turn_key else None
            )
            if (
                existing is not None
                and existing.plan_id == plan.plan_id
                and existing.cache_epoch == cache_epoch
                and not requested_switch_reason
            ):
                active = replace(existing, step_id=step_id)
                if turn_key:
                    self._turn_model_pins[turn_key] = active
                return (
                    self._request_for_plan_model(
                        request, active.model_alias, plan),
                    active,
                )
            switch_reason = self._switch_reason(
                existing,
                requested_switch_reason,
                cache_epoch,
                has_turn=bool(turn_key),
            )
            decision = decide_step_route(
                plan, signals, economy_enabled=economy_flag)
            baseline = existing or (
                self._task_last_model_pins.get(task_plan_key)
                if task_plan_key else None
            )
            if baseline is not None and ModelRouteTier(
                decision.tier
            ) is not ModelRouteTier(baseline.tier):
                candidate = ModelRouteTier(decision.tier)
                current = ModelRouteTier(baseline.tier)
                quality_escalation = (
                    self._tier_rank(candidate) > self._tier_rank(current)
                )
                assessment = assess_route_switch_cost(
                    plan,
                    current,
                    candidate,
                    reference_cost_usd=(
                        self._metadata_float(
                            request, "expected_step_cost_usd")
                        or request.estimated_cost_usd
                    ),
                    cache_rebuild_cost_usd=(
                        self._metadata_float(
                            request,
                            "expected_cache_rebuild_cost_usd",
                        )
                        or self._historical_cache_rebuild_cost(
                            task_family)
                        or 0.0
                    ),
                    expected_rework_cost_usd=(
                        self._metadata_float(
                            request, "expected_rework_cost_usd")
                        or self._historical_rework_cost(task_family)
                        or 0.0
                    ),
                    quality_escalation=quality_escalation,
                )
                if assessment.switch_allowed is False:
                    current_profile = plan.profile(current)
                    if current_profile is None:
                        raise ValueError(
                            "路由切换回退缺少当前 tier profile")
                    decision = replace(
                        decision,
                        tier=current,
                        model_alias=current_profile.model_alias,
                        reason=(
                            f"{decision.reason}+"
                            f"{assessment.reason}"),
                        decision_id=(
                            "route-" + hashlib.sha256(
                                f"{decision.decision_id}:{current.value}"
                                .encode("utf-8")
                            ).hexdigest()[:24]
                        ),
                        metadata={
                            **dict(decision.metadata),
                            "switch_assessment": assessment.to_dict(),
                        },
                    )
                else:
                    decision = replace(
                        decision,
                        metadata={
                            **dict(decision.metadata),
                            "switch_assessment": assessment.to_dict(),
                        },
                    )
            pin = TurnModelPin(
                turn_route_key=turn_key or (
                    f"unpinned:{request.context.request_id}"),
                plan_id=plan.plan_id,
                plan_version=plan.version,
                step_id=step_id,
                tier=decision.tier,
                model_alias=decision.model_alias,
                route_decision_id=decision.decision_id,
                route_epoch_id=(
                    f"epoch-{decision.decision_id.removeprefix('route-')}"
                ),
                cache_epoch=cache_epoch,
                task_family=task_family,
                task_binding_key=task_plan_key,
                switch_reason=switch_reason,
                metadata={
                    "requested_model": requested_model,
                    "plan_purpose": plan.purpose,
                    "plan_quality_floor": plan.quality_floor,
                    "acceptance_contract": list(plan.acceptance_contract),
                    "routing_reason": decision.reason,
                    "routing_mode": self.routing_mode.value,
                    **dict(decision.metadata),
                },
            )
            if turn_key:
                self._turn_model_pins[turn_key] = pin
            if task_plan_key:
                self._task_last_model_pins[task_plan_key] = pin
            return (
                self._request_for_plan_model(
                    request, decision.model_alias, plan),
                pin,
            )

    def _request_for_plan_model(
        self,
        request: LLMGatewayRequest,
        model_alias: str,
        plan: ModelRoutingPlan,
    ) -> LLMGatewayRequest:
        metadata = dict(request.metadata)
        try:
            current_floor = float(str(
                metadata.get("minimum_quality_score") or 0.0))
        except (TypeError, ValueError):
            current_floor = 0.0
        metadata["minimum_quality_score"] = max(
            current_floor, plan.quality_floor)
        if self.routing_mode is ModelRoutingMode.SHADOW:
            return replace(request, metadata=metadata)
        return replace(
            request,
            provider="",
            model=model_alias,
            metadata=metadata,
        )

    def _selected_model_routing_plan(
        self,
        request: LLMGatewayRequest,
    ) -> ModelRoutingPlan | None:
        if self.routing_mode is ModelRoutingMode.OFF:
            return None
        plan_id = self._metadata_text(
            request, "model_routing_plan_id")
        if request.provider:
            return None
        if plan_id:
            plan = self.model_routing_plans.get(plan_id)
            if plan is None:
                raise LLMGatewayDenied(
                    f"未知模型路由计划: {plan_id}")
            if request.model and request.model != plan_id:
                return None
            return plan
        if request.model in self.model_routing_plans:
            return self.model_routing_plans[request.model]
        if not request.model and len(self.model_routing_plans) == 1:
            return next(iter(self.model_routing_plans.values()))
        return None

    def _turn_route_key(
        self,
        context: GatewayContext,
        plan: ModelRoutingPlan,
    ) -> str:
        if not context.turn_id:
            return ""
        return "\0".join((
            context.tenant_id or "local",
            context.principal_id or "local",
            context.session_id,
            context.turn_id,
            context.task_id,
            context.execution_id,
            plan.plan_id,
        ))

    def _task_plan_key(self, context: GatewayContext) -> str:
        subject = context.task_id or context.execution_id
        if not subject:
            return ""
        return "\0".join((
            context.tenant_id or "local",
            context.principal_id or "local",
            context.project_id,
            subject,
        ))

    def _switch_reason(
        self,
        existing: TurnModelPin | None,
        requested: str,
        cache_epoch: str,
        *,
        has_turn: bool,
    ) -> ModelRouteSwitchReason:
        if requested:
            return ModelRouteSwitchReason(requested)
        if existing is None:
            return (
                ModelRouteSwitchReason.NEW_TURN
                if has_turn else
                ModelRouteSwitchReason.INITIAL_SELECTION
            )
        if existing.cache_epoch != cache_epoch:
            return ModelRouteSwitchReason.CACHE_EPOCH_REFRESH
        return ModelRouteSwitchReason.QUALITY_ESCALATION

    def _annotate_turn_route(
        self,
        route: ModelRouteDecision,
        pin: TurnModelPin | None,
    ) -> ModelRouteDecision:
        if pin is None:
            return route
        shadow = self.routing_mode is ModelRoutingMode.SHADOW
        return replace(
            route,
            routing_plan_id=pin.plan_id,
            routing_plan_version=pin.plan_version,
            route_tier=ModelRouteTier(pin.tier).value,
            route_decision_id=pin.route_decision_id,
            route_epoch_id=pin.route_epoch_id,
            turn_route_key=pin.turn_route_key,
            cache_epoch=pin.cache_epoch,
            task_family=pin.task_family,
            routing_mode=self.routing_mode.value,
            switch_reason=ModelRouteSwitchReason(pin.switch_reason).value,
            step_id=pin.step_id,
            metadata={
                **dict(route.metadata),
                **dict(pin.metadata),
                "routing_mode": self.routing_mode.value,
                "recommended_model_alias": (
                    pin.model_alias if shadow else ""),
                "turn_model_pin": pin.to_dict(),
            },
        )

    def _metadata_mapping(
        self,
        request: LLMGatewayRequest,
        key: str,
    ) -> Mapping[str, object]:
        for source in (request.metadata, request.context.metadata):
            value = source.get(key)
            if isinstance(value, Mapping):
                return value
        return {}

    def _metadata_text(
        self,
        request: LLMGatewayRequest,
        key: str,
    ) -> str:
        for source in (request.metadata, request.context.metadata):
            value = str(source.get(key) or "").strip()
            if value:
                return value
        return ""

    def _metadata_optional_bool(
        self,
        request: LLMGatewayRequest,
        key: str,
    ) -> bool | None:
        for source in (request.metadata, request.context.metadata):
            if key not in source:
                continue
            value = source[key]
            if isinstance(value, str):
                return value.strip().lower() in {
                    "1", "true", "yes", "on",
                }
            return bool(value)
        return None

    def _metadata_float(
        self,
        request: LLMGatewayRequest,
        key: str,
    ) -> float | None:
        for source in (request.metadata, request.context.metadata):
            if key not in source:
                continue
            try:
                return max(0.0, float(str(source[key])))
            except (TypeError, ValueError):
                return None
        return None

    def _tier_rank(self, tier: ModelRouteTier) -> int:
        return {
            ModelRouteTier.ECONOMY: 0,
            ModelRouteTier.STANDARD: 1,
            ModelRouteTier.PREMIUM: 2,
        }[tier]

    def _historical_cache_rebuild_cost(self, task_family: str) -> float | None:
        attempts = getattr(self.metrics, "attempts", None)
        if not isinstance(attempts, list):
            return None
        values = [
            float(item.creation_overhead_usd)
            for item in attempts[-100:]
            if (
                (not task_family or item.task_family == task_family)
                and item.creation_overhead_usd > 0
            )
        ]
        return max(values) if values else None

    def _historical_rework_cost(self, task_family: str) -> float | None:
        attempts = getattr(self.metrics, "attempts", None)
        if not isinstance(attempts, list):
            return None
        values = [
            float(item.actual_cost_usd)
            for item in attempts[-100:]
            if (
                (not task_family or item.task_family == task_family)
                and (
                    item.outcome != "completed"
                    or bool(item.recovery_action)
                )
                and item.actual_cost_usd > 0
            )
        ]
        return (
            round(sum(values) / len(values), 9)
            if values else None
        )

    def _validate_model_aliases(self) -> None:
        for key, alias in self.model_aliases.items():
            if key != alias.alias:
                raise ValueError(
                    "model_aliases key 必须与 ModelAlias.alias 一致: "
                    f"{key!r} != {alias.alias!r}")
            for target in alias.targets:
                provider = self.providers.get(target.provider)
                if provider is None:
                    raise ValueError(
                        "ModelAlias 引用了未知 provider: "
                        f"{alias.alias} -> {target.provider}")
                if (
                    target.model
                    and target.model != str(getattr(
                        provider, "model", "") or "")
                ):
                    raise ValueError(
                        "ModelAlias target.model 与 Provider 实际模型不一致: "
                        f"{target.provider} {target.model!r} != "
                        f"{getattr(provider, 'model', '')!r}")

    def _validate_model_routing_plans(self) -> None:
        for key, plan in self.model_routing_plans.items():
            if key != plan.plan_id:
                raise ValueError(
                    "model_routing_plans key 必须与 plan_id 一致: "
                    f"{key!r} != {plan.plan_id!r}")
            for profile in plan.profiles:
                alias = self.model_aliases.get(profile.model_alias)
                if alias is None:
                    raise ValueError(
                        "ModelRoutingPlan 引用了未知 ModelAlias: "
                        f"{plan.plan_id}/"
                        f"{ModelRouteTier(profile.tier).value} -> "
                        f"{profile.model_alias}")
                if alias.minimum_quality_score < plan.quality_floor:
                    raise ValueError(
                        "ModelAlias 质量下限低于 ModelRoutingPlan: "
                        f"{profile.model_alias} "
                        f"{alias.minimum_quality_score} < "
                        f"{plan.quality_floor}")

    def _model_route_targets(
        self,
        request: LLMGatewayRequest,
        alias: Optional[ModelAlias],
    ) -> tuple[
        tuple[ModelRouteTarget, ...],
        tuple[ModelRouteRejection, ...],
        str,
        str,
    ]:
        if alias is not None:
            alias_rejections = tuple(
                ModelRouteRejection(
                    provider=target.provider,
                    model=target.model,
                    reason=(
                        "disabled"
                        if not target.enabled
                        else "unknown_provider"
                    ),
                )
                for target in alias.targets
                if not target.enabled
                or target.provider not in self.providers
            )
            return (
                alias.targets,
                alias_rejections,
                alias.alias,
                alias.version,
            )
        provider_name = (
            request.provider
            or self.routes.get(request.model)
            or self.routes.get("*")
            or self.default_provider
        )
        provider = self.providers.get(provider_name)
        if provider is None:
            return (
                (),
                (ModelRouteRejection(
                    provider=provider_name,
                    model=request.model,
                    reason="unknown_provider",
                ),),
                request.model or provider_name,
                "",
            )
        names = (
            provider_name,
            *(
                name for name in fallback_names(
                    self._fallback_config, provider_name)
                if name != provider_name and name in self.providers
            ),
        )
        targets: list[ModelRouteTarget] = []
        rejections: list[ModelRouteRejection] = []
        for name in names:
            candidate_provider = self.providers.get(name)
            if candidate_provider is None:
                rejections.append(ModelRouteRejection(
                    provider=name,
                    reason="unknown_provider",
                ))
                continue
            model = str(getattr(
                candidate_provider, "model", "") or "")
            targets.append(ModelRouteTarget(
                provider=name,
                model=model,
                model_version=str(getattr(
                    candidate_provider, "model_version", "") or model),
                quality_score=self._provider_quality(candidate_provider),
                weight=max(1, int(getattr(
                    candidate_provider, "route_weight", 1))),
            ))
        primary = self.providers[provider_name]
        logical_model = request.model or str(
            getattr(primary, "model", "") or "")
        logical_version = str(
            getattr(primary, "model_version", "")
            or getattr(primary, "model", "")
            or ""
        )
        return (
            tuple(targets),
            tuple(rejections),
            logical_model,
            logical_version,
        )

    def _model_route_candidate(
        self,
        target: ModelRouteTarget,
    ) -> ModelRouteCandidate:
        provider = self.providers[target.provider]
        model = target.model or str(
            getattr(provider, "model", "") or "")
        version = target.model_version or str(
            getattr(provider, "model_version", "") or model)
        return ModelRouteCandidate(
            provider=target.provider,
            model=model,
            model_version=version,
            quality_score=target.quality_score,
            weight=target.weight,
            cost_class=str(getattr(
                provider.capabilities, "cost_class", "standard")),
        )

    def _attempt_routing(
        self,
        model_route: Optional[ModelRouteDecision],
        provider_name: str,
        provider: LLMProvider,
        *,
        fallback: bool,
        retry: bool = False,
    ) -> _AttemptRouting:
        candidate = (
            next(
                (
                    item for item in model_route.candidates
                    if item.provider == provider_name
                ),
                None,
            )
            if model_route is not None else None
        )
        if candidate is None:
            model = str(getattr(provider, "model", "") or "")
            candidate = ModelRouteCandidate(
                provider=provider_name,
                model=model,
                model_version=str(
                    getattr(provider, "model_version", "") or model),
                quality_score=self._provider_quality(provider),
                weight=max(1, int(getattr(
                    provider, "route_weight", 1))),
                cost_class=str(getattr(
                    provider.capabilities, "cost_class", "standard")),
            )
        route_signal_at = (
            model_route.signal_at
            if model_route is not None and model_route.signal_at > 0
            else self._now()
        )
        health_signal = getattr(self.health, "routing_signal_at", None)
        health_signal_at = 0.0
        if callable(health_signal):
            try:
                health_signal_at = max(
                    0.0, float(health_signal(provider_name)))
            except (TypeError, ValueError):
                health_signal_at = 0.0
        endpoint = EndpointRouteDecision(
            logical_model=(
                model_route.logical_model
                if model_route is not None else candidate.model
            ),
            logical_version=(
                model_route.logical_version
                if model_route is not None else candidate.model_version
            ),
            provider=provider_name,
            model=candidate.model,
            model_version=candidate.model_version,
            endpoint_id=str(getattr(provider, "endpoint_id", "") or ""),
            selection_reason=(
                "implicit_single_endpoint_after_fallback"
                if fallback else
                "implicit_single_endpoint_retry"
                if retry else "implicit_single_endpoint"
            ),
            signal_at=health_signal_at or route_signal_at,
            signal_source=(
                "provider_health"
                if health_signal_at > 0 else "static_model_route"
            ),
            pooled=False,
            metadata={
                "adaptive_scope": "authorized_route_candidates_only",
                "adaptive_enabled": self.adaptive_endpoint_policy.enabled,
                "allowed_providers": list(
                    self.adaptive_endpoint_policy.allowed_providers),
                "may_expand_models": False,
                "may_change_data_region": False,
                "may_change_tool_scope": False,
                "may_change_budget_scope": False,
            },
        )
        return _AttemptRouting(candidate=candidate, endpoint=endpoint)

    @staticmethod
    def _provider_quality(provider: LLMProvider) -> float:
        try:
            return min(1.0, max(
                0.0, float(getattr(provider, "quality_score", 0.0))))
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _gateway_provider(provider: LLMProvider) -> LLMProvider:
        current = provider
        while isinstance(current, RetryingProvider):
            current = current.without_retries()
        return current

    @staticmethod
    def _wrapped_attempt_limit(provider: LLMProvider) -> int:
        if isinstance(provider, RetryingProvider):
            return 1 + max(0, provider.retry_policy.max_retries)
        return 1

    def _max_attempts_for(self, provider: str) -> int:
        return self._provider_attempt_limits.get(provider, 1)

    def _call_budget(self, context: GatewayContext) -> LLMCallBudget:
        if context.call_budget is not None:
            return context.call_budget
        metadata = context.metadata
        deadline = metadata.get("deadline_at")
        if deadline is None:
            timeout = metadata.get("request_timeout_seconds")
            if timeout is None:
                timeout = self.request_timeout_seconds
            if timeout is not None:
                deadline = self._now() + max(0.0, float(str(timeout)))
        attempts = metadata.get(
            "attempts_remaining", self.max_total_attempts)
        cost = metadata.get("cost_remaining_usd")
        return LLMCallBudget(
            call_id=str(
                metadata.get("call_id") or context.request_id),
            deadline_at=(
                float(str(deadline)) if deadline is not None else None),
            attempts_remaining=max(0, int(str(attempts))),
            cost_remaining_usd=(
                max(0.0, float(str(cost)))
                if cost is not None else None
            ),
            retry_permitted=bool(
                metadata.get("retry_permitted", True)),
        )

    @staticmethod
    def _estimated_cost(context: GatewayContext) -> float:
        value = context.metadata.get("estimated_cost_usd", 0.0)
        try:
            return max(0.0, float(str(value)))
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def _request_cost_estimate(
        cls,
        context: GatewayContext,
        billing: BillingEstimate | None,
    ) -> float:
        return max(
            cls._estimated_cost(context),
            billing.max_billable_cost_usd if billing is not None else 0.0,
        )

    def _budget_guarantee(self, context: GatewayContext) -> BudgetGuarantee:
        value = context.metadata.get("budget_guarantee")
        if value is not None:
            if isinstance(value, BudgetGuarantee):
                return value
            return BudgetGuarantee(str(value))
        policy = getattr(self.quota, "quota", None)
        if policy is not None:
            return BudgetGuarantee(policy.guarantee)
        return BudgetGuarantee.SOFT_BUDGET

    @staticmethod
    def _explicit_price_version(
        context: GatewayContext,
    ) -> Optional[PriceVersion]:
        value = context.metadata.get("price_version")
        return value if isinstance(value, PriceVersion) else None

    def _price_for_model(
        self,
        context: GatewayContext,
        model: str,
    ) -> Optional[PriceVersion]:
        explicit = self._explicit_price_version(context)
        if explicit is not None and (
            not model or explicit.model == model
        ):
            return explicit
        return _catalog_price_version(model)

    def _billing_estimate(
        self,
        context: GatewayContext,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
    ) -> Optional[BillingEstimate]:
        normalized_input = max(0, int(input_tokens))
        normalized_output = max(0, int(output_tokens))
        if normalized_output <= 0:
            return None
        cache_read = self._metadata_int(
            context, "cache_read_tokens")
        cache_creation = self._metadata_int(
            context, "cache_creation_tokens")
        max_tokens = (
            normalized_input
            + normalized_output
            + cache_read
            + cache_creation
        )
        raw_cost = context.metadata.get("max_billable_cost_usd")
        if raw_cost is None:
            raw_cost = context.metadata.get("estimated_cost_usd")
        price = self._price_for_model(context, model)
        derived_cost = 0.0
        if price is not None:
            derived_cost = (
                normalized_input * price.input_per_million
                + normalized_output * price.output_per_million
                + cache_read * price.input_per_million
                * price.cache_read_factor
                + cache_creation * price.input_per_million
                * price.cache_creation_factor
            ) / 1_000_000
        try:
            max_cost = max(
                derived_cost,
                max(0.0, float(str(raw_cost or 0.0))),
            )
        except (TypeError, ValueError):
            max_cost = derived_cost
        declared_tokens = self._metadata_int(
            context, "max_billable_tokens")
        max_tokens = max(max_tokens, declared_tokens)
        return BillingEstimate(
            max_billable_tokens=max_tokens,
            max_billable_cost_usd=max_cost,
            price_version=price,
            input_tokens=normalized_input,
            max_output_tokens=normalized_output,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
        )

    @staticmethod
    def _metadata_int(context: GatewayContext, key: str) -> int:
        try:
            return max(0, int(str(context.metadata.get(key, 0))))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _value_int(value: object) -> int:
        try:
            return max(0, int(str(value or 0)))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _value_float(value: object) -> float:
        try:
            return max(0.0, float(str(value or 0.0)))
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _budget_scopes(context: GatewayContext) -> tuple[BudgetScopeRef, ...]:
        scopes: list[BudgetScopeRef] = []
        organization_id = str(
            context.metadata.get("organization_id") or "").strip()
        if organization_id:
            scopes.append(BudgetScopeRef(
                BudgetScopeKind.ORGANIZATION, organization_id))
        if context.project_id:
            scopes.append(BudgetScopeRef(
                BudgetScopeKind.PROJECT, context.project_id))
        if context.task_id:
            scopes.append(BudgetScopeRef(
                BudgetScopeKind.TASK, context.task_id))
        scopes.append(BudgetScopeRef(
            BudgetScopeKind.REQUEST, context.request_id))
        return tuple(scopes)

    def _consume_attempt_budget(
        self,
        budget: LLMCallBudget,
        request: LLMGatewayRequest,
    ) -> LLMCallBudget:
        classification = self._attempt_budget_problem(budget, request)
        if classification is not None:
            raise LLMGatewayBudgetExhausted(classification)
        consumed = budget.consume_attempt()
        if (
            consumed.cost_remaining_usd is not None
            and request.estimated_cost_usd > 0
        ):
            consumed = consumed.consume_cost(request.estimated_cost_usd)
        return consumed

    def _attempt_budget_problem(
        self,
        budget: LLMCallBudget,
        request: LLMGatewayRequest,
    ) -> Optional[LLMErrorClassification]:
        if (
            budget.deadline_at is not None
            and self._now() >= budget.deadline_at
        ):
            return _budget_exhausted("LLM call deadline exhausted")
        if budget.attempts_remaining <= 0:
            return _budget_exhausted("LLM attempt budget exhausted")
        if (
            budget.cost_remaining_usd is not None
            and request.estimated_cost_usd > budget.cost_remaining_usd
        ):
            return _budget_exhausted("LLM cost budget exhausted")
        return None

    def _recovery_decision(
        self,
        classification: LLMErrorClassification,
        *,
        committed: bool,
        has_fallback: bool,
        target_retry_possible: bool,
        budget: LLMCallBudget,
        request: LLMGatewayRequest,
        target_attempt: int,
    ) -> LLMRecoveryDecision:
        if classification.requires_context_compression:
            return LLMRecoveryDecision(
                classification=classification,
                action=LLMRecoveryAction.COMPACT_CONTEXT,
                reason=(
                    "context overflow must be handled by the harness"),
            )
        if (
            committed
            or classification.terminal
            or classification.kind is LLMErrorKind.BUDGET_EXHAUSTED
            or not budget.retry_permitted
        ):
            return LLMRecoveryDecision(
                classification=classification,
                action=LLMRecoveryAction.FAIL,
                reason=(
                    "response committed"
                    if committed else classification.reason
                ),
            )
        budget_problem = self._attempt_budget_problem(budget, request)
        if (
            budget_problem is not None
            and (classification.retryable or classification.fallback_allowed)
        ):
            return LLMRecoveryDecision(
                classification=budget_problem,
                action=LLMRecoveryAction.FAIL,
                reason=budget_problem.reason,
            )
        fallback_ready = (
            has_fallback
            and classification.fallback_allowed
            and budget_problem is None
        )
        if (
            classification.retryable
            and target_retry_possible
            and budget_problem is None
        ):
            delay = min(
                self.retry_base_delay_seconds
                * (2.0 ** max(0, target_attempt - 1)),
                self.retry_max_delay_seconds,
            )
            if classification.retry_after_seconds is not None:
                delay = max(delay, classification.retry_after_seconds)
                if (
                    classification.retry_after_seconds
                    > self.max_retry_after_seconds
                ):
                    if fallback_ready:
                        return LLMRecoveryDecision(
                            classification=classification,
                            action=LLMRecoveryAction.FALLBACK_TARGET,
                            reason="retry-after exceeds configured maximum",
                        )
                    return LLMRecoveryDecision(
                        classification=classification,
                        action=LLMRecoveryAction.FAIL,
                        reason="retry-after exceeds configured maximum",
                    )
            if (
                budget.deadline_at is not None
                and self._now() + delay >= budget.deadline_at
            ):
                if fallback_ready:
                    return LLMRecoveryDecision(
                        classification=classification,
                        action=LLMRecoveryAction.FALLBACK_TARGET,
                        reason="retry delay exceeds call deadline",
                    )
                return LLMRecoveryDecision(
                    classification=classification,
                    action=LLMRecoveryAction.FAIL,
                    reason="retry delay exceeds call deadline",
                )
            return LLMRecoveryDecision(
                classification=classification,
                action=LLMRecoveryAction.RETRY_SAME_TARGET,
                delay_seconds=delay,
                reason="transient error before response commit",
            )
        if fallback_ready:
            return LLMRecoveryDecision(
                classification=classification,
                action=LLMRecoveryAction.FALLBACK_TARGET,
                reason="target recovery unavailable; trying compatible model",
            )
        return LLMRecoveryDecision(
            classification=classification,
            action=LLMRecoveryAction.FAIL,
            reason="no compatible recovery path within call budget",
        )

    def _record_recovery(
        self,
        *,
        kind: GatewayRecoveryEventKind,
        context: GatewayContext,
        attempt_id: str,
        provider: str,
        model: str,
        classification: LLMErrorClassification,
        decision: LLMRecoveryDecision,
        committed: bool,
        budget: LLMCallBudget,
    ) -> None:
        event = GatewayRecoveryEvent(
            kind=kind,
            call_id=budget.call_id,
            attempt_id=attempt_id,
            provider=provider,
            model=model,
            occurred_at=self._now(),
            error_kind=classification.kind,
            action=decision.action,
            committed=committed,
            execution_uncertain=self._execution_uncertain(
                classification, committed=committed),
            attempts_remaining=budget.attempts_remaining,
            cost_remaining_usd=budget.cost_remaining_usd,
            deadline_at=budget.deadline_at,
            delay_seconds=decision.delay_seconds,
            reason=decision.reason,
        )
        recorder = getattr(self.metrics, "record_recovery", None)
        if callable(recorder):
            recorder(event)
        self._audit(
            context,
            f"llm.{self._enum_value(event.kind)}",
            GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=kind is not GatewayRecoveryEventKind.TERMINAL_FAILURE,
                reason=decision.reason,
                route=f"{provider}/{model}",
            ),
            event.to_dict(),
        )

    def _record_health_failure(
        self,
        *,
        context: GatewayContext,
        attempt_id: str,
        provider: str,
        model: str,
        classification: LLMErrorClassification,
        budget: LLMCallBudget,
        error: BaseException,
    ) -> None:
        if self.health is None or not (
            classification.kind in (
                LLMErrorKind.RATE_LIMITED,
                LLMErrorKind.SERVER_TRANSIENT,
                LLMErrorKind.NETWORK_UNKNOWN,
            )
        ):
            return
        was_available = self.health.is_available(provider)
        if not was_available:
            return
        self.health.record_failure(provider, error)
        if was_available and not self.health.is_available(provider):
            event = GatewayRecoveryEvent(
                kind=GatewayRecoveryEventKind.HEALTH_REMOVED,
                call_id=budget.call_id,
                attempt_id=attempt_id,
                provider=provider,
                model=model,
                occurred_at=self._now(),
                error_kind=classification.kind,
                execution_uncertain=self._execution_uncertain(
                    classification, committed=False),
                attempts_remaining=budget.attempts_remaining,
                cost_remaining_usd=budget.cost_remaining_usd,
                deadline_at=budget.deadline_at,
                reason="provider failure threshold reached",
            )
            recorder = getattr(self.metrics, "record_recovery", None)
            if callable(recorder):
                recorder(event)
            self._audit(
                context,
                "llm.health_removed",
                GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=True,
                    reason=event.reason,
                    route=f"{provider}/{model}",
                ),
                event.to_dict(),
            )

    @staticmethod
    def _execution_uncertain(
        classification: LLMErrorClassification,
        *,
        committed: bool,
    ) -> bool:
        if committed:
            return False
        return classification.kind in (
            LLMErrorKind.PROTOCOL_ERROR,
            LLMErrorKind.SERVER_TRANSIENT,
            LLMErrorKind.NETWORK_UNKNOWN,
        )

    async def _wait_for_retry(
        self,
        decision: LLMRecoveryDecision,
        budget: LLMCallBudget,
    ) -> None:
        if decision.delay_seconds <= 0:
            return
        await self._sleep(decision.delay_seconds)
        if (
            budget.deadline_at is not None
            and self._now() >= budget.deadline_at
        ):
            raise LLMGatewayBudgetExhausted(
                _budget_exhausted("LLM call deadline exhausted during retry"))

    def _now(self) -> float:
        value = self._clock()
        return float(value)

    def _empty_retention(self) -> StreamRetentionStats:
        return StreamRetentionStats(
            mode=self._enum_value(self.content_retention_policy.mode),
            content_bytes_seen=0,
            retained_content_bytes=0,
            audit_bytes_seen=0,
            retained_audit_bytes=0,
            peak_buffer_bytes=0,
            event_count=0,
        )

    def _quota_reservation(
        self,
        reservation_id: str,
    ) -> Optional[QuotaReservation]:
        lookup = getattr(self.quota, "reservation", None)
        if not reservation_id or not callable(lookup):
            return None
        value = lookup(reservation_id)
        return value if isinstance(value, QuotaReservation) else None

    def _attempt_price_version(
        self,
        reservation_id: str,
    ) -> Optional[PriceVersion]:
        reservation = self._quota_reservation(reservation_id)
        return (
            reservation.price_version
            if reservation is not None else None
        )

    def _attempt_actual_cost(
        self,
        reservation_id: str,
        usage: Mapping[str, int],
        fallback: float,
    ) -> float:
        price = self._attempt_price_version(reservation_id)
        if price is None or (
            "input_tokens" not in usage
            and "output_tokens" not in usage
        ):
            return max(0.0, float(fallback))
        return max(0.0, _cost_for_usage(price, usage))

    @staticmethod
    def _billable_tokens(usage: Mapping[str, int]) -> int:
        return sum(
            max(0, int(usage.get(name, 0) or 0))
            for name in (
                "input_tokens",
                "output_tokens",
                "cache_read",
                "cache_creation",
            )
        )

    @staticmethod
    def _cache_mode_fields(
        provider: LLMProvider,
        context: GatewayContext,
        prepared: Optional[PreparedLLMRequest] = None,
    ) -> tuple[str, str, bool]:
        negotiation = (
            getattr(prepared, "cache_negotiation", None)
            or getattr(provider, "cache_negotiation", None)
        )
        requested = str(
            getattr(negotiation, "requested_mode", "")
            or context.metadata.get("cache_requested_mode")
            or context.metadata.get("cache_mode")
            or ""
        )
        effective = str(
            getattr(prepared, "cache_mode", "")
            or getattr(negotiation, "effective_mode", "")
            or ""
        )
        fallback = bool(getattr(negotiation, "fallback", False))
        return requested, effective, fallback

    @staticmethod
    def _cache_token_economics(
        price: Optional[PriceVersion],
        usage: Mapping[str, int],
    ) -> tuple[float, float, float]:
        if price is None:
            return 0.0, 0.0, 0.0
        cache_read = max(0, int(usage.get("cache_read", 0) or 0))
        cache_creation = max(
            0, int(usage.get("cache_creation", 0) or 0))
        input_price = price.input_per_million / 1_000_000
        savings = cache_read * input_price * max(
            0.0, 1.0 - price.cache_read_factor)
        overhead = cache_creation * input_price * max(
            0.0, price.cache_creation_factor - 1.0)
        return savings, overhead, savings - overhead

    def _record_budget_event(
        self,
        *,
        kind: GatewayRecoveryEventKind,
        context: GatewayContext,
        attempt_id: str,
        provider: str,
        model: str,
        reservation: QuotaReservation,
        committed: bool,
    ) -> None:
        event = GatewayRecoveryEvent(
            kind=kind,
            call_id=(
                context.call_budget.call_id
                if context.call_budget is not None
                else context.request_id
            ),
            attempt_id=attempt_id,
            provider=provider,
            model=model,
            occurred_at=self._now(),
            committed=committed,
            execution_uncertain=reservation.unknown_hold,
            reason=(
                "unknown usage hold retained"
                if kind is GatewayRecoveryEventKind.UNKNOWN_HOLD_RETAINED
                else "actual usage exceeded authorized reservation"
            ),
            metadata={
                "reservation_id": reservation.reservation_id,
                "budget_guarantee": self._enum_value(
                    reservation.guarantee),
                "budget_guarantee_after": self._enum_value(
                    reservation.guarantee_after),
                "overage_tokens": reservation.overage_tokens,
                "overage_cost_usd": reservation.overage_cost_usd,
                "price_version": (
                    reservation.price_version.version
                    if reservation.price_version is not None else ""
                ),
            },
        )
        recorder = getattr(self.metrics, "record_recovery", None)
        if callable(recorder):
            recorder(event)
        self._audit(
            context,
            f"llm.{self._enum_value(event.kind)}",
            GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                reason=event.reason,
                route=f"{provider}/{model}",
                budget_guarantee=reservation.guarantee_after,
            ),
            event.to_dict(),
        )

    @staticmethod
    def _enum_value(value: object) -> str:
        return str(getattr(value, "value", value))

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Optional[Sequence[ToolSpec]] = None,
        *,
        evidence: Optional[EvidenceChannel] = None,
        context: Optional[GatewayContext] = None,
    ) -> AsyncIterator[LLMEvent]:
        if not messages:
            raise LLMGatewayError("LLM 请求不能没有消息")
        resolved_context = self._resolve_context_principal(
            context or self.context)
        estimated_input = _estimate_input_tokens(messages, tools)
        estimated_output = _estimated_output_tokens(resolved_context)
        requested_model = str(
            resolved_context.metadata.get("model")
            or (
                ""
                if (
                    self.model_routing_plans
                    and self.routing_mode is not ModelRoutingMode.OFF
                )
                else getattr(self._primary, "model", "")
            )
            or ""
        )
        billing = self._billing_estimate(
            resolved_context,
            model=requested_model,
            input_tokens=estimated_input,
            output_tokens=estimated_output,
        )
        base_request = LLMGatewayRequest(
            context=resolved_context,
            model=requested_model,
            provider=str(
                resolved_context.metadata.get("provider") or ""),
            estimated_input_tokens=estimated_input,
            estimated_output_tokens=estimated_output,
            call_budget=self._call_budget(resolved_context),
            estimated_cost_usd=self._request_cost_estimate(
                resolved_context, billing),
            max_billable_tokens=(
                billing.max_billable_tokens
                if billing is not None else None
            ),
            max_billable_cost_usd=(
                billing.max_billable_cost_usd
                if billing is not None else None
            ),
            budget_guarantee=self._budget_guarantee(resolved_context),
            budget_scopes=self._budget_scopes(resolved_context),
            billing_estimate=billing,
        )
        request = replace(
            base_request,
            required_capabilities=request_capabilities(
                base_request,
                messages=messages,
                tools=tools,
                evidence=evidence,
            ),
        )
        self._require_strict_dependencies(request)
        policy_allowed, policy_reason = self._policy_decision(request)
        if policy_allowed:
            record_gateway_decision(
                self.metrics,
                GatewayLayer.LLM,
                "llm.policy.allow",
                GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=True,
                    reason=policy_reason,
                ),
            )
        if not policy_allowed:
            decision = GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=False,
                reason=policy_reason,
            )
            self._audit(resolved_context, "llm.deny", decision, {})
            raise LLMGatewayDenied(policy_reason)
        route = self.route(request)
        decision = route.decision or GatewayDecision(
            layer=GatewayLayer.LLM,
            allowed=False,
            reason="gateway route 缺失 decision",
        )
        if not decision.allowed:
            raise LLMGatewayDenied(decision.reason or "LLM gateway 拒绝请求")
        reserved = self._reserve_request(resolved_context, request)
        if reserved.allowed:
            record_gateway_decision(
                self.metrics,
                GatewayLayer.LLM,
                "llm.quota.allow",
                reserved,
                provider=route.provider_name,
                model=route.model,
            )
        if not reserved.allowed:
            self._audit(
                resolved_context,
                "llm.admit",
                reserved,
                {"provider": route.provider_name, "model": route.model},
            )
            raise LLMGatewayDenied(reserved.reason or "LLM 配额拒绝")
        started_at = self._now()
        response_headers_at = 0.0
        first_byte_at = 0.0
        first_generation_at = 0.0
        normal_finished_at = 0.0
        termination = ""
        retention = self._empty_retention()
        stream_budget_guarantee = self._enum_value(
            request.budget_guarantee)
        stream_budget_after = stream_budget_guarantee
        stream_max_billable_tokens = request.max_billable_tokens or 0
        stream_max_billable_cost = (
            request.max_billable_cost_usd or 0.0)
        stream_overage_tokens = 0
        stream_overage_cost = 0.0
        stream_unknown_hold = False
        usage: dict[str, int] = {}
        last_event_at = started_at
        first_event_at = 0.0
        first_token_at = 0.0
        max_idle_ms = 0.0
        emitted_any = False
        fallback_count = 0
        observed_provider = route.provider_name
        observed_model = route.model
        outcome = "error"
        error_type = ""
        request_reservation_id = str(
            reserved.metadata.get("reservation_id") or "")
        attempt_reservation_id = ""
        attempt_ids: list[str] = []
        attempt_index = 0
        usage_source = "missing"
        settlement_status = ""
        try:
            candidates = self._eligible_candidates(
                route,
                request,
                messages=messages,
                tools=tools,
                evidence=evidence,
            )
            if not candidates:
                raise LLMGatewayDenied(
                    "没有满足 capability/health 的 LLM provider")
            budget = request.call_budget or self._call_budget(
                resolved_context)
            candidate_index = 0
            candidate_attempts: dict[str, int] = {}
            physical_attempt = 0
            while candidate_index < len(candidates):
                provider_name = candidates[candidate_index]
                provider = self.providers.get(provider_name)
                if provider is None:
                    candidate_index += 1
                    continue
                candidate_attempt = candidate_attempts.get(
                    provider_name, 0)
                if candidate_attempt >= self._max_attempts_for(
                    provider_name
                ):
                    candidate_index += 1
                    continue
                budget = self._consume_attempt_budget(budget, request)
                candidate_attempts[provider_name] = candidate_attempt + 1
                index = physical_attempt
                attempt_index = index
                physical_attempt += 1
                attempt_id = (
                    f"{budget.call_id}:attempt:{index}:"
                    f"{uuid.uuid4().hex[:8]}")
                observed_provider = provider_name
                routing = self._attempt_routing(
                    route.model_route,
                    provider_name,
                    provider,
                    fallback=candidate_index > 0,
                    retry=candidate_attempt > 0,
                )
                observed_model = routing.candidate.model
                admitted = self._begin_attempt(
                    request_reservation_id,
                    resolved_context,
                    request,
                    attempt_id=attempt_id,
                    attempt_index=index,
                    provider=provider_name,
                    model=observed_model,
                )
                attempt_ids.append(attempt_id)
                if not admitted.allowed:
                    classification = _budget_exhausted(
                        admitted.reason or "attempt 配额拒绝")
                    self._record_attempt(GatewayAttemptMetrics(
                        correlation=resolved_context.correlation(),
                        request_reservation_id=request_reservation_id,
                        attempt_id=attempt_id,
                        attempt_index=index,
                        requested_model=request.model,
                        provider=provider_name,
                        model=observed_model,
                        adapter_version=_adapter_version(provider),
                        usage_source="missing",
                        outcome="denied",
                        started_at=self._now(),
                        finished_at=self._now(),
                        error_type="QuotaDenied",
                        settlement_status="denied",
                        logical_model=routing.endpoint.logical_model,
                        logical_version=routing.endpoint.logical_version,
                        model_version=routing.candidate.model_version,
                        endpoint_id=routing.endpoint.endpoint_id,
                        signal_at=routing.endpoint.signal_at,
                        selection_reason=routing.endpoint.selection_reason,
                        signal_source=routing.endpoint.signal_source,
                        model_selection_reason=(
                            route.model_route.selection_reason
                            if route.model_route is not None else ""
                        ),
                        routing_plan_id=(
                            route.model_route.routing_plan_id
                            if route.model_route is not None else ""),
                        routing_plan_version=(
                            route.model_route.routing_plan_version
                            if route.model_route is not None else ""),
                        route_tier=(
                            route.model_route.route_tier
                            if route.model_route is not None else ""),
                        route_decision_id=(
                            route.model_route.route_decision_id
                            if route.model_route is not None else ""),
                        route_epoch_id=(
                            route.model_route.route_epoch_id
                            if route.model_route is not None else ""),
                        turn_route_key=(
                            route.model_route.turn_route_key
                            if route.model_route is not None else ""),
                        cache_epoch=(
                            route.model_route.cache_epoch
                            if route.model_route is not None else ""),
                        task_family=(
                            route.model_route.task_family
                            if route.model_route is not None else ""),
                        routing_mode=(
                            route.model_route.routing_mode
                            if route.model_route is not None else ""),
                        switch_reason=(
                            route.model_route.switch_reason
                            if route.model_route is not None else ""),
                        step_id=(
                            route.model_route.step_id
                            if route.model_route is not None else ""),
                        call_id=budget.call_id,
                        error_kind=self._enum_value(classification.kind),
                        recovery_action=LLMRecoveryAction.FAIL.value,
                        attempts_remaining=budget.attempts_remaining,
                        cost_remaining_usd=budget.cost_remaining_usd,
                        deadline_at=budget.deadline_at,
                        budget_guarantee=(
                            self._enum_value(
                                admitted.budget_guarantee)),
                        budget_guarantee_after=(
                            self._enum_value(
                                admitted.budget_guarantee)),
                        max_billable_tokens=self._value_int(
                            admitted.metadata.get(
                                "max_billable_tokens")),
                        max_billable_cost_usd=self._value_float(
                            admitted.metadata.get(
                                "max_billable_cost_usd")),
                        price_version=str(
                            admitted.metadata.get(
                                "price_version", "") or ""),
                    ))
                    raise LLMGatewayBudgetExhausted(classification)
                attempt_reservation_id = str(
                    admitted.metadata.get("reservation_id") or "")
                attempt_budget_guarantee = (
                    self._enum_value(admitted.budget_guarantee))
                attempt_budget_after = attempt_budget_guarantee
                attempt_max_billable_tokens = self._value_int(
                    admitted.metadata.get("max_billable_tokens"))
                attempt_max_billable_cost = self._value_float(
                    admitted.metadata.get(
                        "max_billable_cost_usd"))
                attempt_price_version = str(
                    admitted.metadata.get("price_version", "") or "")
                attempt_overage_tokens = 0
                attempt_overage_cost = 0.0
                attempt_unknown_hold = False
                attempt_actual_cost_usd = 0.0
                attempt_cache_tokens: dict[str, int] = {}
                (
                    attempt_cache_requested_mode,
                    attempt_cache_effective_mode,
                    attempt_cache_fallback,
                ) = self._cache_mode_fields(
                    provider, resolved_context)
                emitted = False
                attempt_started_at = self._now()
                attempt_first_event_at = 0.0
                attempt_first_token_at = 0.0
                attempt_max_idle_ms = 0.0
                attempt_usage: dict[str, int] = {}
                attempt_saw_finished = False
                attempt_outcome = "error"
                attempt_error_type = ""
                attempt_error_kind = ""
                attempt_recovery_action = ""
                attempt_execution_uncertain = False
                attempt_usage_source = "missing"
                attempt_settlement_status = ""
                attempt_input_tokens = 0
                attempt_output_tokens = 0
                attempt_response_headers_at = 0.0
                attempt_first_byte_at = 0.0
                attempt_first_generation_at = 0.0
                attempt_normal_finished_at = 0.0
                attempt_provider_request_id = ""
                attempt_upstream_http_status = 0
                attempt_termination = ""
                attempt_result_digest = ""
                attempt_retention = self._empty_retention()
                attempt_observed_retention = ContentAccumulator(
                    self.content_retention_policy)
                recovery: Optional[LLMRecoveryDecision] = None
                try:
                    stream_call = (
                        provider.stream(
                            messages, tools, evidence=evidence)
                        if supports_keyword_argument(
                            provider.stream, "evidence")
                        else provider.stream(messages, tools)
                    )
                    event_stream = _with_idle_timeout(
                        controlled_stream(
                            stream_call,
                            deadline_at=budget.deadline_at,
                            sse_limits=self.sse_parse_limits,
                            retention=self.content_retention_policy,
                        ),
                        self.stream_idle_timeout_seconds,
                        deadline_at=budget.deadline_at,
                    )
                    async for event in event_stream:
                            if isinstance(event, StreamTimingEvent):
                                if event.phase is (
                                    StreamTimingPhase.RESPONSE_HEADERS
                                ):
                                    attempt_response_headers_at = event.at
                                    attempt_provider_request_id = (
                                        event.provider_request_id)
                                    attempt_upstream_http_status = (
                                        event.http_status)
                                    if not response_headers_at:
                                        response_headers_at = event.at
                                elif event.phase is StreamTimingPhase.FIRST_BYTE:
                                    attempt_first_byte_at = event.at
                                    if not first_byte_at:
                                        first_byte_at = event.at
                                continue
                            observed_at = self._now()
                            gap_ms = max(
                                0.0,
                                (observed_at - last_event_at) * 1000.0,
                            )
                            attempt_gap_ms = max(
                                0.0,
                                (observed_at - (
                                    attempt_started_at
                                    if not attempt_first_event_at
                                    else last_event_at
                                )) * 1000.0,
                            )
                            max_idle_ms = max(max_idle_ms, gap_ms)
                            attempt_max_idle_ms = max(
                                attempt_max_idle_ms, attempt_gap_ms)
                            last_event_at = observed_at
                            if not first_event_at:
                                first_event_at = observed_at
                            if not first_token_at and _is_first_token(event):
                                first_token_at = observed_at
                            if (
                                not attempt_first_token_at
                                and _is_first_token(event)
                            ):
                                attempt_first_token_at = observed_at
                            if (
                                not attempt_first_generation_at
                                and _is_first_token(event)
                            ):
                                attempt_first_generation_at = observed_at
                                if not first_generation_at:
                                    first_generation_at = observed_at
                            if not attempt_first_event_at:
                                attempt_first_event_at = observed_at
                            if hasattr(event, "text"):
                                attempt_observed_retention.add_text(
                                    str(getattr(event, "text") or ""))
                            emitted = True
                            emitted_any = True
                            if isinstance(event, StreamFinished):
                                attempt_saw_finished = True
                                attempt_result_digest = hashlib.sha256(
                                    str(event.message.content or "").encode(
                                        "utf-8")
                                ).hexdigest()
                                attempt_normal_finished_at = self._now()
                                normal_finished_at = (
                                    attempt_normal_finished_at)
                                attempt_usage = dict(event.usage)
                                attempt_termination = self._enum_value(
                                    event.termination)
                                attempt_retention = (
                                    event.retention
                                    if (
                                        event.retention.event_count > 0
                                        or event.retention.content_bytes_seen > 0
                                        or event.retention.audit_bytes_seen > 0
                                    )
                                    else attempt_observed_retention.stats()
                                )
                                termination = attempt_termination
                                retention = attempt_retention
                            yield event
                    attempt_outcome = "completed"
                    if not attempt_normal_finished_at:
                        attempt_normal_finished_at = self._now()
                        normal_finished_at = attempt_normal_finished_at
                    if not attempt_termination:
                        attempt_termination = (
                            StreamTermination.COMPLETED.value)
                        termination = attempt_termination
                    attempt_input_tokens = int(attempt_usage.get(
                        "input_tokens",
                        request.estimated_input_tokens,
                    ))
                    attempt_output_tokens = int(
                        attempt_usage.get("output_tokens", 0))
                    attempt_usage_source = self._usage_source(
                        attempt_usage,
                        finished=attempt_saw_finished,
                        estimated=attempt_saw_finished,
                    )
                    usage_known = attempt_usage_source == "provider"
                    attempt_actual_cost = self._attempt_actual_cost(
                        attempt_reservation_id,
                        attempt_usage,
                        request.estimated_cost_usd,
                    )
                    attempt_actual_cost_usd = attempt_actual_cost
                    attempt_settlement_status = self._settle_attempt(
                        attempt_reservation_id,
                        tokens=self._billable_tokens(attempt_usage),
                        cost_usd=attempt_actual_cost,
                        usage_known=usage_known,
                        price_version=self._attempt_price_version(
                            attempt_reservation_id),
                    )
                    usage = attempt_usage
                    usage_source = attempt_usage_source
                    settlement_status = attempt_settlement_status
                    outcome = "completed"
                    attempt_finished_at = self._now()
                    if self.health is not None:
                        self.health.record_success(
                            provider_name,
                            latency_ms=(
                                attempt_finished_at - attempt_started_at
                            ) * 1000.0,
                        )
                    self._audit_after_execution(
                        resolved_context,
                        "llm.complete",
                        decision,
                        {
                            "execution_status": "succeeded",
                            "result_digest": attempt_result_digest,
                            "request_reservation_id": (
                                request_reservation_id),
                            "reservation_id": attempt_reservation_id,
                            "provider": provider_name,
                            "model": observed_model,
                            "attempt_id": attempt_id,
                            "attempt_index": index,
                            "usage_source": attempt_usage_source,
                            "fallback_index": candidate_index,
                            "duration_ms": int(
                                (attempt_finished_at - attempt_started_at)
                                * 1000),
                            "input_tokens": int(
                                attempt_input_tokens),
                            "output_tokens": int(
                                attempt_output_tokens),
                            "ttft_ms": _ttft_ms(
                                attempt_started_at,
                                attempt_first_token_at),
                            "max_stream_idle_ms": round(
                                attempt_max_idle_ms, 3),
                        },
                    )
                    return
                except (GeneratorExit, asyncio.CancelledError):
                    attempt_outcome = "cancelled"
                    attempt_error_type = "Cancelled"
                    attempt_termination = StreamTermination.CANCELLED.value
                    termination = attempt_termination
                    attempt_execution_uncertain = True
                    attempt_usage_source = "estimated"
                    attempt_input_tokens = request.estimated_input_tokens
                    attempt_output_tokens = 0
                    attempt_actual_cost_usd = request.estimated_cost_usd
                    attempt_retention = (
                        attempt_observed_retention.stats())
                    retention = attempt_retention
                    attempt_settlement_status = self._settle_attempt(
                        attempt_reservation_id,
                        tokens=(
                            attempt_input_tokens
                            + request.estimated_output_tokens
                        ),
                        cost_usd=request.estimated_cost_usd,
                        usage_known=False,
                        price_version=self._attempt_price_version(
                            attempt_reservation_id),
                    )
                    raise
                except LLMGatewayBudgetExhausted as exc:
                    classification = exc.classification
                    attempt_outcome = "error"
                    attempt_error_type = type(exc).__name__
                    attempt_error_kind = self._enum_value(
                        classification.kind)
                    attempt_recovery_action = self._enum_value(
                        LLMRecoveryAction.FAIL)
                    attempt_execution_uncertain = False
                    recovery = LLMRecoveryDecision(
                        classification=classification,
                        action=LLMRecoveryAction.FAIL,
                        reason=classification.reason,
                    )
                    raise
                except Exception as exc:
                    classification = _classify_llm_error(
                        exc, committed=emitted)
                    if isinstance(exc, StreamIdleTimeout):
                        attempt_termination = (
                            StreamTermination.IDLE_TIMEOUT.value)
                    elif isinstance(exc, StreamDeadlineExceeded):
                        attempt_termination = (
                            StreamTermination.DEADLINE_EXCEEDED.value)
                    elif isinstance(exc, LLMStreamTruncatedError):
                        attempt_termination = (
                            StreamTermination
                            .TRANSPORT_EOF_WITHOUT_TERMINAL.value)
                    attempt_retention = (
                        attempt_observed_retention.stats())
                    retention = attempt_retention
                    termination = attempt_termination
                    attempt_error_kind = self._enum_value(
                        classification.kind)
                    attempt_outcome = "error"
                    attempt_error_type = type(exc).__name__
                    attempt_input_tokens = int(attempt_usage.get(
                        "input_tokens", 0))
                    attempt_output_tokens = int(
                        attempt_usage.get("output_tokens", 0))
                    attempt_usage_source = self._usage_source(
                        attempt_usage,
                        finished=attempt_saw_finished,
                        estimated=False,
                    )
                    attempt_settlement_status = self._settle_attempt(
                        attempt_reservation_id,
                        tokens=(
                            self._billable_tokens(attempt_usage)
                            if emitted else 0
                        ),
                        cost_usd=self._attempt_actual_cost(
                            attempt_reservation_id,
                            attempt_usage,
                            (
                                request.estimated_cost_usd
                                if emitted else 0.0
                            ),
                        ),
                        usage_known=False,
                        price_version=self._attempt_price_version(
                            attempt_reservation_id),
                    )
                    usage = attempt_usage
                    usage_source = attempt_usage_source
                    settlement_status = attempt_settlement_status
                    self._record_health_failure(
                        context=resolved_context,
                        attempt_id=attempt_id,
                        provider=provider_name,
                        model=observed_model,
                        classification=classification,
                        budget=budget,
                        error=exc,
                    )
                    recovery = self._recovery_decision(
                        classification,
                        committed=emitted,
                        has_fallback=(
                            candidate_index + 1 < len(candidates)),
                        target_retry_possible=(
                            candidate_attempts[provider_name]
                            < self._max_attempts_for(provider_name)
                            and (
                                self.health is None
                                or self.health.is_available(provider_name)
                            )
                        ),
                        budget=budget,
                        request=request,
                        target_attempt=candidate_attempts[provider_name],
                    )
                    if (
                        recovery.classification.kind
                        is not classification.kind
                    ):
                        attempt_error_kind = self._enum_value(
                            recovery.classification.kind)
                    attempt_recovery_action = self._enum_value(
                        recovery.action)
                    attempt_execution_uncertain = (
                        self._execution_uncertain(
                            classification, committed=emitted))
                    if recovery.action in (
                        LLMRecoveryAction.FAIL,
                        LLMRecoveryAction.COMPACT_CONTEXT,
                    ):
                        outcome = "error"
                        error_type = type(exc).__name__
                        self._record_recovery(
                            kind=GatewayRecoveryEventKind.TERMINAL_FAILURE,
                            context=resolved_context,
                            attempt_id=attempt_id,
                            provider=provider_name,
                            model=observed_model,
                            classification=recovery.classification,
                            decision=recovery,
                            committed=emitted,
                            budget=budget,
                        )
                        self._audit_after_execution(
                            resolved_context,
                            "llm.error",
                            decision,
                            {
                                "execution_status": (
                                    "unknown"
                                    if attempt_execution_uncertain
                                    else "failed"
                                ),
                                "result_digest": attempt_result_digest,
                                "request_reservation_id": (
                                    request_reservation_id),
                                "reservation_id": (
                                    attempt_reservation_id),
                                "provider": provider_name,
                                "model": observed_model,
                                "attempt_id": attempt_id,
                                "error_type": type(exc).__name__,
                                "error_kind": self._enum_value(
                                    recovery.classification.kind),
                                "emitted_before_error": emitted,
                                "execution_uncertain": (
                                    attempt_execution_uncertain),
                            },
                        )
                        if (
                            recovery.classification.kind
                            is LLMErrorKind.BUDGET_EXHAUSTED
                        ):
                            attempt_error_type = (
                                "LLMGatewayBudgetExhausted")
                            raise LLMGatewayBudgetExhausted(
                                recovery.classification) from exc
                        if recovery.classification.kind is (
                            LLMErrorKind.CONTEXT_LENGTH
                        ):
                            raise LLMGatewayContextLengthError(
                                recovery.classification) from exc
                        raise
                finally:
                    attempt_finished_at = self._now()
                    settled_reservation = self._quota_reservation(
                        attempt_reservation_id)
                    if settled_reservation is not None:
                        attempt_budget_after = (
                            self._enum_value(
                                settled_reservation.guarantee_after))
                        attempt_overage_tokens = (
                            settled_reservation.overage_tokens)
                        attempt_overage_cost = (
                            settled_reservation.overage_cost_usd)
                        attempt_unknown_hold = (
                            settled_reservation.unknown_hold)
                        if settled_reservation.price_version is not None:
                            attempt_price_version = (
                                settled_reservation.price_version.version)
                        if (
                            attempt_overage_tokens > 0
                            or attempt_overage_cost > 0
                        ):
                            self._record_budget_event(
                                kind=(
                                    GatewayRecoveryEventKind
                                    .BUDGET_OVERAGE),
                                context=resolved_context,
                                attempt_id=attempt_id,
                                provider=provider_name,
                                model=observed_model,
                                reservation=settled_reservation,
                                committed=emitted,
                            )
                        elif attempt_unknown_hold:
                            self._record_budget_event(
                                kind=(
                                    GatewayRecoveryEventKind
                                    .UNKNOWN_HOLD_RETAINED),
                                context=resolved_context,
                                attempt_id=attempt_id,
                                provider=provider_name,
                                model=observed_model,
                                reservation=settled_reservation,
                                committed=emitted,
                            )
                    if settled_reservation is not None:
                        attempt_actual_cost_usd = (
                            settled_reservation.actual_cost_usd)
                    attempt_cache_tokens = dict(attempt_usage)
                    cache_price = (
                        settled_reservation.price_version
                        if settled_reservation is not None else None
                    )
                    if cache_price is None:
                        cache_price = _catalog_price_version(observed_model)
                    (
                        cache_savings,
                        cache_overhead,
                        cache_net_savings,
                    ) = self._cache_token_economics(
                        cache_price, attempt_cache_tokens)
                    if (
                        not attempt_cache_effective_mode
                        and (
                            int(attempt_cache_tokens.get(
                                "cache_read", 0) or 0)
                            or int(attempt_cache_tokens.get(
                                "cache_creation", 0) or 0)
                        )
                    ):
                        attempt_cache_effective_mode = "reported"
                    self._record_attempt(GatewayAttemptMetrics(
                        correlation=resolved_context.correlation(),
                        request_reservation_id=request_reservation_id,
                        attempt_id=attempt_id,
                        attempt_index=index,
                        requested_model=request.model,
                        provider=provider_name,
                        model=observed_model,
                        adapter_version=_adapter_version(provider),
                        usage_source=attempt_usage_source,
                        outcome=attempt_outcome,
                        started_at=attempt_started_at,
                        first_event_at=attempt_first_event_at,
                        first_token_at=attempt_first_token_at,
                        finished_at=attempt_finished_at,
                        ttft_ms=_ttft_ms(
                            attempt_started_at, attempt_first_token_at),
                        max_stream_idle_ms=attempt_max_idle_ms,
                        total_duration_ms=(
                            attempt_finished_at - attempt_started_at
                        ) * 1000.0,
                        input_tokens=attempt_input_tokens,
                        output_tokens=attempt_output_tokens,
                        emitted=emitted,
                        error_type=attempt_error_type,
                        attempt_reservation_id=attempt_reservation_id,
                        settlement_status=attempt_settlement_status,
                        logical_model=routing.endpoint.logical_model,
                        logical_version=routing.endpoint.logical_version,
                        model_version=routing.candidate.model_version,
                        endpoint_id=routing.endpoint.endpoint_id,
                        signal_at=routing.endpoint.signal_at,
                        selection_reason=routing.endpoint.selection_reason,
                        signal_source=routing.endpoint.signal_source,
                        model_selection_reason=(
                            route.model_route.selection_reason
                            if route.model_route is not None else ""
                        ),
                        routing_plan_id=(
                            route.model_route.routing_plan_id
                            if route.model_route is not None else ""),
                        routing_plan_version=(
                            route.model_route.routing_plan_version
                            if route.model_route is not None else ""),
                        route_tier=(
                            route.model_route.route_tier
                            if route.model_route is not None else ""),
                        route_decision_id=(
                            route.model_route.route_decision_id
                            if route.model_route is not None else ""),
                        route_epoch_id=(
                            route.model_route.route_epoch_id
                            if route.model_route is not None else ""),
                        turn_route_key=(
                            route.model_route.turn_route_key
                            if route.model_route is not None else ""),
                        cache_epoch=(
                            route.model_route.cache_epoch
                            if route.model_route is not None else ""),
                        task_family=(
                            route.model_route.task_family
                            if route.model_route is not None else ""),
                        routing_mode=(
                            route.model_route.routing_mode
                            if route.model_route is not None else ""),
                        switch_reason=(
                            route.model_route.switch_reason
                            if route.model_route is not None else ""),
                        step_id=(
                            route.model_route.step_id
                            if route.model_route is not None else ""),
                        call_id=budget.call_id,
                        error_kind=attempt_error_kind,
                        recovery_action=attempt_recovery_action,
                        committed=emitted,
                        execution_uncertain=(
                            attempt_execution_uncertain),
                        attempts_remaining=budget.attempts_remaining,
                        cost_remaining_usd=budget.cost_remaining_usd,
                        deadline_at=budget.deadline_at,
                        request_started_at=started_at,
                        response_headers_at=attempt_response_headers_at,
                        first_byte_at=attempt_first_byte_at,
                        first_generation_at=(
                            attempt_first_generation_at),
                        normal_finished_at=(
                            attempt_normal_finished_at),
                        termination=attempt_termination,
                        retention_mode=attempt_retention.mode,
                        content_bytes_seen=(
                            attempt_retention.content_bytes_seen),
                        retained_content_bytes=(
                            attempt_retention.retained_content_bytes),
                        audit_bytes_seen=(
                            attempt_retention.audit_bytes_seen),
                        retained_audit_bytes=(
                            attempt_retention.retained_audit_bytes),
                        peak_buffer_bytes=(
                            attempt_retention.peak_buffer_bytes),
                        content_truncated=(
                            attempt_retention.content_truncated),
                        audit_truncated=(
                            attempt_retention.audit_truncated),
                        budget_guarantee=attempt_budget_guarantee,
                        budget_guarantee_after=attempt_budget_after,
                        max_billable_tokens=(
                            attempt_max_billable_tokens),
                        max_billable_cost_usd=(
                            attempt_max_billable_cost),
                        overage_tokens=attempt_overage_tokens,
                        overage_cost_usd=attempt_overage_cost,
                        unknown_hold=attempt_unknown_hold,
                        price_version=attempt_price_version,
                        provider_request_id=attempt_provider_request_id,
                        upstream_http_status=attempt_upstream_http_status,
                        actual_cost_usd=attempt_actual_cost_usd,
                        cache_read_tokens=int(
                            attempt_cache_tokens.get(
                                "cache_read", 0) or 0),
                        cache_creation_tokens=int(
                            attempt_cache_tokens.get(
                                "cache_creation", 0) or 0),
                        cache_requested_mode=(
                            attempt_cache_requested_mode),
                        cache_effective_mode=(
                            attempt_cache_effective_mode),
                        cache_fallback=attempt_cache_fallback,
                        token_savings_usd=cache_savings,
                        creation_overhead_usd=cache_overhead,
                        net_token_savings_usd=cache_net_savings,
                    ))
                if recovery is None or recovery.action is (
                    LLMRecoveryAction.FAIL
                ):
                    raise LLMGatewayError(
                        "LLM attempt ended without a recovery decision")
                self._record_recovery(
                    kind=(
                        GatewayRecoveryEventKind.RETRY_SCHEDULED
                        if recovery.action is (
                            LLMRecoveryAction.RETRY_SAME_TARGET)
                        else GatewayRecoveryEventKind.FALLBACK_SELECTED
                    ),
                    context=resolved_context,
                    attempt_id=attempt_id,
                    provider=provider_name,
                    model=observed_model,
                    classification=recovery.classification,
                    decision=recovery,
                    committed=emitted,
                    budget=budget,
                )
                if recovery.action is LLMRecoveryAction.RETRY_SAME_TARGET:
                    await self._wait_for_retry(recovery, budget)
                    continue
                fallback_count += 1
                candidate_index += 1
            raise LLMGatewayError(
                "LLM attempt or candidate budget exhausted")
        except LLMGatewayBudgetExhausted as exc:
            outcome = "error"
            error_type = type(exc).__name__
            raise
        finally:
            finished_at = self._now()
            input_tokens = int(
                usage.get("input_tokens", 0)
            )
            output_tokens = int(usage.get("output_tokens", 0))
            if usage_source != "provider" and input_tokens == 0:
                input_tokens = max(
                    input_tokens, request.estimated_input_tokens)
            self._settle_request(
                resolved_context,
                request,
                request_reservation_id,
                tokens=self._billable_tokens(usage),
                usage=usage,
                usage_known=(
                    outcome == "completed"
                    and usage_source == "provider"
                ),
            )
            request_reservation = self._quota_reservation(
                request_reservation_id)
            if request_reservation is not None:
                stream_budget_after = (
                    self._enum_value(
                        request_reservation.guarantee_after))
                stream_overage_tokens = request_reservation.overage_tokens
                stream_overage_cost = request_reservation.overage_cost_usd
                stream_unknown_hold = request_reservation.unknown_hold
            self.metrics.record_stream(GatewayStreamMetrics(
                correlation=resolved_context.correlation(
                    agent_id=resolved_context.agent_id or "",
                ),
                provider=observed_provider,
                model=observed_model,
                outcome=outcome,
                started_at=started_at,
                first_event_at=first_event_at,
                first_token_at=first_token_at,
                finished_at=finished_at,
                ttft_ms=_ttft_ms(started_at, first_token_at),
                max_stream_idle_ms=max_idle_ms,
                total_duration_ms=(finished_at - started_at) * 1000.0,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                fallback_count=fallback_count,
                emitted_before_error=(
                    outcome == "error" and emitted_any),
                error_type=error_type,
                reservation_id=attempt_reservation_id,
                request_reservation_id=request_reservation_id,
                attempt_ids=tuple(attempt_ids),
                request_started_at=started_at,
                response_headers_at=response_headers_at,
                first_byte_at=first_byte_at,
                first_generation_at=first_generation_at,
                normal_finished_at=normal_finished_at,
                termination=termination,
                retention_mode=retention.mode,
                content_bytes_seen=retention.content_bytes_seen,
                retained_content_bytes=retention.retained_content_bytes,
                peak_buffer_bytes=retention.peak_buffer_bytes,
                content_truncated=retention.content_truncated,
                budget_guarantee=stream_budget_guarantee,
                budget_guarantee_after=stream_budget_after,
                max_billable_tokens=stream_max_billable_tokens,
                max_billable_cost_usd=stream_max_billable_cost,
                overage_tokens=stream_overage_tokens,
                overage_cost_usd=stream_overage_cost,
                unknown_hold=stream_unknown_hold,
            ))

    def prepare_request(
        self,
        messages: Sequence[Message],
        tools: Optional[Sequence[ToolSpec]] = None,
        *,
        evidence: Optional[EvidenceChannel] = None,
        context: Optional[GatewayContext] = None,
    ) -> PreparedLLMRequest:
        resolved_context = context or self.context
        estimated_input = _estimate_input_tokens(messages, tools)
        estimated_output = _estimated_output_tokens(resolved_context)
        requested_model = str(
            resolved_context.metadata.get("model") or "")
        billing = self._billing_estimate(
            resolved_context,
            model=requested_model,
            input_tokens=estimated_input,
            output_tokens=estimated_output,
        )
        base_request = LLMGatewayRequest(
            context=resolved_context,
            model=requested_model,
            provider=str(
                resolved_context.metadata.get("provider") or ""),
            estimated_input_tokens=estimated_input,
            estimated_output_tokens=estimated_output,
            call_budget=self._call_budget(resolved_context),
            estimated_cost_usd=self._request_cost_estimate(
                resolved_context, billing),
            max_billable_tokens=(
                billing.max_billable_tokens
                if billing is not None else None
            ),
            max_billable_cost_usd=(
                billing.max_billable_cost_usd
                if billing is not None else None
            ),
            budget_guarantee=self._budget_guarantee(resolved_context),
            budget_scopes=self._budget_scopes(resolved_context),
            billing_estimate=billing,
        )
        gateway_request = replace(
            base_request,
            required_capabilities=request_capabilities(
                base_request,
                messages=messages,
                tools=tools,
                evidence=evidence,
            ),
        )
        self._require_strict_dependencies(gateway_request)
        policy_allowed, policy_reason = self._policy_decision(gateway_request)
        if not policy_allowed:
            raise LLMGatewayDenied(policy_reason)
        route = self.route(gateway_request)
        decision = route.decision
        if decision is None or not decision.allowed:
            raise LLMGatewayDenied(
                decision.reason if decision is not None else "LLM 路由失败")
        prepared_by_provider: dict[str, PreparedLLMRequest] = {}
        candidates = self._eligible_candidates(
            route,
            gateway_request,
            messages=messages,
            tools=tools,
            evidence=evidence,
        )
        if not candidates:
            raise LLMGatewayDenied(
                "没有满足 capability/health 的 LLM provider")
        for provider_name in candidates:
            provider = self.providers.get(provider_name)
            if provider is None:
                continue
            try:
                prepared = prepare_provider(
                    provider, messages, tools, evidence)
            except (LLMGatewayError, ValueError):
                continue
            prepared_by_provider[provider_name] = prepared
        if not prepared_by_provider:
            raise LLMGatewayError(
                f"provider 不支持 prepare_request: {route.provider_name}")
        primary = next(iter(prepared_by_provider.values()))
        self._prepared_fallbacks[primary.payload_digest] = (
            prepared_by_provider)
        self._prepared_sources[primary.payload_digest] = (
            tuple(messages),
            tuple(tools) if tools else None,
            evidence,
        )
        if route.model_route is not None:
            self._prepared_model_routes[primary.payload_digest] = (
                route.model_route)
        return primary

    async def stream_prepared(
        self,
        prepared: PreparedLLMRequest,
    ) -> AsyncIterator[LLMEvent]:
        context = self._resolve_context_principal(self.context)
        source_messages, source_tools, source_evidence = (
            self._prepared_sources.get(
                prepared.payload_digest,
                ((), None, None),
            )
        )
        model_route = self._prepared_model_routes.get(
            prepared.payload_digest)
        billing = self._billing_estimate(
            context,
            model=prepared.model,
            input_tokens=prepared.request_body_tokens,
            output_tokens=prepared.output_limit_tokens,
        )
        base_request = LLMGatewayRequest(
            context=context,
            provider=prepared.provider,
            model=(
                model_route.logical_model
                if model_route is not None
                else prepared.model
            ),
            estimated_input_tokens=prepared.request_body_tokens,
            estimated_output_tokens=prepared.output_limit_tokens,
            call_budget=self._call_budget(context),
            estimated_cost_usd=self._request_cost_estimate(
                context, billing),
            max_billable_tokens=(
                billing.max_billable_tokens
                if billing is not None else None
            ),
            max_billable_cost_usd=(
                billing.max_billable_cost_usd
                if billing is not None else None
            ),
            budget_guarantee=self._budget_guarantee(context),
            budget_scopes=self._budget_scopes(context),
            billing_estimate=billing,
        )
        reserve_request = replace(
            base_request,
            required_capabilities=request_capabilities(
                base_request,
                messages=source_messages,
                tools=source_tools,
                evidence=source_evidence,
            ),
        )
        self._require_strict_dependencies(reserve_request)
        policy_allowed, policy_reason = self._policy_decision(reserve_request)
        if not policy_allowed:
            raise LLMGatewayDenied(policy_reason)
        reserved = self._reserve_request(context, reserve_request)
        if not reserved.allowed:
            self._audit(
                context,
                "llm.admit",
                reserved,
                {
                    "provider": prepared.provider,
                    "model": prepared.model,
                },
            )
            raise LLMGatewayDenied(reserved.reason or "LLM 配额拒绝")
        candidates = self._prepared_fallbacks.get(
            prepared.payload_digest,
            {prepared.provider: prepared},
        )
        ordered = dict(candidates)
        ordered.setdefault(prepared.provider, prepared)
        prepared_route = LLMGatewayRoute(
            provider_name=prepared.provider,
            model=prepared.model,
            fallback_providers=tuple(
                name for name in ordered if name != prepared.provider),
            model_route=model_route,
        )
        names = tuple(
            name for name in eligible_candidates(
                prepared_route,
                reserve_request,
                providers=self.providers,
                health=self.health,
                messages=source_messages,
                tools=source_tools,
                evidence=source_evidence,
            )
            if name in ordered
        )
        if not names:
            self._settle_request(
                context,
                reserve_request,
                str(reserved.metadata.get("reservation_id") or ""),
                tokens=0,
                usage_known=False,
            )
            raise LLMGatewayDenied(
                "没有满足 capability/health 的 prepared provider")
        started_at = self._now()
        response_headers_at = 0.0
        first_byte_at = 0.0
        first_generation_at = 0.0
        normal_finished_at = 0.0
        termination = ""
        retention = self._empty_retention()
        stream_budget_guarantee = self._enum_value(
            reserve_request.budget_guarantee)
        stream_budget_after = stream_budget_guarantee
        stream_max_billable_tokens = (
            reserve_request.max_billable_tokens or 0)
        stream_max_billable_cost = (
            reserve_request.max_billable_cost_usd or 0.0)
        stream_overage_tokens = 0
        stream_overage_cost = 0.0
        stream_unknown_hold = False
        last_event_at = started_at
        first_event_at = 0.0
        first_token_at = 0.0
        max_idle_ms = 0.0
        emitted_any = False
        fallback_count = 0
        usage: dict[str, int] = {}
        observed_provider = names[0]
        observed_model = ordered[names[0]].model
        outcome = "error"
        error_type = ""
        request_reservation_id = str(
            reserved.metadata.get("reservation_id") or "")
        attempt_reservation_id = ""
        attempt_ids: list[str] = []
        usage_source = "missing"
        try:
            budget = reserve_request.call_budget or self._call_budget(context)
            candidate_index = 0
            candidate_attempts: dict[str, int] = {}
            physical_attempt = 0
            while candidate_index < len(names):
                provider_name = names[candidate_index]
                provider = self.providers.get(provider_name)
                candidate = ordered[provider_name]
                if provider is None:
                    candidate_index += 1
                    continue
                stream_prepared = getattr(
                    provider, "stream_prepared", None)
                if not callable(stream_prepared):
                    candidate_index += 1
                    continue
                candidate_attempt = candidate_attempts.get(
                    provider_name, 0)
                if candidate_attempt >= self._max_attempts_for(
                    provider_name
                ):
                    candidate_index += 1
                    continue
                budget = self._consume_attempt_budget(
                    budget, reserve_request)
                candidate_attempts[provider_name] = candidate_attempt + 1
                index = physical_attempt
                physical_attempt += 1
                attempt_id = (
                    f"{budget.call_id}:attempt:{index}:"
                    f"{uuid.uuid4().hex[:8]}")
                observed_provider = provider_name
                routing = self._attempt_routing(
                    model_route,
                    provider_name,
                    provider,
                    fallback=candidate_index > 0,
                    retry=candidate_attempt > 0,
                )
                observed_model = routing.candidate.model
                admitted = self._begin_attempt(
                    request_reservation_id,
                    context,
                    reserve_request,
                    attempt_id=attempt_id,
                    attempt_index=index,
                    provider=provider_name,
                    model=observed_model,
                )
                attempt_ids.append(attempt_id)
                if not admitted.allowed:
                    self._record_attempt(GatewayAttemptMetrics(
                        correlation=context.correlation(),
                        request_reservation_id=request_reservation_id,
                        attempt_id=attempt_id,
                        attempt_index=index,
                        requested_model=reserve_request.model,
                        provider=provider_name,
                        model=observed_model,
                        adapter_version=_adapter_version(provider),
                        usage_source="missing",
                        outcome="denied",
                        started_at=self._now(),
                        finished_at=self._now(),
                        error_type="QuotaDenied",
                        settlement_status="denied",
                        logical_model=routing.endpoint.logical_model,
                        logical_version=routing.endpoint.logical_version,
                        model_version=routing.candidate.model_version,
                        endpoint_id=routing.endpoint.endpoint_id,
                        signal_at=routing.endpoint.signal_at,
                        selection_reason=routing.endpoint.selection_reason,
                        signal_source=routing.endpoint.signal_source,
                        model_selection_reason=(
                            model_route.selection_reason
                            if model_route is not None else ""
                        ),
                        routing_plan_id=(
                            model_route.routing_plan_id
                            if model_route is not None else ""),
                        routing_plan_version=(
                            model_route.routing_plan_version
                            if model_route is not None else ""),
                        route_tier=(
                            model_route.route_tier
                            if model_route is not None else ""),
                        route_decision_id=(
                            model_route.route_decision_id
                            if model_route is not None else ""),
                        route_epoch_id=(
                            model_route.route_epoch_id
                            if model_route is not None else ""),
                        turn_route_key=(
                            model_route.turn_route_key
                            if model_route is not None else ""),
                        cache_epoch=(
                            model_route.cache_epoch
                            if model_route is not None else ""),
                        task_family=(
                            model_route.task_family
                            if model_route is not None else ""),
                        routing_mode=(
                            model_route.routing_mode
                            if model_route is not None else ""),
                        switch_reason=(
                            model_route.switch_reason
                            if model_route is not None else ""),
                        step_id=(
                            model_route.step_id
                            if model_route is not None else ""),
                        call_id=budget.call_id,
                        error_kind=LLMErrorKind.BUDGET_EXHAUSTED.value,
                        recovery_action=LLMRecoveryAction.FAIL.value,
                        attempts_remaining=budget.attempts_remaining,
                        cost_remaining_usd=budget.cost_remaining_usd,
                        deadline_at=budget.deadline_at,
                    ))
                    raise LLMGatewayBudgetExhausted(_budget_exhausted(
                        admitted.reason or "attempt 配额拒绝"))
                attempt_reservation_id = str(
                    admitted.metadata.get("reservation_id") or "")
                attempt_budget_guarantee = (
                    self._enum_value(admitted.budget_guarantee))
                attempt_budget_after = attempt_budget_guarantee
                attempt_max_billable_tokens = self._value_int(
                    admitted.metadata.get("max_billable_tokens"))
                attempt_max_billable_cost = self._value_float(
                    admitted.metadata.get(
                        "max_billable_cost_usd"))
                attempt_price_version = str(
                    admitted.metadata.get("price_version", "") or "")
                attempt_overage_tokens = 0
                attempt_overage_cost = 0.0
                attempt_unknown_hold = False
                attempt_actual_cost_usd = 0.0
                attempt_cache_tokens = {}
                (
                    attempt_cache_requested_mode,
                    attempt_cache_effective_mode,
                    attempt_cache_fallback,
                ) = self._cache_mode_fields(
                    provider, context, prepared)
                emitted = False
                attempt_started_at = self._now()
                attempt_first_event_at = 0.0
                attempt_first_token_at = 0.0
                attempt_max_idle_ms = 0.0
                attempt_usage: dict[str, int] = {}
                attempt_saw_finished = False
                attempt_outcome = "error"
                attempt_error_type = ""
                attempt_error_kind = ""
                attempt_recovery_action = ""
                attempt_execution_uncertain = False
                attempt_usage_source = "missing"
                attempt_settlement_status = ""
                attempt_input_tokens = 0
                attempt_output_tokens = 0
                attempt_response_headers_at = 0.0
                attempt_first_byte_at = 0.0
                attempt_first_generation_at = 0.0
                attempt_normal_finished_at = 0.0
                attempt_provider_request_id = ""
                attempt_upstream_http_status = 0
                attempt_termination = ""
                attempt_result_digest = ""
                attempt_retention = self._empty_retention()
                attempt_observed_retention = ContentAccumulator(
                    self.content_retention_policy)
                recovery: Optional[LLMRecoveryDecision] = None
                try:
                    event_stream = _with_idle_timeout(
                        controlled_stream(
                            stream_prepared(candidate),
                            deadline_at=budget.deadline_at,
                            sse_limits=self.sse_parse_limits,
                            retention=self.content_retention_policy,
                        ),
                        self.stream_idle_timeout_seconds,
                        deadline_at=budget.deadline_at,
                    )
                    async for event in event_stream:
                            if isinstance(event, StreamTimingEvent):
                                if event.phase is (
                                    StreamTimingPhase.RESPONSE_HEADERS
                                ):
                                    attempt_response_headers_at = event.at
                                    attempt_provider_request_id = (
                                        event.provider_request_id)
                                    attempt_upstream_http_status = (
                                        event.http_status)
                                    if not response_headers_at:
                                        response_headers_at = event.at
                                elif event.phase is StreamTimingPhase.FIRST_BYTE:
                                    attempt_first_byte_at = event.at
                                    if not first_byte_at:
                                        first_byte_at = event.at
                                continue
                            observed_at = self._now()
                            gap_ms = max(
                                0.0,
                                (observed_at - last_event_at) * 1000.0,
                            )
                            attempt_gap_ms = max(
                                0.0,
                                (observed_at - (
                                    attempt_started_at
                                    if not attempt_first_event_at
                                    else last_event_at
                                )) * 1000.0,
                            )
                            max_idle_ms = max(max_idle_ms, gap_ms)
                            attempt_max_idle_ms = max(
                                attempt_max_idle_ms, attempt_gap_ms)
                            last_event_at = observed_at
                            if not first_event_at:
                                first_event_at = observed_at
                            if not first_token_at and _is_first_token(event):
                                first_token_at = observed_at
                            if not attempt_first_event_at:
                                attempt_first_event_at = observed_at
                            if (
                                not attempt_first_token_at
                                and _is_first_token(event)
                            ):
                                attempt_first_token_at = observed_at
                            if (
                                not attempt_first_generation_at
                                and _is_first_token(event)
                            ):
                                attempt_first_generation_at = observed_at
                                if not first_generation_at:
                                    first_generation_at = observed_at
                            if hasattr(event, "text"):
                                attempt_observed_retention.add_text(
                                    str(getattr(event, "text") or ""))
                            emitted = True
                            emitted_any = True
                            if isinstance(event, StreamFinished):
                                attempt_saw_finished = True
                                attempt_result_digest = hashlib.sha256(
                                    str(event.message.content or "").encode(
                                        "utf-8")
                                ).hexdigest()
                                attempt_normal_finished_at = self._now()
                                normal_finished_at = (
                                    attempt_normal_finished_at)
                                attempt_usage = dict(event.usage)
                                attempt_termination = self._enum_value(
                                    event.termination)
                                attempt_retention = (
                                    event.retention
                                    if (
                                        event.retention.event_count > 0
                                        or event.retention.content_bytes_seen > 0
                                        or event.retention.audit_bytes_seen > 0
                                    )
                                    else attempt_observed_retention.stats()
                                )
                                termination = attempt_termination
                                retention = attempt_retention
                            yield event
                    attempt_outcome = "completed"
                    if not attempt_normal_finished_at:
                        attempt_normal_finished_at = self._now()
                        normal_finished_at = attempt_normal_finished_at
                    if not attempt_termination:
                        attempt_termination = (
                            StreamTermination.COMPLETED.value)
                        termination = attempt_termination
                    attempt_input_tokens = int(attempt_usage.get(
                        "input_tokens",
                        prepared.request_body_tokens,
                    ))
                    attempt_output_tokens = int(
                        attempt_usage.get("output_tokens", 0))
                    attempt_usage_source = self._usage_source(
                        attempt_usage,
                        finished=attempt_saw_finished,
                        estimated=attempt_saw_finished,
                    )
                    usage_known = attempt_usage_source == "provider"
                    attempt_actual_cost = self._attempt_actual_cost(
                        attempt_reservation_id,
                        attempt_usage,
                        reserve_request.estimated_cost_usd,
                    )
                    attempt_actual_cost_usd = attempt_actual_cost
                    attempt_settlement_status = self._settle_attempt(
                        attempt_reservation_id,
                        tokens=self._billable_tokens(attempt_usage),
                        cost_usd=attempt_actual_cost,
                        usage_known=usage_known,
                        price_version=self._attempt_price_version(
                            attempt_reservation_id),
                    )
                    usage = attempt_usage
                    usage_source = attempt_usage_source
                    outcome = "completed"
                    attempt_finished_at = self._now()
                    if self.health is not None:
                        self.health.record_success(
                            provider_name,
                            latency_ms=(
                                attempt_finished_at - attempt_started_at
                            ) * 1000.0,
                        )
                    self._audit_after_execution(
                        context,
                        "llm.complete",
                        reserved,
                        {
                            "execution_status": "succeeded",
                            "result_digest": attempt_result_digest,
                            "request_reservation_id": (
                                request_reservation_id),
                            "reservation_id": attempt_reservation_id,
                            "provider": provider_name,
                            "model": candidate.model,
                            "attempt_id": attempt_id,
                            "usage_source": attempt_usage_source,
                            "fallback_index": candidate_index,
                            "prepared_digest": candidate.payload_digest,
                            "input_tokens": attempt_input_tokens,
                            "output_tokens": attempt_output_tokens,
                            "ttft_ms": _ttft_ms(
                                attempt_started_at,
                                attempt_first_token_at),
                            "max_stream_idle_ms": round(
                                attempt_max_idle_ms, 3),
                        },
                    )
                    return
                except (GeneratorExit, asyncio.CancelledError):
                    attempt_outcome = "cancelled"
                    attempt_error_type = "Cancelled"
                    attempt_termination = StreamTermination.CANCELLED.value
                    termination = attempt_termination
                    attempt_execution_uncertain = True
                    attempt_usage_source = "estimated"
                    attempt_input_tokens = reserve_request.estimated_input_tokens
                    attempt_output_tokens = 0
                    attempt_actual_cost_usd = reserve_request.estimated_cost_usd
                    attempt_retention = (
                        attempt_observed_retention.stats())
                    retention = attempt_retention
                    attempt_settlement_status = self._settle_attempt(
                        attempt_reservation_id,
                        tokens=(
                            attempt_input_tokens
                            + reserve_request.estimated_output_tokens
                        ),
                        cost_usd=reserve_request.estimated_cost_usd,
                        usage_known=False,
                        price_version=self._attempt_price_version(
                            attempt_reservation_id),
                    )
                    raise
                except LLMGatewayBudgetExhausted as exc:
                    classification = exc.classification
                    attempt_outcome = "error"
                    attempt_error_type = type(exc).__name__
                    attempt_error_kind = self._enum_value(
                        classification.kind)
                    attempt_recovery_action = self._enum_value(
                        LLMRecoveryAction.FAIL)
                    recovery = LLMRecoveryDecision(
                        classification=classification,
                        action=LLMRecoveryAction.FAIL,
                        reason=classification.reason,
                    )
                    raise
                except Exception as exc:
                    classification = _classify_llm_error(
                        exc, committed=emitted)
                    if isinstance(exc, StreamIdleTimeout):
                        attempt_termination = (
                            StreamTermination.IDLE_TIMEOUT.value)
                    elif isinstance(exc, StreamDeadlineExceeded):
                        attempt_termination = (
                            StreamTermination.DEADLINE_EXCEEDED.value)
                    elif isinstance(exc, LLMStreamTruncatedError):
                        attempt_termination = (
                            StreamTermination
                            .TRANSPORT_EOF_WITHOUT_TERMINAL.value)
                    attempt_retention = (
                        attempt_observed_retention.stats())
                    retention = attempt_retention
                    termination = attempt_termination
                    attempt_error_kind = self._enum_value(
                        classification.kind)
                    attempt_outcome = "error"
                    attempt_error_type = type(exc).__name__
                    attempt_input_tokens = int(attempt_usage.get(
                        "input_tokens", 0))
                    attempt_output_tokens = int(
                        attempt_usage.get("output_tokens", 0))
                    attempt_usage_source = self._usage_source(
                        attempt_usage,
                        finished=attempt_saw_finished,
                        estimated=False,
                    )
                    attempt_settlement_status = self._settle_attempt(
                        attempt_reservation_id,
                        tokens=(
                            self._billable_tokens(attempt_usage)
                            if emitted else 0
                        ),
                        cost_usd=self._attempt_actual_cost(
                            attempt_reservation_id,
                            attempt_usage,
                            (
                                reserve_request.estimated_cost_usd
                                if emitted else 0.0
                            ),
                        ),
                        usage_known=False,
                        price_version=self._attempt_price_version(
                            attempt_reservation_id),
                    )
                    usage = attempt_usage
                    usage_source = attempt_usage_source
                    self._record_health_failure(
                        context=context,
                        attempt_id=attempt_id,
                        provider=provider_name,
                        model=observed_model,
                        classification=classification,
                        budget=budget,
                        error=exc,
                    )
                    recovery = self._recovery_decision(
                        classification,
                        committed=emitted,
                        has_fallback=(
                            candidate_index + 1 < len(names)),
                        target_retry_possible=(
                            candidate_attempts[provider_name]
                            < self._max_attempts_for(provider_name)
                            and (
                                self.health is None
                                or self.health.is_available(provider_name)
                            )
                        ),
                        budget=budget,
                        request=reserve_request,
                        target_attempt=candidate_attempts[provider_name],
                    )
                    if (
                        recovery.classification.kind
                        is not classification.kind
                    ):
                        attempt_error_kind = self._enum_value(
                            recovery.classification.kind)
                    attempt_recovery_action = self._enum_value(
                        recovery.action)
                    attempt_execution_uncertain = (
                        self._execution_uncertain(
                            classification, committed=emitted))
                    if recovery.action in (
                        LLMRecoveryAction.FAIL,
                        LLMRecoveryAction.COMPACT_CONTEXT,
                    ):
                        error_type = type(exc).__name__
                        self._record_recovery(
                            kind=GatewayRecoveryEventKind.TERMINAL_FAILURE,
                            context=context,
                            attempt_id=attempt_id,
                            provider=provider_name,
                            model=observed_model,
                            classification=recovery.classification,
                            decision=recovery,
                            committed=emitted,
                            budget=budget,
                        )
                        self._audit_after_execution(
                            context,
                            "llm.error",
                            reserved,
                            {
                                "execution_status": (
                                    "unknown"
                                    if attempt_execution_uncertain
                                    else "failed"
                                ),
                                "result_digest": attempt_result_digest,
                                "request_reservation_id": (
                                    request_reservation_id),
                                "reservation_id": (
                                    attempt_reservation_id),
                                "provider": provider_name,
                                "model": candidate.model,
                                "attempt_id": attempt_id,
                                "error_type": error_type,
                                "error_kind": self._enum_value(
                                    recovery.classification.kind),
                                "emitted_before_error": emitted,
                                "execution_uncertain": (
                                    attempt_execution_uncertain),
                                "ttft_ms": _ttft_ms(
                                    attempt_started_at,
                                    attempt_first_token_at),
                                "max_stream_idle_ms": round(
                                    attempt_max_idle_ms, 3),
                            },
                        )
                        if (
                            recovery.classification.kind
                            is LLMErrorKind.BUDGET_EXHAUSTED
                        ):
                            attempt_error_type = (
                                "LLMGatewayBudgetExhausted")
                            raise LLMGatewayBudgetExhausted(
                                recovery.classification) from exc
                        if recovery.classification.kind is (
                            LLMErrorKind.CONTEXT_LENGTH
                        ):
                            raise LLMGatewayContextLengthError(
                                recovery.classification) from exc
                        raise
                finally:
                    attempt_finished_at = self._now()
                    settled_reservation = self._quota_reservation(
                        attempt_reservation_id)
                    if settled_reservation is not None:
                        attempt_budget_after = (
                            self._enum_value(
                                settled_reservation.guarantee_after))
                        attempt_overage_tokens = (
                            settled_reservation.overage_tokens)
                        attempt_overage_cost = (
                            settled_reservation.overage_cost_usd)
                        attempt_unknown_hold = (
                            settled_reservation.unknown_hold)
                        if settled_reservation.price_version is not None:
                            attempt_price_version = (
                                settled_reservation.price_version.version)
                        if (
                            attempt_overage_tokens > 0
                            or attempt_overage_cost > 0
                        ):
                            self._record_budget_event(
                                kind=(
                                    GatewayRecoveryEventKind
                                    .BUDGET_OVERAGE),
                                context=context,
                                attempt_id=attempt_id,
                                provider=provider_name,
                                model=observed_model,
                                reservation=settled_reservation,
                                committed=emitted,
                            )
                        elif attempt_unknown_hold:
                            self._record_budget_event(
                                kind=(
                                    GatewayRecoveryEventKind
                                    .UNKNOWN_HOLD_RETAINED),
                                context=context,
                                attempt_id=attempt_id,
                                provider=provider_name,
                                model=observed_model,
                                reservation=settled_reservation,
                                committed=emitted,
                            )
                    if settled_reservation is not None:
                        attempt_actual_cost_usd = (
                            settled_reservation.actual_cost_usd)
                    attempt_cache_tokens = dict(attempt_usage)
                    cache_price = (
                        settled_reservation.price_version
                        if settled_reservation is not None else None
                    )
                    if cache_price is None:
                        cache_price = _catalog_price_version(observed_model)
                    (
                        cache_savings,
                        cache_overhead,
                        cache_net_savings,
                    ) = self._cache_token_economics(
                        cache_price, attempt_cache_tokens)
                    if (
                        not attempt_cache_effective_mode
                        and (
                            int(attempt_cache_tokens.get(
                                "cache_read", 0) or 0)
                            or int(attempt_cache_tokens.get(
                                "cache_creation", 0) or 0)
                        )
                    ):
                        attempt_cache_effective_mode = "reported"
                    self._record_attempt(GatewayAttemptMetrics(
                        correlation=context.correlation(),
                        request_reservation_id=request_reservation_id,
                        attempt_id=attempt_id,
                        attempt_index=index,
                        requested_model=reserve_request.model,
                        provider=provider_name,
                        model=observed_model,
                        adapter_version=_adapter_version(provider),
                        usage_source=attempt_usage_source,
                        outcome=attempt_outcome,
                        started_at=attempt_started_at,
                        first_event_at=attempt_first_event_at,
                        first_token_at=attempt_first_token_at,
                        finished_at=attempt_finished_at,
                        ttft_ms=_ttft_ms(
                            attempt_started_at, attempt_first_token_at),
                        max_stream_idle_ms=attempt_max_idle_ms,
                        total_duration_ms=(
                            attempt_finished_at - attempt_started_at
                        ) * 1000.0,
                        input_tokens=attempt_input_tokens,
                        output_tokens=attempt_output_tokens,
                        emitted=emitted,
                        error_type=attempt_error_type,
                        attempt_reservation_id=attempt_reservation_id,
                        settlement_status=attempt_settlement_status,
                        logical_model=routing.endpoint.logical_model,
                        logical_version=routing.endpoint.logical_version,
                        model_version=routing.candidate.model_version,
                        endpoint_id=routing.endpoint.endpoint_id,
                        signal_at=routing.endpoint.signal_at,
                        selection_reason=routing.endpoint.selection_reason,
                        signal_source=routing.endpoint.signal_source,
                        model_selection_reason=(
                            model_route.selection_reason
                            if model_route is not None else ""
                        ),
                        routing_plan_id=(
                            model_route.routing_plan_id
                            if model_route is not None else ""),
                        routing_plan_version=(
                            model_route.routing_plan_version
                            if model_route is not None else ""),
                        route_tier=(
                            model_route.route_tier
                            if model_route is not None else ""),
                        route_decision_id=(
                            model_route.route_decision_id
                            if model_route is not None else ""),
                        route_epoch_id=(
                            model_route.route_epoch_id
                            if model_route is not None else ""),
                        turn_route_key=(
                            model_route.turn_route_key
                            if model_route is not None else ""),
                        cache_epoch=(
                            model_route.cache_epoch
                            if model_route is not None else ""),
                        task_family=(
                            model_route.task_family
                            if model_route is not None else ""),
                        routing_mode=(
                            model_route.routing_mode
                            if model_route is not None else ""),
                        switch_reason=(
                            model_route.switch_reason
                            if model_route is not None else ""),
                        step_id=(
                            model_route.step_id
                            if model_route is not None else ""),
                        call_id=budget.call_id,
                        error_kind=attempt_error_kind,
                        recovery_action=attempt_recovery_action,
                        committed=emitted,
                        execution_uncertain=attempt_execution_uncertain,
                        attempts_remaining=budget.attempts_remaining,
                        cost_remaining_usd=budget.cost_remaining_usd,
                        deadline_at=budget.deadline_at,
                        request_started_at=started_at,
                        response_headers_at=attempt_response_headers_at,
                        first_byte_at=attempt_first_byte_at,
                        first_generation_at=(
                            attempt_first_generation_at),
                        normal_finished_at=(
                            attempt_normal_finished_at),
                        termination=attempt_termination,
                        retention_mode=attempt_retention.mode,
                        content_bytes_seen=(
                            attempt_retention.content_bytes_seen),
                        retained_content_bytes=(
                            attempt_retention.retained_content_bytes),
                        audit_bytes_seen=(
                            attempt_retention.audit_bytes_seen),
                        retained_audit_bytes=(
                            attempt_retention.retained_audit_bytes),
                        peak_buffer_bytes=(
                            attempt_retention.peak_buffer_bytes),
                        content_truncated=(
                            attempt_retention.content_truncated),
                        audit_truncated=(
                            attempt_retention.audit_truncated),
                        budget_guarantee=attempt_budget_guarantee,
                        budget_guarantee_after=attempt_budget_after,
                        max_billable_tokens=(
                            attempt_max_billable_tokens),
                        max_billable_cost_usd=(
                            attempt_max_billable_cost),
                        overage_tokens=attempt_overage_tokens,
                        overage_cost_usd=attempt_overage_cost,
                        unknown_hold=attempt_unknown_hold,
                        price_version=attempt_price_version,
                        provider_request_id=attempt_provider_request_id,
                        upstream_http_status=attempt_upstream_http_status,
                        actual_cost_usd=attempt_actual_cost_usd,
                        cache_read_tokens=int(
                            attempt_cache_tokens.get(
                                "cache_read", 0) or 0),
                        cache_creation_tokens=int(
                            attempt_cache_tokens.get(
                                "cache_creation", 0) or 0),
                        cache_requested_mode=(
                            attempt_cache_requested_mode),
                        cache_effective_mode=(
                            attempt_cache_effective_mode),
                        cache_fallback=attempt_cache_fallback,
                        token_savings_usd=cache_savings,
                        creation_overhead_usd=cache_overhead,
                        net_token_savings_usd=cache_net_savings,
                    ))
                if recovery is None or recovery.action is (
                    LLMRecoveryAction.FAIL
                ):
                    raise LLMGatewayError(
                        "prepared LLM attempt ended without recovery")
                self._record_recovery(
                    kind=(
                        GatewayRecoveryEventKind.RETRY_SCHEDULED
                        if recovery.action is (
                            LLMRecoveryAction.RETRY_SAME_TARGET)
                        else GatewayRecoveryEventKind.FALLBACK_SELECTED
                    ),
                    context=context,
                    attempt_id=attempt_id,
                    provider=provider_name,
                    model=observed_model,
                    classification=recovery.classification,
                    decision=recovery,
                    committed=emitted,
                    budget=budget,
                )
                if recovery.action is LLMRecoveryAction.RETRY_SAME_TARGET:
                    await self._wait_for_retry(recovery, budget)
                    continue
                fallback_count += 1
                candidate_index += 1
            raise LLMGatewayError(
                "prepared LLM attempt or candidate budget exhausted")
        except LLMGatewayBudgetExhausted as exc:
            outcome = "error"
            error_type = type(exc).__name__
            raise
        finally:
            self._prepared_fallbacks.pop(prepared.payload_digest, None)
            self._prepared_sources.pop(prepared.payload_digest, None)
            self._prepared_model_routes.pop(prepared.payload_digest, None)
            finished_at = self._now()
            input_tokens = int(usage.get(
                "input_tokens", 0))
            output_tokens = int(usage.get("output_tokens", 0))
            if usage_source != "provider" and input_tokens == 0:
                input_tokens = max(
                    input_tokens, prepared.request_body_tokens)
            self._settle_request(
                context,
                reserve_request,
                request_reservation_id,
                tokens=self._billable_tokens(usage),
                usage=usage,
                usage_known=(
                    outcome == "completed"
                    and usage_source == "provider"
                ),
            )
            request_reservation = self._quota_reservation(
                request_reservation_id)
            if request_reservation is not None:
                stream_budget_after = (
                    self._enum_value(
                        request_reservation.guarantee_after))
                stream_overage_tokens = request_reservation.overage_tokens
                stream_overage_cost = request_reservation.overage_cost_usd
                stream_unknown_hold = request_reservation.unknown_hold
            self.metrics.record_stream(GatewayStreamMetrics(
                correlation=context.correlation(),
                provider=observed_provider,
                model=observed_model,
                outcome=outcome,
                started_at=started_at,
                first_event_at=first_event_at,
                first_token_at=first_token_at,
                finished_at=finished_at,
                ttft_ms=_ttft_ms(started_at, first_token_at),
                max_stream_idle_ms=max_idle_ms,
                total_duration_ms=(finished_at - started_at) * 1000.0,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                fallback_count=fallback_count,
                emitted_before_error=(
                    outcome == "error" and emitted_any),
                error_type=error_type,
                reservation_id=attempt_reservation_id,
                request_reservation_id=request_reservation_id,
                attempt_ids=tuple(attempt_ids),
                request_started_at=started_at,
                response_headers_at=response_headers_at,
                first_byte_at=first_byte_at,
                first_generation_at=first_generation_at,
                normal_finished_at=normal_finished_at,
                termination=termination,
                retention_mode=retention.mode,
                content_bytes_seen=retention.content_bytes_seen,
                retained_content_bytes=retention.retained_content_bytes,
                peak_buffer_bytes=retention.peak_buffer_bytes,
                content_truncated=retention.content_truncated,
                budget_guarantee=stream_budget_guarantee,
                budget_guarantee_after=stream_budget_after,
                max_billable_tokens=stream_max_billable_tokens,
                max_billable_cost_usd=stream_max_billable_cost,
                overage_tokens=stream_overage_tokens,
                overage_cost_usd=stream_overage_cost,
                unknown_hold=stream_unknown_hold,
            ))

    def _reserve_request(
        self,
        context: GatewayContext,
        request: LLMGatewayRequest,
    ) -> GatewayDecision:
        begin_request = getattr(self.quota, "begin_request", None)
        if self.quota is None or not callable(begin_request):
            if request.budget_guarantee is BudgetGuarantee.STRICT_BUDGET:
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason=(
                        "strict budget requires hierarchical quota "
                        "begin_request"
                    ),
                    route="quota:request",
                    budget_guarantee=request.budget_guarantee,
                )
            return self._reserve(context, request)
        try:
            reservation = begin_request(
                context.tenant_id,
                request_id=context.request_id,
                task_id=context.task_id,
                estimated_tokens=(
                    request.estimated_input_tokens
                    + request.estimated_output_tokens
                ),
                estimated_cost_usd=request.estimated_cost_usd,
                max_billable_tokens=request.max_billable_tokens,
                max_billable_cost_usd=request.max_billable_cost_usd,
                guarantee=request.budget_guarantee,
                scopes=request.budget_scopes,
                price_version=(
                    request.billing_estimate.price_version
                    if request.billing_estimate is not None else None
                ),
                attribution=context.usage_attribution(),
            )
        except QuotaReservationDenied as exc:
            return normalize_quota_decision(
                exc.decision, GatewayLayer.LLM)
        except Exception as exc:
            if self.dependency_mode is GatewayDependencyMode.STRICT:
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason=(
                        "strict gateway quota request failed: "
                        f"{type(exc).__name__}"
                    ),
                    route="quota:request",
                )
            return GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                route="quota:unavailable",
            )
        if not isinstance(reservation, QuotaReservation):
            return GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=False,
                reason="quota begin_request 返回非法 reservation",
                route="quota:request",
            )
        return GatewayDecision(
            layer=GatewayLayer.LLM,
            allowed=True,
            route=f"quota:request:{reservation.reservation_id}",
            quota_remaining=max(
                0,
                reservation.estimated_tokens - reservation.actual_tokens,
            ),
            metadata={
                "reservation_id": reservation.reservation_id,
                "scope": str(getattr(
                    reservation.scope, "value", reservation.scope)),
                "budget_guarantee": self._enum_value(
                    reservation.guarantee),
                "max_billable_tokens": reservation.max_billable_tokens,
                "max_billable_cost_usd": (
                    reservation.max_billable_cost_usd),
            },
            budget_guarantee=reservation.guarantee,
        )

    def _begin_attempt(
        self,
        request_reservation_id: str,
        context: GatewayContext,
        request: LLMGatewayRequest,
        *,
        attempt_id: str,
        attempt_index: int,
        provider: str,
        model: str,
    ) -> GatewayDecision:
        begin_attempt = getattr(self.quota, "begin_attempt", None)
        if (
            not request_reservation_id
            or self.quota is None
            or not callable(begin_attempt)
        ):
            return GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                route="quota:attempt:unmanaged",
                budget_guarantee=request.budget_guarantee,
                metadata={
                    "budget_guarantee": self._enum_value(
                        request.budget_guarantee),
                    "max_billable_tokens": request.max_billable_tokens,
                    "max_billable_cost_usd": (
                        request.max_billable_cost_usd),
                },
            )
        attempt_billing = self._billing_estimate(
            context,
            model=model,
            input_tokens=request.estimated_input_tokens,
            output_tokens=request.estimated_output_tokens,
        )
        attempt_guarantee = request.budget_guarantee
        if attempt_guarantee in (
            BudgetGuarantee.BOUNDED_HARD_BUDGET,
            BudgetGuarantee.STRICT_BUDGET,
        ):
            if attempt_billing is None:
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason=(
                        "attempt cannot calculate max_billable tokens/cost"
                    ),
                    route="quota:attempt",
                    budget_guarantee=attempt_guarantee,
                )
            if (
                attempt_guarantee is BudgetGuarantee.STRICT_BUDGET
                and attempt_billing.price_version is None
            ):
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason="strict attempt has no price version",
                    route="quota:attempt",
                    budget_guarantee=attempt_guarantee,
                )
        attempt_max_tokens = (
            attempt_billing.max_billable_tokens
            if attempt_billing is not None
            else request.max_billable_tokens
        )
        attempt_max_cost = (
            attempt_billing.max_billable_cost_usd
            if attempt_billing is not None
            else request.max_billable_cost_usd
        )
        attempt_estimated_cost = (
            attempt_billing.max_billable_cost_usd
            if (
                attempt_billing is not None
                and attempt_guarantee in (
                    BudgetGuarantee.BOUNDED_HARD_BUDGET,
                    BudgetGuarantee.STRICT_BUDGET,
                )
            )
            else request.estimated_cost_usd
        )
        try:
            decision = begin_attempt(
                request_reservation_id,
                context.tenant_id,
                attempt_id=attempt_id,
                attempt_index=attempt_index,
                task_id=context.task_id,
                provider=provider,
                model=model,
                estimated_tokens=(
                    request.estimated_input_tokens
                    + request.estimated_output_tokens
                ),
                estimated_cost_usd=attempt_estimated_cost,
                max_billable_tokens=attempt_max_tokens,
                max_billable_cost_usd=attempt_max_cost,
                price_version=(
                    attempt_billing.price_version
                    if attempt_billing is not None else None
                ),
            )
            return normalize_quota_decision(decision, GatewayLayer.LLM)
        except Exception as exc:
            if self.dependency_mode is GatewayDependencyMode.STRICT:
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason=(
                        "strict gateway quota attempt failed: "
                        f"{type(exc).__name__}"
                    ),
                    route="quota:attempt",
                )
            return GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                route="quota:attempt:unavailable",
            )

    def _settle_attempt(
        self,
        reservation_id: str,
        *,
        tokens: int,
        cost_usd: float,
        usage_known: bool,
        price_version: Optional[PriceVersion] = None,
    ) -> str:
        if not reservation_id or self.quota is None:
            return "unreserved"
        settle_attempt = getattr(self.quota, "settle_attempt", None)
        if not callable(settle_attempt):
            return "request_only"
        try:
            kwargs: dict[str, object] = {
                "tokens": max(0, int(tokens)),
                "cost_usd": max(0.0, float(cost_usd)),
                "usage_known": usage_known,
            }
            if supports_keyword_argument(settle_attempt, "price_version"):
                kwargs["price_version"] = price_version
            reservation = settle_attempt(reservation_id, **kwargs)
        except Exception:
            return "settlement_error"
        status = getattr(
            reservation, "status", QuotaReservationStatus.UNKNOWN_HOLD)
        return str(getattr(status, "value", status) or "unknown")

    def _settle_request(
        self,
        context: GatewayContext,
        request: LLMGatewayRequest,
        reservation_id: str,
        *,
        tokens: int,
        usage: Optional[Mapping[str, int]] = None,
        usage_known: bool,
    ) -> None:
        if not reservation_id or self.quota is None:
            return
        settle_request = getattr(self.quota, "settle_request", None)
        try:
            if callable(settle_request):
                price = (
                    request.billing_estimate.price_version
                    if request.billing_estimate is not None else None
                )
                actual_cost = request.estimated_cost_usd
                if price is not None and usage:
                    actual_cost = _cost_for_usage(price, usage)
                kwargs: dict[str, object] = {
                    "tokens": max(0, int(tokens)),
                    "cost_usd": max(0.0, actual_cost),
                    "usage_known": usage_known,
                }
                if supports_keyword_argument(
                    settle_request, "price_version"
                ):
                    kwargs["price_version"] = price
                settle_request(reservation_id, **kwargs)
                return
            _settle_quota(
                self.quota,
                context.tenant_id,
                reservation_id,
                tokens=max(0, int(tokens)),
                cost_usd=request.estimated_cost_usd,
                usage_known=usage_known,
            )
        except Exception:
            if self.dependency_mode is GatewayDependencyMode.STRICT:
                raise

    def _record_attempt(self, metrics: GatewayAttemptMetrics) -> None:
        record = getattr(self.metrics, "record_attempt", None)
        if callable(record):
            record(metrics)

    @staticmethod
    def _usage_source(
        usage: Mapping[str, int],
        *,
        finished: bool,
        estimated: bool,
    ) -> str:
        has_input = "input_tokens" in usage
        has_output = "output_tokens" in usage
        if has_input and has_output:
            return "provider"
        if usage:
            return "provider_partial"
        if finished and estimated:
            return "estimated"
        return "missing"

    def reconcile_budget(
        self,
        record: BudgetReconciliationRecord,
    ) -> QuotaReservation:
        reconcile = getattr(self.quota, "reconcile", None)
        if self.quota is None or not callable(reconcile):
            raise LLMGatewayError(
                "quota provider does not support budget reconciliation")
        result = reconcile(record)
        if not isinstance(result, QuotaReservation):
            raise LLMGatewayError(
                "quota reconciliation returned an invalid reservation")
        return result

    def record_outcome(self, outcome: BusinessOutcome) -> None:
        record = getattr(self.metrics, "record_outcome", None)
        if callable(record):
            record(outcome)

    def _reserve(
        self,
        context: GatewayContext,
        request: LLMGatewayRequest,
    ) -> GatewayDecision:
        if self.quota is None:
            if self.dependency_mode is GatewayDependencyMode.STRICT:
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason=(
                        "strict gateway dependency unavailable: quota"),
                    route="quota:unavailable",
                )
            return GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                route="quota:disabled",
            )
        reserve = getattr(self.quota, "reserve", None)
        if not callable(reserve):
            if self.dependency_mode is GatewayDependencyMode.STRICT:
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason=(
                        "strict gateway dependency unavailable: quota"),
                    route="quota:unavailable",
                )
            return GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                route="quota:unavailable",
            )
        try:
            decision = reserve(
                context.tenant_id,
                tokens=(
                    request.estimated_input_tokens
                    + request.estimated_output_tokens
                ),
                cost_usd=request.estimated_cost_usd,
                layer=GatewayLayer.LLM,
                task_id=context.task_id,
                max_billable_tokens=request.max_billable_tokens,
                max_billable_cost_usd=request.max_billable_cost_usd,
                guarantee=request.budget_guarantee,
                price_version=(
                    request.billing_estimate.price_version
                    if request.billing_estimate is not None else None
                ),
                attribution=context.usage_attribution(),
            )
        except TypeError:
            decision = reserve(
                context.tenant_id,
                tokens=(
                    request.estimated_input_tokens
                    + request.estimated_output_tokens
                ),
                cost_usd=request.estimated_cost_usd,
                task_id=context.task_id,
            )
        return normalize_quota_decision(decision, GatewayLayer.LLM)

    def _resolve_context_principal(
        self,
        context: GatewayContext,
    ) -> GatewayContext:
        try:
            resolved, principal = resolve_gateway_principal(
                context,
                enterprise_mode=self.enterprise_mode,
            )
        except PrincipalVerificationError as exc:
            decision = GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=False,
                reason=str(exc),
            )
            self._audit(context, "llm.identity_deny", decision, {})
            raise LLMGatewayDenied(str(exc)) from exc
        record_gateway_decision(
            self.metrics,
            GatewayLayer.LLM,
            "llm.authentication.allow",
            GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                reason="principal verified",
            ),
        )
        return replace(
            resolved,
            metadata={
                **dict(resolved.metadata),
                "principal_identity_digest": principal.identity_digest,
                "principal_source": str(
                    getattr(principal.source, "value", principal.source)),
            },
        )

    def _require_strict_dependencies(
        self,
        request: LLMGatewayRequest,
    ) -> None:
        risk = RiskLevel(str(
            request.context.metadata.get("risk", "medium")))
        audit_available = bool(getattr(self.audit, "available", True))
        quota_available = bool(
            self.quota is not None
            and callable(getattr(self.quota, "reserve", None))
            and callable(getattr(self.quota, "settle", None)))
        policy_available = self.request_policy is not None
        reason = blocking_dependency_reason(
            self.dependency_policy,
            (
                (DependencyKind.AUDIT, audit_available, "audit"),
                (DependencyKind.QUOTA, quota_available, "quota"),
                (DependencyKind.POLICY, policy_available, "policy"),
            ),
            risk=risk,
            enterprise_mode=self.enterprise_mode,
            prefix=(
                "strict gateway dependency unavailable"
                if self.dependency_mode is GatewayDependencyMode.STRICT
                else "gateway dependency unavailable"
            ),
        )
        if reason:
            self._audit(
                request.context,
                "llm.dependency_deny",
                GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason=reason,
                ),
                {},
            )
            raise LLMGatewayDenied(reason)

    def _policy_decision(
        self,
        request: LLMGatewayRequest,
    ) -> tuple[bool, str]:
        if self.request_policy is None:
            return True, ""
        try:
            allowed, reason = self.request_policy(request)
        except Exception as exc:
            risk = RiskLevel(str(
                request.context.metadata.get("risk", "medium")))
            if blocking_dependency_reason(
                self.dependency_policy,
                ((DependencyKind.POLICY, False, "policy"),),
                risk=risk,
                enterprise_mode=self.enterprise_mode,
            ):
                return False, (
                    "gateway policy failed: "
                    f"{type(exc).__name__}")
            return True, ""
        return bool(allowed), str(reason or "LLM gateway policy denied")

    def _eligible_candidates(
        self,
        route: LLMGatewayRoute,
        request: LLMGatewayRequest,
        *,
        messages: Sequence[Message] = (),
        tools: Optional[Sequence[ToolSpec]] = None,
        evidence: Optional[EvidenceChannel] = None,
    ) -> tuple[str, ...]:
        return eligible_candidates(
            route,
            request,
            providers=self.providers,
            health=self.health,
            messages=messages,
            tools=tools,
            evidence=evidence,
            authorized_providers=(
                self.adaptive_endpoint_policy.allowed_providers
                if self.adaptive_endpoint_policy.enabled
                and self.adaptive_endpoint_policy.allowed_providers
                else None
            ),
        )

    def _audit(
        self,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
    ) -> None:
        record_gateway_decision(
            self.metrics,
            GatewayLayer.LLM,
            action,
            decision,
            provider=str(metadata.get("provider") or ""),
            model=str(metadata.get("model") or ""),
        )
        self.audit.record(
            GatewayLayer.LLM,
            context,
            action,
            decision,
            metadata,
            correlation=context.correlation(),
        )

    def _audit_after_execution(
        self,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
    ) -> None:
        try:
            self._audit(context, action, decision, metadata)
        except Exception as exc:
            # Execution has already happened; audit failure must not make the
            # provider result appear retryable.
            self.last_execution_audit_error = (
                f"{type(exc).__name__}: {exc}")
            return


def _catalog_price_version(model: str) -> Optional[PriceVersion]:
    quote = _price_quote(model)
    if quote is None:
        return None
    return PriceVersion(
        catalog_id=quote.catalog_id,
        version=quote.version,
        model=quote.model,
        input_per_million=quote.input_per_million,
        output_per_million=quote.output_per_million,
        cache_read_factor=quote.cache_read_factor,
        cache_creation_factor=quote.cache_creation_factor,
        source_digest=quote.source_digest,
    )


def _cost_for_usage(
    version: PriceVersion,
    usage: Mapping[str, int],
) -> float:
    input_tokens = max(0, int(usage.get("input_tokens", 0) or 0))
    output_tokens = max(0, int(usage.get("output_tokens", 0) or 0))
    cache_read = max(0, int(usage.get("cache_read", 0) or 0))
    cache_creation = max(0, int(usage.get("cache_creation", 0) or 0))
    return (
        input_tokens * version.input_per_million
        + output_tokens * version.output_per_million
        + cache_read * version.input_per_million
        * version.cache_read_factor
        + cache_creation * version.input_per_million
        * version.cache_creation_factor
    ) / 1_000_000


__all__ = [
    "LLMGateway",
    "LLMGatewayDenied",
    "LLMGatewayError",
]
