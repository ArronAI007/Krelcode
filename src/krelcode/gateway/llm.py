"""LLM gateway: model-call routing, tenant quotas and provider fallback."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import AsyncIterator, Optional

from krelcode.contracts.application import TaskBudget
from krelcode.contracts.gateway import (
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
from krelcode.core.messages import Message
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
        fallback_providers: (
            Mapping[str, Sequence[str]] | Sequence[str] | None
        ) = None,
        quota: Optional[TenantQuotaPort] = None,
        quota_policy: Optional[TenantQuota] = None,
        audit: Optional[GatewayAuditPort] = None,
        context: Optional[GatewayContext] = None,
        metrics: Optional[GatewayMetricsPort] = None,
        health: Optional[ProviderHealthPort] = None,
        dependency_mode: GatewayDependencyMode | str = (
            GatewayDependencyMode.BEST_EFFORT),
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
        self._validate_model_aliases()
        self._fallback_config = fallback_providers
        self.quota = quota
        if self.quota is None and quota_policy is not None:
            self.quota = InMemoryTenantQuota(quota_policy)
        self.dependency_mode = GatewayDependencyMode(dependency_mode)
        resolved_audit = audit or NullGatewayAudit()
        self.audit = (
            StrictGatewayAudit(resolved_audit)
            if self.dependency_mode is GatewayDependencyMode.STRICT
            else resolved_audit
        )
        self.metrics = metrics or NullGatewayMetrics()
        self.health = health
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
    def _primary(self) -> LLMProvider:
        return self.providers[self.default_provider]

    def set_context(self, context: GatewayContext) -> None:
        self.context = context

    def route(self, request: LLMGatewayRequest) -> LLMGatewayRoute:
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
        resolved_context = context or self.context
        base_request = LLMGatewayRequest(
            context=resolved_context,
            model=str(
                resolved_context.metadata.get("model")
                or getattr(self._primary, "model", "")
                or ""
            ),
            provider=str(
                resolved_context.metadata.get("provider") or ""),
            estimated_input_tokens=_estimate_input_tokens(messages, tools),
            estimated_output_tokens=_estimated_output_tokens(
                resolved_context),
            call_budget=self._call_budget(resolved_context),
            estimated_cost_usd=self._estimated_cost(resolved_context),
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
                        call_id=budget.call_id,
                        error_kind=self._enum_value(classification.kind),
                        recovery_action=LLMRecoveryAction.FAIL.value,
                        attempts_remaining=budget.attempts_remaining,
                        cost_remaining_usd=budget.cost_remaining_usd,
                        deadline_at=budget.deadline_at,
                    ))
                    raise LLMGatewayBudgetExhausted(classification)
                attempt_reservation_id = str(
                    admitted.metadata.get("reservation_id") or "")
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
                attempt_termination = ""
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
                    attempt_settlement_status = self._settle_attempt(
                        attempt_reservation_id,
                        tokens=attempt_input_tokens + attempt_output_tokens,
                        cost_usd=request.estimated_cost_usd,
                        usage_known=usage_known,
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
                    self._audit(
                        resolved_context,
                        "llm.complete",
                        decision,
                        {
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
                            attempt_input_tokens
                            + attempt_output_tokens
                            if emitted else 0
                        ),
                        cost_usd=(
                            request.estimated_cost_usd
                            if emitted else 0.0
                        ),
                        usage_known=False,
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
                        self._audit(
                            resolved_context,
                            "llm.error",
                            decision,
                            {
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
                        call_id=budget.call_id,
                        error_kind=attempt_error_kind,
                        recovery_action=attempt_recovery_action,
                        committed=emitted,
                        execution_uncertain=(
                            attempt_execution_uncertain),
                        attempts_remaining=budget.attempts_remaining,
                        cost_remaining_usd=budget.cost_remaining_usd,
                        deadline_at=budget.deadline_at,
                        request_started_at=attempt_started_at,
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
            ))
            self._settle_request(
                resolved_context,
                request,
                request_reservation_id,
                tokens=input_tokens + output_tokens,
                usage_known=(
                    outcome == "completed"
                    and usage_source == "provider"
                ),
            )

    def prepare_request(
        self,
        messages: Sequence[Message],
        tools: Optional[Sequence[ToolSpec]] = None,
        *,
        evidence: Optional[EvidenceChannel] = None,
        context: Optional[GatewayContext] = None,
    ) -> PreparedLLMRequest:
        resolved_context = context or self.context
        base_request = LLMGatewayRequest(
            context=resolved_context,
            model=str(resolved_context.metadata.get("model") or ""),
            provider=str(
                resolved_context.metadata.get("provider") or ""),
            estimated_input_tokens=_estimate_input_tokens(messages, tools),
            estimated_output_tokens=_estimated_output_tokens(
                resolved_context),
            call_budget=self._call_budget(resolved_context),
            estimated_cost_usd=self._estimated_cost(resolved_context),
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
        context = self.context
        source_messages, source_tools, source_evidence = (
            self._prepared_sources.get(
                prepared.payload_digest,
                ((), None, None),
            )
        )
        model_route = self._prepared_model_routes.get(
            prepared.payload_digest)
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
            estimated_cost_usd=self._estimated_cost(context),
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
                attempt_termination = ""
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
                    attempt_settlement_status = self._settle_attempt(
                        attempt_reservation_id,
                        tokens=attempt_input_tokens + attempt_output_tokens,
                        cost_usd=reserve_request.estimated_cost_usd,
                        usage_known=usage_known,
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
                    self._audit(
                        context,
                        "llm.complete",
                        reserved,
                        {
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
                            attempt_input_tokens
                            + attempt_output_tokens
                            if emitted else 0
                        ),
                        cost_usd=(
                            reserve_request.estimated_cost_usd
                            if emitted else 0.0
                        ),
                        usage_known=False,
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
                        self._audit(
                            context,
                            "llm.error",
                            reserved,
                            {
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
                        call_id=budget.call_id,
                        error_kind=attempt_error_kind,
                        recovery_action=attempt_recovery_action,
                        committed=emitted,
                        execution_uncertain=attempt_execution_uncertain,
                        attempts_remaining=budget.attempts_remaining,
                        cost_remaining_usd=budget.cost_remaining_usd,
                        deadline_at=budget.deadline_at,
                        request_started_at=attempt_started_at,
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
            ))
            self._settle_request(
                context,
                reserve_request,
                request_reservation_id,
                tokens=input_tokens + output_tokens,
                usage_known=(
                    outcome == "completed"
                    and usage_source == "provider"
                ),
            )

    def _reserve_request(
        self,
        context: GatewayContext,
        request: LLMGatewayRequest,
    ) -> GatewayDecision:
        begin_request = getattr(self.quota, "begin_request", None)
        if self.quota is None or not callable(begin_request):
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
            },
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
                estimated_cost_usd=request.estimated_cost_usd,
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
    ) -> str:
        if not reservation_id or self.quota is None:
            return "unreserved"
        settle_attempt = getattr(self.quota, "settle_attempt", None)
        if not callable(settle_attempt):
            return "request_only"
        try:
            reservation = settle_attempt(
                reservation_id,
                tokens=max(0, int(tokens)),
                cost_usd=max(0.0, float(cost_usd)),
                usage_known=usage_known,
            )
        except Exception:
            return "settlement_error"
        status = getattr(reservation, "status", QuotaReservationStatus.UNKNOWN)
        return str(getattr(status, "value", status) or "unknown")

    def _settle_request(
        self,
        context: GatewayContext,
        request: LLMGatewayRequest,
        reservation_id: str,
        *,
        tokens: int,
        usage_known: bool,
    ) -> None:
        if not reservation_id or self.quota is None:
            return
        settle_request = getattr(self.quota, "settle_request", None)
        try:
            if callable(settle_request):
                settle_request(reservation_id)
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

    def _require_strict_dependencies(
        self,
        request: LLMGatewayRequest,
    ) -> None:
        if self.dependency_mode is not GatewayDependencyMode.STRICT:
            return
        if not bool(getattr(self.audit, "available", True)):
            raise LLMGatewayDenied(
                "strict gateway dependency unavailable: audit")
        if self.quota is None or not callable(
            getattr(self.quota, "reserve", None)
        ) or not callable(getattr(self.quota, "settle", None)):
            raise LLMGatewayDenied(
                "strict gateway dependency unavailable: quota")
        if self.request_policy is None:
            raise LLMGatewayDenied(
                "strict gateway dependency unavailable: policy")

    def _policy_decision(
        self,
        request: LLMGatewayRequest,
    ) -> tuple[bool, str]:
        if self.request_policy is None:
            return True, ""
        try:
            allowed, reason = self.request_policy(request)
        except Exception as exc:
            if self.dependency_mode is GatewayDependencyMode.STRICT:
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
        )

    def _audit(
        self,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
    ) -> None:
        self.audit.record(
            GatewayLayer.LLM,
            context,
            action,
            decision,
            metadata,
            correlation=context.correlation(),
        )
__all__ = [
    "LLMGateway",
    "LLMGatewayDenied",
    "LLMGatewayError",
]
