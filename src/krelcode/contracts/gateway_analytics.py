"""Provider-neutral outcome, routing and cache economics metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class GatewayRouteAnalytics:
    route_id: str
    provider: str
    model: str
    model_version: str = ""
    endpoint_id: str = ""
    attempts: int = 0
    completed_attempts: int = 0
    failed_attempts: int = 0
    accepted_tasks: int = 0
    gateway_cost_usd: float = 0.0
    accepted_task_cost_usd: float = 0.0
    cost_per_accepted_task_usd: float | None = None
    p50_latency_ms: float | None = None
    p95_latency_ms: float | None = None
    p99_latency_ms: float | None = None
    p50_ttft_ms: float | None = None
    p95_ttft_ms: float | None = None
    p99_ttft_ms: float | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "route_id": self.route_id,
            "provider": self.provider,
            "model": self.model,
            "model_version": self.model_version,
            "endpoint_id": self.endpoint_id,
            "attempts": self.attempts,
            "completed_attempts": self.completed_attempts,
            "failed_attempts": self.failed_attempts,
            "accepted_tasks": self.accepted_tasks,
            "gateway_cost_usd": self.gateway_cost_usd,
            "accepted_task_cost_usd": self.accepted_task_cost_usd,
            "cost_per_accepted_task_usd": (
                self.cost_per_accepted_task_usd),
            "p50_latency_ms": self.p50_latency_ms,
            "p95_latency_ms": self.p95_latency_ms,
            "p99_latency_ms": self.p99_latency_ms,
            "p50_ttft_ms": self.p50_ttft_ms,
            "p95_ttft_ms": self.p95_ttft_ms,
            "p99_ttft_ms": self.p99_ttft_ms,
        }


@dataclass(frozen=True)
class GatewayTaskFamilyRoutingAnalytics:
    task_family: str
    attempts: int = 0
    accepted_tasks: int = 0
    gateway_cost_usd: float = 0.0
    cost_per_accepted_task_usd: float | None = None
    cost_per_accepted_step_usd: float | None = None
    step_score_coverage: float | None = None
    economy_step_acceptance_rate: float | None = None
    return_to_premium_rate: float | None = None
    switch_induced_rework_rate: float | None = None
    turn_model_switch_rate: float | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "task_family": self.task_family,
            "attempts": self.attempts,
            "accepted_tasks": self.accepted_tasks,
            "gateway_cost_usd": self.gateway_cost_usd,
            "cost_per_accepted_task_usd": (
                self.cost_per_accepted_task_usd),
            "cost_per_accepted_step_usd": (
                self.cost_per_accepted_step_usd),
            "step_score_coverage": self.step_score_coverage,
            "economy_step_acceptance_rate": (
                self.economy_step_acceptance_rate),
            "return_to_premium_rate": self.return_to_premium_rate,
            "switch_induced_rework_rate": (
                self.switch_induced_rework_rate),
            "turn_model_switch_rate": self.turn_model_switch_rate,
        }


@dataclass(frozen=True)
class GatewayCacheAnalytics:
    effective_mode: str
    attempts: int = 0
    hit_attempts: int = 0
    negotiation_fallback_attempts: int = 0
    negotiation_fallback_rate: float | None = None
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    token_savings_usd: float = 0.0
    creation_overhead_usd: float = 0.0
    net_token_savings_usd: float = 0.0
    tasks_with_outcomes: int = 0
    accepted_tasks: int = 0
    rework_tasks: int = 0
    accepted_task_rate: float | None = None
    rework_rate: float | None = None
    gateway_cost_usd: float = 0.0
    accepted_task_cost_usd: float = 0.0
    cost_per_accepted_task_usd: float | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "effective_mode": self.effective_mode,
            "attempts": self.attempts,
            "hit_attempts": self.hit_attempts,
            "hit_rate": (
                self.hit_attempts / self.attempts
                if self.attempts else None
            ),
            "negotiation_fallback_attempts": (
                self.negotiation_fallback_attempts),
            "negotiation_fallback_rate": (
                self.negotiation_fallback_rate),
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "token_savings_usd": self.token_savings_usd,
            "creation_overhead_usd": self.creation_overhead_usd,
            "net_token_savings_usd": self.net_token_savings_usd,
            "tasks_with_outcomes": self.tasks_with_outcomes,
            "accepted_tasks": self.accepted_tasks,
            "rework_tasks": self.rework_tasks,
            "accepted_task_rate": self.accepted_task_rate,
            "rework_rate": self.rework_rate,
            "gateway_cost_usd": self.gateway_cost_usd,
            "accepted_task_cost_usd": self.accepted_task_cost_usd,
            "cost_per_accepted_task_usd": (
                self.cost_per_accepted_task_usd),
        }


@dataclass(frozen=True)
class GatewayRoutingAnalytics:
    tasks_with_gateway_attempts: int = 0
    tasks_with_outcomes: int = 0
    accepted_tasks: int = 0
    rework_tasks: int = 0
    fallback_requests: int = 0
    fallback_request_successes: int = 0
    fallback_request_success_rate: float | None = None
    fallback_tasks: int = 0
    fallback_accepted_tasks: int = 0
    fallback_task_acceptance_rate: float | None = None
    model_switch_rate: float | None = None
    attempt_route_switch_rate: float | None = None
    turn_model_switch_rate: float | None = None
    switch_reason_distribution: Mapping[str, int] = field(
        default_factory=dict)
    cache_epoch_changes_per_turn: float | None = None
    task_rework_rate: float | None = None
    step_score_coverage: float | None = None
    economy_step_acceptance_rate: float | None = None
    return_to_premium_rate: float | None = None
    switch_induced_rework_rate: float | None = None
    cost_per_accepted_step_usd: float | None = None
    cheap_model_false_acceptance_rate: float | None = None
    escalation_recall_rate: float | None = None
    net_cost_after_cache_and_rework_usd: float | None = None
    gateway_cost_usd: float = 0.0
    accepted_task_cost_usd: float = 0.0
    cost_per_accepted_task_usd: float | None = None
    routes: tuple[GatewayRouteAnalytics, ...] = ()
    task_families: tuple[
        GatewayTaskFamilyRoutingAnalytics, ...] = ()
    cache_modes: tuple[GatewayCacheAnalytics, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", MappingProxyType(dict(
            self.metadata)))
        object.__setattr__(
            self,
            "switch_reason_distribution",
            MappingProxyType({
                str(key): int(value)
                for key, value in self.switch_reason_distribution.items()
            }),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "tasks_with_gateway_attempts": (
                self.tasks_with_gateway_attempts),
            "tasks_with_outcomes": self.tasks_with_outcomes,
            "accepted_tasks": self.accepted_tasks,
            "rework_tasks": self.rework_tasks,
            "fallback_requests": self.fallback_requests,
            "fallback_request_successes": (
                self.fallback_request_successes),
            "fallback_request_success_rate": (
                self.fallback_request_success_rate),
            "fallback_tasks": self.fallback_tasks,
            "fallback_accepted_tasks": self.fallback_accepted_tasks,
            "fallback_task_acceptance_rate": (
                self.fallback_task_acceptance_rate),
            "model_switch_rate": self.model_switch_rate,
            "attempt_route_switch_rate": (
                self.attempt_route_switch_rate),
            "turn_model_switch_rate": self.turn_model_switch_rate,
            "switch_reason_distribution": dict(
                self.switch_reason_distribution),
            "cache_epoch_changes_per_turn": (
                self.cache_epoch_changes_per_turn),
            "task_rework_rate": self.task_rework_rate,
            "step_score_coverage": self.step_score_coverage,
            "economy_step_acceptance_rate": (
                self.economy_step_acceptance_rate),
            "return_to_premium_rate": self.return_to_premium_rate,
            "switch_induced_rework_rate": (
                self.switch_induced_rework_rate),
            "cost_per_accepted_step_usd": (
                self.cost_per_accepted_step_usd),
            "cheap_model_false_acceptance_rate": (
                self.cheap_model_false_acceptance_rate),
            "escalation_recall_rate": self.escalation_recall_rate,
            "net_cost_after_cache_and_rework_usd": (
                self.net_cost_after_cache_and_rework_usd),
            "gateway_cost_usd": self.gateway_cost_usd,
            "accepted_task_cost_usd": self.accepted_task_cost_usd,
            "cost_per_accepted_task_usd": (
                self.cost_per_accepted_task_usd),
            "routes": [item.to_dict() for item in self.routes],
            "task_families": [
                item.to_dict() for item in self.task_families
            ],
            "cache_modes": [item.to_dict() for item in self.cache_modes],
            "metadata": dict(self.metadata),
        }


__all__ = [
    "GatewayCacheAnalytics",
    "GatewayRouteAnalytics",
    "GatewayRoutingAnalytics",
    "GatewayTaskFamilyRoutingAnalytics",
]
