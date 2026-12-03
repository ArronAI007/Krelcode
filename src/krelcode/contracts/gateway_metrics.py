"""Gateway stream and attempt metrics.

Split out of ``contracts.gateway``; depends only on ``gateway_request`` for the
correlation identity."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .gateway_request import GatewayCorrelation

__all__ = [
    "GatewayAttemptMetrics",
    "GatewayStreamMetrics",
]


@dataclass(frozen=True)
class GatewayStreamMetrics:
    correlation: GatewayCorrelation
    provider: str
    model: str
    outcome: str
    started_at: float
    first_event_at: float = 0.0
    first_token_at: float = 0.0
    finished_at: float = 0.0
    ttft_ms: float | None = None
    max_stream_idle_ms: float = 0.0
    total_duration_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    fallback_count: int = 0
    emitted_before_error: bool = False
    error_type: str = ""
    reservation_id: str = ""
    request_reservation_id: str = ""
    attempt_ids: tuple[str, ...] = ()
    request_started_at: float = 0.0
    response_headers_at: float = 0.0
    first_byte_at: float = 0.0
    first_generation_at: float = 0.0
    normal_finished_at: float = 0.0
    termination: str = ""
    retention_mode: str = ""
    content_bytes_seen: int = 0
    retained_content_bytes: int = 0
    peak_buffer_bytes: int = 0
    content_truncated: bool = False
    budget_guarantee: str = ""
    budget_guarantee_after: str = ""
    max_billable_tokens: int = 0
    max_billable_cost_usd: float = 0.0
    overage_tokens: int = 0
    overage_cost_usd: float = 0.0
    unknown_hold: bool = False

    def __post_init__(self) -> None:
        for name in (
            "provider", "model", "outcome", "error_type", "reservation_id",
            "request_reservation_id", "termination", "retention_mode",
            "budget_guarantee", "budget_guarantee_after",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "started_at",
            "first_event_at",
            "first_token_at",
            "finished_at",
            "max_stream_idle_ms",
            "total_duration_ms",
            "request_started_at",
            "response_headers_at",
            "first_byte_at",
            "first_generation_at",
            "normal_finished_at",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        if self.ttft_ms is not None:
            object.__setattr__(
                self, "ttft_ms", max(0.0, float(self.ttft_ms)))
        for name in (
            "input_tokens",
            "output_tokens",
            "fallback_count",
            "content_bytes_seen",
            "retained_content_bytes",
            "peak_buffer_bytes",
            "max_billable_tokens",
            "overage_tokens",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self,
            "attempt_ids",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.attempt_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "content_truncated", bool(self.content_truncated))
        for name in ("max_billable_cost_usd", "overage_cost_usd"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "unknown_hold", bool(self.unknown_hold))

    def to_dict(self) -> dict[str, object]:
        return {
            "correlation": self.correlation.to_dict(),
            "provider": self.provider,
            "model": self.model,
            "outcome": self.outcome,
            "started_at": self.started_at,
            "first_event_at": self.first_event_at,
            "first_token_at": self.first_token_at,
            "finished_at": self.finished_at,
            "ttft_ms": self.ttft_ms,
            "max_stream_idle_ms": self.max_stream_idle_ms,
            "total_duration_ms": self.total_duration_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "fallback_count": self.fallback_count,
            "emitted_before_error": self.emitted_before_error,
            "error_type": self.error_type,
            "reservation_id": self.reservation_id,
            "request_reservation_id": self.request_reservation_id,
            "attempt_ids": list(self.attempt_ids),
            "request_started_at": self.request_started_at,
            "response_headers_at": self.response_headers_at,
            "first_byte_at": self.first_byte_at,
            "first_generation_at": self.first_generation_at,
            "normal_finished_at": self.normal_finished_at,
            "termination": self.termination,
            "retention_mode": self.retention_mode,
            "content_bytes_seen": self.content_bytes_seen,
            "retained_content_bytes": self.retained_content_bytes,
            "peak_buffer_bytes": self.peak_buffer_bytes,
            "content_truncated": self.content_truncated,
            "budget_guarantee": self.budget_guarantee,
            "budget_guarantee_after": self.budget_guarantee_after,
            "max_billable_tokens": self.max_billable_tokens,
            "max_billable_cost_usd": self.max_billable_cost_usd,
            "overage_tokens": self.overage_tokens,
            "overage_cost_usd": self.overage_cost_usd,
            "unknown_hold": self.unknown_hold,
        }

@dataclass(frozen=True)
class GatewayAttemptMetrics:
    correlation: GatewayCorrelation
    request_reservation_id: str
    attempt_id: str
    attempt_index: int
    requested_model: str
    provider: str
    model: str
    adapter_version: str
    usage_source: str
    outcome: str
    started_at: float
    finished_at: float = 0.0
    first_event_at: float = 0.0
    first_token_at: float = 0.0
    ttft_ms: float | None = None
    max_stream_idle_ms: float = 0.0
    total_duration_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    emitted: bool = False
    error_type: str = ""
    attempt_reservation_id: str = ""
    settlement_status: str = ""
    logical_model: str = ""
    logical_version: str = ""
    model_version: str = ""
    endpoint_id: str = ""
    signal_at: float = 0.0
    selection_reason: str = ""
    signal_source: str = ""
    model_selection_reason: str = ""
    routing_plan_id: str = ""
    routing_plan_version: str = ""
    route_tier: str = ""
    route_decision_id: str = ""
    route_epoch_id: str = ""
    turn_route_key: str = ""
    cache_epoch: str = ""
    task_family: str = ""
    routing_mode: str = ""
    switch_reason: str = ""
    step_id: str = ""
    call_id: str = ""
    error_kind: str = ""
    recovery_action: str = ""
    committed: bool = False
    execution_uncertain: bool = False
    attempts_remaining: int = 0
    cost_remaining_usd: Optional[float] = None
    deadline_at: Optional[float] = None
    request_started_at: float = 0.0
    response_headers_at: float = 0.0
    first_byte_at: float = 0.0
    first_generation_at: float = 0.0
    normal_finished_at: float = 0.0
    termination: str = ""
    retention_mode: str = ""
    content_bytes_seen: int = 0
    retained_content_bytes: int = 0
    audit_bytes_seen: int = 0
    retained_audit_bytes: int = 0
    peak_buffer_bytes: int = 0
    content_truncated: bool = False
    audit_truncated: bool = False
    budget_guarantee: str = ""
    budget_guarantee_after: str = ""
    max_billable_tokens: int = 0
    max_billable_cost_usd: float = 0.0
    overage_tokens: int = 0
    overage_cost_usd: float = 0.0
    unknown_hold: bool = False
    price_version: str = ""
    provider_request_id: str = ""
    upstream_http_status: int = 0
    actual_cost_usd: float = 0.0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_requested_mode: str = ""
    cache_effective_mode: str = ""
    cache_fallback: bool = False
    token_savings_usd: float = 0.0
    creation_overhead_usd: float = 0.0
    net_token_savings_usd: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "request_reservation_id",
            "attempt_id",
            "requested_model",
            "provider",
            "model",
            "adapter_version",
            "usage_source",
            "outcome",
            "error_type",
            "attempt_reservation_id",
            "settlement_status",
            "logical_model",
            "logical_version",
            "model_version",
            "endpoint_id",
            "selection_reason",
            "signal_source",
            "model_selection_reason",
            "routing_plan_id",
            "routing_plan_version",
            "route_tier",
            "route_decision_id",
            "route_epoch_id",
            "turn_route_key",
            "cache_epoch",
            "task_family",
            "routing_mode",
            "switch_reason",
            "step_id",
            "call_id",
            "error_kind",
            "recovery_action",
            "termination",
            "retention_mode",
            "budget_guarantee",
            "budget_guarantee_after",
            "price_version",
            "provider_request_id",
            "cache_requested_mode",
            "cache_effective_mode",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "attempt_index", max(0, int(self.attempt_index)))
        for name in (
            "started_at",
            "finished_at",
            "first_event_at",
            "first_token_at",
            "max_stream_idle_ms",
            "total_duration_ms",
            "signal_at",
            "request_started_at",
            "response_headers_at",
            "first_byte_at",
            "first_generation_at",
            "normal_finished_at",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        if self.ttft_ms is not None:
            object.__setattr__(
                self, "ttft_ms", max(0.0, float(self.ttft_ms)))
        for name in (
            "input_tokens",
            "output_tokens",
            "content_bytes_seen",
            "retained_content_bytes",
            "audit_bytes_seen",
            "retained_audit_bytes",
            "peak_buffer_bytes",
            "max_billable_tokens",
            "overage_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "upstream_http_status",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(self, "emitted", bool(self.emitted))
        object.__setattr__(self, "committed", bool(self.committed))
        object.__setattr__(
            self, "execution_uncertain",
            bool(self.execution_uncertain),
        )
        object.__setattr__(
            self, "attempts_remaining",
            max(0, int(self.attempts_remaining)),
        )
        if self.cost_remaining_usd is not None:
            object.__setattr__(
                self,
                "cost_remaining_usd",
                max(0.0, float(self.cost_remaining_usd)),
            )
        if self.deadline_at is not None:
            object.__setattr__(
                self, "deadline_at", float(self.deadline_at))
        object.__setattr__(
            self, "content_truncated", bool(self.content_truncated))
        object.__setattr__(
            self, "audit_truncated", bool(self.audit_truncated))
        for name in (
            "max_billable_cost_usd",
            "overage_cost_usd",
            "actual_cost_usd",
            "token_savings_usd",
            "creation_overhead_usd",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self,
            "net_token_savings_usd",
            float(self.net_token_savings_usd),
        )
        object.__setattr__(
            self, "unknown_hold", bool(self.unknown_hold))
        object.__setattr__(
            self, "cache_fallback", bool(self.cache_fallback))

    def to_dict(self) -> dict[str, object]:
        return {
            "correlation": self.correlation.to_dict(),
            "request_reservation_id": self.request_reservation_id,
            "attempt_id": self.attempt_id,
            "attempt_index": self.attempt_index,
            "requested_model": self.requested_model,
            "provider": self.provider,
            "model": self.model,
            "adapter_version": self.adapter_version,
            "usage_source": self.usage_source,
            "outcome": self.outcome,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "first_event_at": self.first_event_at,
            "first_token_at": self.first_token_at,
            "ttft_ms": self.ttft_ms,
            "max_stream_idle_ms": self.max_stream_idle_ms,
            "total_duration_ms": self.total_duration_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "emitted": self.emitted,
            "error_type": self.error_type,
            "attempt_reservation_id": self.attempt_reservation_id,
            "settlement_status": self.settlement_status,
            "logical_model": self.logical_model,
            "logical_version": self.logical_version,
            "model_version": self.model_version,
            "endpoint_id": self.endpoint_id,
            "signal_at": self.signal_at,
            "selection_reason": self.selection_reason,
            "signal_source": self.signal_source,
            "model_selection_reason": self.model_selection_reason,
            "routing_plan_id": self.routing_plan_id,
            "routing_plan_version": self.routing_plan_version,
            "route_tier": self.route_tier,
            "route_decision_id": self.route_decision_id,
            "route_epoch_id": self.route_epoch_id,
            "turn_route_key": self.turn_route_key,
            "cache_epoch": self.cache_epoch,
            "task_family": self.task_family,
            "routing_mode": self.routing_mode,
            "switch_reason": self.switch_reason,
            "step_id": self.step_id,
            "call_id": self.call_id,
            "error_kind": self.error_kind,
            "recovery_action": self.recovery_action,
            "committed": self.committed,
            "execution_uncertain": self.execution_uncertain,
            "attempts_remaining": self.attempts_remaining,
            "cost_remaining_usd": self.cost_remaining_usd,
            "deadline_at": self.deadline_at,
            "request_started_at": self.request_started_at,
            "response_headers_at": self.response_headers_at,
            "first_byte_at": self.first_byte_at,
            "first_generation_at": self.first_generation_at,
            "normal_finished_at": self.normal_finished_at,
            "termination": self.termination,
            "retention_mode": self.retention_mode,
            "content_bytes_seen": self.content_bytes_seen,
            "retained_content_bytes": self.retained_content_bytes,
            "audit_bytes_seen": self.audit_bytes_seen,
            "retained_audit_bytes": self.retained_audit_bytes,
            "peak_buffer_bytes": self.peak_buffer_bytes,
            "content_truncated": self.content_truncated,
            "audit_truncated": self.audit_truncated,
            "budget_guarantee": self.budget_guarantee,
            "budget_guarantee_after": self.budget_guarantee_after,
            "max_billable_tokens": self.max_billable_tokens,
            "max_billable_cost_usd": self.max_billable_cost_usd,
            "overage_tokens": self.overage_tokens,
            "overage_cost_usd": self.overage_cost_usd,
            "unknown_hold": self.unknown_hold,
            "price_version": self.price_version,
            "provider_request_id": self.provider_request_id,
            "upstream_http_status": self.upstream_http_status,
            "actual_cost_usd": self.actual_cost_usd,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "cache_requested_mode": self.cache_requested_mode,
            "cache_effective_mode": self.cache_effective_mode,
            "cache_fallback": self.cache_fallback,
            "token_savings_usd": self.token_savings_usd,
            "creation_overhead_usd": self.creation_overhead_usd,
            "net_token_savings_usd": self.net_token_savings_usd,
        }
