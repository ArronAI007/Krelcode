"""Attempt and stream metrics for the LLM gateway.

Host: mixed into ``LLMGateway``; uses its quota, audit and metric helpers.
"""

# mypy: disable-error-code="attr-defined,has-type,override"

from __future__ import annotations

from krelcode.contracts.gateway_metrics import (
    GatewayAttemptMetrics,
    GatewayStreamMetrics,
)
from krelcode.contracts.gateway_reliability import GatewayRecoveryEventKind
from krelcode.core.errors import LLMRecoveryAction
from .llm_pricing import _catalog_price_version
from .llm_stream_state import AttemptRouting, AttemptState, StreamExecution, StreamTotals
from .llm_support import adapter_version as _adapter_version
from .llm_support import ttft_ms as _ttft_ms


class LLMGatewayStreamMetricsMixin:
    def _record_denied_attempt(
        self,
        totals: StreamTotals,
        execution: StreamExecution,
        budget: object,
        provider: object,
        provider_name: str,
        index: int,
        attempt_id: str,
        routing: AttemptRouting,
        admitted: object,
        classification: object,
    ) -> None:
        route = execution.model_route
        self._record_attempt(GatewayAttemptMetrics(
            correlation=totals.context.correlation(),
            request_reservation_id=totals.request_reservation_id,
            attempt_id=attempt_id,
            attempt_index=index,
            requested_model=totals.request.model,
            provider=provider_name,
            model=routing.candidate.model,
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
                route.selection_reason if route is not None else ""),
            routing_plan_id=(
                route.routing_plan_id if route is not None else ""),
            routing_plan_version=(
                route.routing_plan_version if route is not None else ""),
            route_tier=route.route_tier if route is not None else "",
            route_decision_id=(
                route.route_decision_id if route is not None else ""),
            route_epoch_id=(
                route.route_epoch_id if route is not None else ""),
            turn_route_key=(
                route.turn_route_key if route is not None else ""),
            cache_epoch=route.cache_epoch if route is not None else "",
            task_family=route.task_family if route is not None else "",
            routing_mode=route.routing_mode if route is not None else "",
            switch_reason=route.switch_reason if route is not None else "",
            step_id=route.step_id if route is not None else "",
            call_id=budget.call_id,
            error_kind=self._enum_value(classification.kind),
            recovery_action=LLMRecoveryAction.FAIL.value,
            attempts_remaining=budget.attempts_remaining,
            cost_remaining_usd=budget.cost_remaining_usd,
            deadline_at=budget.deadline_at,
            budget_guarantee=self._enum_value(admitted.budget_guarantee),
            budget_guarantee_after=self._enum_value(
                admitted.budget_guarantee),
            max_billable_tokens=self._value_int(
                admitted.metadata.get("max_billable_tokens")),
            max_billable_cost_usd=self._value_float(
                admitted.metadata.get("max_billable_cost_usd")),
            price_version=str(
                admitted.metadata.get("price_version", "") or ""),
        ))

    def _record_attempt_metrics(
        self,
        execution: StreamExecution,
        totals: StreamTotals,
        attempt: AttemptState,
    ) -> None:
        finished_at = self._now()
        reservation = self._quota_reservation(attempt.reservation_id)
        if reservation is not None:
            attempt.budget_after = self._enum_value(
                reservation.guarantee_after)
            attempt.overage_tokens = reservation.overage_tokens
            attempt.overage_cost_usd = reservation.overage_cost_usd
            attempt.unknown_hold = reservation.unknown_hold
            if reservation.price_version is not None:
                attempt.price_version = reservation.price_version.version
            if (
                attempt.overage_tokens > 0
                or attempt.overage_cost_usd > 0
            ):
                self._record_budget_event(
                    kind=GatewayRecoveryEventKind.BUDGET_OVERAGE,
                    context=totals.context,
                    attempt_id=attempt.attempt_id,
                    provider=attempt.provider_name,
                    model=totals.observed_model,
                    reservation=reservation,
                    committed=attempt.emitted,
                )
            elif attempt.unknown_hold:
                self._record_budget_event(
                    kind=GatewayRecoveryEventKind.UNKNOWN_HOLD_RETAINED,
                    context=totals.context,
                    attempt_id=attempt.attempt_id,
                    provider=attempt.provider_name,
                    model=totals.observed_model,
                    reservation=reservation,
                    committed=attempt.emitted,
                )
            attempt.actual_cost_usd = reservation.actual_cost_usd
        attempt.cache_tokens = dict(attempt.usage)
        cache_price = (
            reservation.price_version
            if reservation is not None else None
        )
        if cache_price is None:
            cache_price = _catalog_price_version(totals.observed_model)
        (
            cache_savings,
            cache_overhead,
            cache_net_savings,
        ) = self._cache_token_economics(cache_price, attempt.cache_tokens)
        if (
            not attempt.cache_effective_mode
            and (
                int(attempt.cache_tokens.get("cache_read", 0) or 0)
                or int(attempt.cache_tokens.get("cache_creation", 0) or 0)
            )
        ):
            attempt.cache_effective_mode = "reported"
        route = execution.model_route
        retention = attempt.retention
        self._record_attempt(GatewayAttemptMetrics(
            correlation=totals.context.correlation(),
            request_reservation_id=totals.request_reservation_id,
            attempt_id=attempt.attempt_id,
            attempt_index=attempt.index,
            requested_model=totals.request.model,
            provider=attempt.provider_name,
            model=totals.observed_model,
            adapter_version=_adapter_version(attempt.provider),
            usage_source=attempt.usage_source,
            outcome=attempt.outcome,
            started_at=attempt.started_at,
            first_event_at=attempt.first_event_at,
            first_token_at=attempt.first_token_at,
            finished_at=finished_at,
            ttft_ms=_ttft_ms(
                attempt.started_at, attempt.first_token_at),
            max_stream_idle_ms=attempt.max_idle_ms,
            total_duration_ms=(
                finished_at - attempt.started_at) * 1000.0,
            input_tokens=attempt.input_tokens,
            output_tokens=attempt.output_tokens,
            emitted=attempt.emitted,
            error_type=attempt.error_type,
            attempt_reservation_id=attempt.reservation_id,
            settlement_status=attempt.settlement_status,
            logical_model=attempt.routing.endpoint.logical_model,
            logical_version=attempt.routing.endpoint.logical_version,
            model_version=attempt.routing.candidate.model_version,
            endpoint_id=attempt.routing.endpoint.endpoint_id,
            signal_at=attempt.routing.endpoint.signal_at,
            selection_reason=attempt.routing.endpoint.selection_reason,
            signal_source=attempt.routing.endpoint.signal_source,
            model_selection_reason=(
                route.selection_reason if route is not None else ""),
            routing_plan_id=(
                route.routing_plan_id if route is not None else ""),
            routing_plan_version=(
                route.routing_plan_version if route is not None else ""),
            route_tier=route.route_tier if route is not None else "",
            route_decision_id=(
                route.route_decision_id if route is not None else ""),
            route_epoch_id=(
                route.route_epoch_id if route is not None else ""),
            turn_route_key=(
                route.turn_route_key if route is not None else ""),
            cache_epoch=route.cache_epoch if route is not None else "",
            task_family=route.task_family if route is not None else "",
            routing_mode=route.routing_mode if route is not None else "",
            switch_reason=route.switch_reason if route is not None else "",
            step_id=route.step_id if route is not None else "",
            call_id=attempt.call_id,
            error_kind=attempt.error_kind,
            recovery_action=attempt.recovery_action,
            committed=attempt.emitted,
            execution_uncertain=attempt.execution_uncertain,
            attempts_remaining=attempt.attempts_remaining,
            cost_remaining_usd=attempt.cost_remaining_usd,
            deadline_at=attempt.deadline_at,
            request_started_at=totals.started_at,
            response_headers_at=attempt.response_headers_at,
            first_byte_at=attempt.first_byte_at,
            first_generation_at=attempt.first_generation_at,
            normal_finished_at=attempt.normal_finished_at,
            termination=attempt.termination,
            retention_mode=retention.mode,
            content_bytes_seen=retention.content_bytes_seen,
            retained_content_bytes=retention.retained_content_bytes,
            audit_bytes_seen=retention.audit_bytes_seen,
            retained_audit_bytes=retention.retained_audit_bytes,
            peak_buffer_bytes=retention.peak_buffer_bytes,
            content_truncated=retention.content_truncated,
            audit_truncated=retention.audit_truncated,
            budget_guarantee=attempt.budget_guarantee,
            budget_guarantee_after=attempt.budget_after,
            max_billable_tokens=attempt.max_billable_tokens,
            max_billable_cost_usd=attempt.max_billable_cost_usd,
            overage_tokens=attempt.overage_tokens,
            overage_cost_usd=attempt.overage_cost_usd,
            unknown_hold=attempt.unknown_hold,
            price_version=attempt.price_version,
            provider_request_id=attempt.provider_request_id,
            upstream_http_status=attempt.upstream_http_status,
            actual_cost_usd=attempt.actual_cost_usd,
            cache_read_tokens=int(
                attempt.cache_tokens.get("cache_read", 0) or 0),
            cache_creation_tokens=int(
                attempt.cache_tokens.get("cache_creation", 0) or 0),
            cache_requested_mode=attempt.cache_requested_mode,
            cache_effective_mode=attempt.cache_effective_mode,
            cache_fallback=attempt.cache_fallback,
            token_savings_usd=cache_savings,
            creation_overhead_usd=cache_overhead,
            net_token_savings_usd=cache_net_savings,
        ))

    def _record_stream_metrics(self, totals: StreamTotals) -> None:
        finished_at = self._now()
        input_tokens = int(totals.usage.get("input_tokens", 0))
        output_tokens = int(totals.usage.get("output_tokens", 0))
        if totals.usage_source != "provider" and input_tokens == 0:
            input_tokens = max(
                input_tokens, totals.request.estimated_input_tokens)
        self._settle_request(
            totals.context,
            totals.request,
            totals.request_reservation_id,
            tokens=self._billable_tokens(totals.usage),
            usage=totals.usage,
            usage_known=(
                totals.outcome == "completed"
                and totals.usage_source == "provider"
            ),
        )
        reservation = self._quota_reservation(
            totals.request_reservation_id)
        if reservation is not None:
            totals.budget_after = self._enum_value(
                reservation.guarantee_after)
            totals.overage_tokens = reservation.overage_tokens
            totals.overage_cost_usd = reservation.overage_cost_usd
            totals.unknown_hold = reservation.unknown_hold
        self.metrics.record_stream(GatewayStreamMetrics(
            correlation=totals.context.correlation(
                agent_id=totals.context.agent_id or "",
            ),
            provider=totals.observed_provider,
            model=totals.observed_model,
            outcome=totals.outcome,
            started_at=totals.started_at,
            first_event_at=totals.first_event_at,
            first_token_at=totals.first_token_at,
            finished_at=finished_at,
            ttft_ms=_ttft_ms(totals.started_at, totals.first_token_at),
            max_stream_idle_ms=totals.max_idle_ms,
            total_duration_ms=(
                finished_at - totals.started_at) * 1000.0,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            fallback_count=totals.fallback_count,
            emitted_before_error=(
                totals.outcome == "error" and totals.emitted_any),
            error_type=totals.error_type,
            reservation_id=totals.attempt_reservation_id,
            request_reservation_id=totals.request_reservation_id,
            attempt_ids=tuple(totals.attempt_ids),
            request_started_at=totals.started_at,
            response_headers_at=totals.response_headers_at,
            first_byte_at=totals.first_byte_at,
            first_generation_at=totals.first_generation_at,
            normal_finished_at=totals.normal_finished_at,
            termination=totals.termination,
            retention_mode=totals.retention.mode,
            content_bytes_seen=totals.retention.content_bytes_seen,
            retained_content_bytes=totals.retention.retained_content_bytes,
            peak_buffer_bytes=totals.retention.peak_buffer_bytes,
            content_truncated=totals.retention.content_truncated,
            budget_guarantee=totals.budget_guarantee,
            budget_guarantee_after=totals.budget_after,
            max_billable_tokens=totals.max_billable_tokens,
            max_billable_cost_usd=totals.max_billable_cost_usd,
            overage_tokens=totals.overage_tokens,
            overage_cost_usd=totals.overage_cost_usd,
            unknown_hold=totals.unknown_hold,
        ))


__all__ = ["LLMGatewayStreamMetricsMixin"]
