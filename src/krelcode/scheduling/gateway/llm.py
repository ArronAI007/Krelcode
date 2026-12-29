"""LLM gateway: model-call routing, quotas and provider fallback."""

from __future__ import annotations

import asyncio
import hashlib
import random
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import AsyncIterator, Optional

from krelcode.contracts.application import RiskLevel, TaskBudget
from krelcode.contracts.budget import BudgetGuarantee, PriceVersion
from krelcode.contracts.gateway_decision import GatewayDependencyMode, GatewayQuota, GatewayDecision, GatewayLayer
from krelcode.contracts.gateway_routing import AdaptiveEndpointSelectionPolicy, EndpointRouteDecision, ModelAlias, ModelRouteCandidate, ModelRouteDecision, ModelRouteRejection, ModelRouteTarget
from krelcode.contracts.gateway_request import GatewayContext, LLMGatewayRequest, LLMGatewayRoute
from krelcode.contracts.gateway_ports import GatewayAuditPort, GatewayMetricsPort, ProviderHealthPort, GatewayQuotaPort
from krelcode.contracts.outcome import BusinessOutcome
from krelcode.contracts.gateway_routing_policy import ModelRouteSwitchReason, ModelRouteTier, ModelRoutingMode, ModelRoutingPlan, RouteAutonomyReport, StepRoutingOutcome, StepRoutingSignals, TurnModelPin
from krelcode.contracts.dependency_policy import DependencyFailurePolicy, DependencyKind, default_dependency_failure_policy
from krelcode.core.messages import Message
from krelcode.decision.llm.base import EvidenceChannel, LLMEvent, LLMProvider, PreparedLLMRequest, ProviderCapabilities, ToolSpec, supports_keyword_argument
from krelcode.decision.llm.retry import MAX_RETRIES, RetryingProvider, full_jitter_delay
from krelcode.decision.llm.streaming import ContentRetentionPolicy, SSEParseLimits
from .audit import NullGatewayAudit, StrictGatewayAudit
from .attempt_diagnostics import record_gateway_decision
from .dependency import blocking_dependency_reason
from .principal import PrincipalVerificationError, resolve_gateway_principal
from .llm_support import eligible_candidates, estimate_input_tokens as _estimate_input_tokens, estimated_output_tokens as _estimated_output_tokens, fallback_names, idempotency_key_for_context, prepare_provider, RequestPolicy, request_capabilities, requested_quality_floor
from .llm_errors import LLMGatewayDenied, LLMGatewayError
from .metrics import NullGatewayMetrics
from .model_routing import assess_route_switch_cost, decide_step_route
from .quota import InMemoryGatewayQuota, normalize_quota_decision

from .llm_budget import LLMGatewayBudgetMixin
from .llm_recovery import LLMGatewayRecoveryMixin
from .llm_stream_attempt import LLMGatewayStreamMixin
from .llm_stream_state import (
    AttemptRouting,
    PreparedStreamProvider,
    StreamExecution,
)


class LLMGateway(
    LLMGatewayRecoveryMixin,
    LLMGatewayBudgetMixin,
    LLMGatewayStreamMixin,
):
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
        quota: Optional[GatewayQuotaPort] = None,
        quota_policy: Optional[GatewayQuota] = None,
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
        strict_policy: bool = False,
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
        jitter: Optional[Callable[[], float]] = None,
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
                min(MAX_RETRIES + 1, max(1, max_attempts_per_target))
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
            self.quota = InMemoryGatewayQuota(quota_policy)
        self.dependency_mode = GatewayDependencyMode(dependency_mode)
        self.strict_policy = bool(strict_policy)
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
        self.max_total_attempts = min(
            MAX_RETRIES + 1, max(1, int(max_total_attempts)))
        self.max_attempts_per_target = (
            min(MAX_RETRIES + 1, max(1, int(max_attempts_per_target)))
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
        self._jitter = jitter or random.random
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
            "" or "local",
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
            "" or "local",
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
    ) -> AttemptRouting:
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
        return AttemptRouting(candidate=candidate, endpoint=endpoint)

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
            return min(
                MAX_RETRIES + 1,
                1 + max(0, provider.retry_policy.max_retries),
            )
        return 1

    def _jittered_retry_delay(self, cap_seconds: float) -> float:
        """Apply full jitter to the exponential retry cap."""
        return full_jitter_delay(cap_seconds, self._jitter())

    def _max_attempts_for(self, provider: str) -> int:
        return self._provider_attempt_limits.get(provider, 1)

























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
        reserved = self._reserve_request(
            resolved_context, request, provider=route.provider_name)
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
            record_gateway_decision(
                self.metrics,
                GatewayLayer.LLM,
                "llm.quota.deny",
                reserved,
                provider=route.provider_name,
                model=route.model,
            )
            self._audit(
                resolved_context,
                "llm.admit",
                reserved,
                {"provider": route.provider_name, "model": route.model},
            )
            raise LLMGatewayDenied(reserved.reason or "LLM 配额拒绝")

        def candidate_names() -> Sequence[str]:
            return self._eligible_candidates(
                route,
                request,
                messages=messages,
                tools=tools,
                evidence=evidence,
            )

        def open_stream(
            _provider_name: str,
            provider: LLMProvider,
        ) -> AsyncIterator[LLMEvent]:
            return (
                provider.stream(messages, tools, evidence=evidence)
                if supports_keyword_argument(provider.stream, "evidence")
                else provider.stream(messages, tools)
            )

        execution = StreamExecution(
            request=request,
            reservation_id=str(
                reserved.metadata.get("reservation_id") or ""),
            audit_decision=decision,
            candidate_names=candidate_names,
            initial_provider=route.provider_name,
            initial_model=route.model,
            model_route=route.model_route,
            open_stream=open_stream,
        )
        async for event in self._stream_candidates(execution):
            yield event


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
                    provider, messages, tools, evidence,
                    idempotency_key=idempotency_key_for_context(resolved_context))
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
            if (
                name in ordered
                and isinstance(
                    self.providers.get(name), PreparedStreamProvider)
            )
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

        def open_stream(
            provider_name: str,
            provider: LLMProvider,
        ) -> AsyncIterator[LLMEvent]:
            if not isinstance(provider, PreparedStreamProvider):
                raise LLMGatewayError(
                    "provider 不支持 stream_prepared: "
                    + provider_name)
            return provider.stream_prepared(ordered[provider_name])

        execution = StreamExecution(
            request=reserve_request,
            reservation_id=str(
                reserved.metadata.get("reservation_id") or ""),
            audit_decision=reserved,
            candidate_names=lambda: names,
            initial_provider=names[0],
            initial_model=ordered[names[0]].model,
            model_route=model_route,
            open_stream=open_stream,
            prepared=prepared,
            error_label="prepared LLM",
        )
        try:
            async for event in self._stream_candidates(execution):
                yield event
        finally:
            self._prepared_fallbacks.pop(prepared.payload_digest, None)
            self._prepared_sources.pop(prepared.payload_digest, None)
            self._prepared_model_routes.pop(prepared.payload_digest, None)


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


    def record_outcome(self, outcome: BusinessOutcome) -> None:
        record = getattr(self.metrics, "record_outcome", None)
        if callable(record):
            record(outcome)
    def _resolve_context_principal(
        self,
        context: GatewayContext,
    ) -> GatewayContext:
        try:
            resolved, principal = resolve_gateway_principal(
                context,
                strict_policy=self.strict_policy,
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
            strict_policy=self.strict_policy,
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
                strict_policy=self.strict_policy,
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
__all__ = [
    "LLMGateway",
    "LLMGatewayDenied",
    "LLMGatewayError",
]
