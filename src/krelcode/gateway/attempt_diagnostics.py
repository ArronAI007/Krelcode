"""Derived model-attempt stages, failure origins and governance metrics."""

from __future__ import annotations

from ..contracts.gateway import (
    GatewayAttemptMetrics,
    GatewayDecision,
    GatewayLayer,
)
from ..contracts.gateway_diagnostics import (
    GatewayDecisionObservation,
    GatewayDecisionStage,
    GatewayFailureOrigin,
    GatewayStageDurations,
    gateway_stage_durations,
)


def attempt_stage_durations(
    attempt: GatewayAttemptMetrics,
) -> GatewayStageDurations:
    stages = gateway_stage_durations(
        request_started_at=attempt.request_started_at,
        dispatch_at=attempt.started_at,
        response_headers_at=attempt.response_headers_at,
        first_byte_at=attempt.first_byte_at,
        first_generation_at=attempt.first_generation_at,
        normal_finished_at=attempt.normal_finished_at,
        finished_at=attempt.finished_at,
    )
    if attempt.attempt_index > 0:
        return GatewayStageDurations(
            gateway_pre_upstream_ms=None,
            upstream_headers_wait_ms=stages.upstream_headers_wait_ms,
            headers_to_first_byte_ms=stages.headers_to_first_byte_ms,
            first_byte_to_generation_ms=stages.first_byte_to_generation_ms,
            generation_ms=stages.generation_ms,
            post_generation_ms=stages.post_generation_ms,
        )
    return stages


def attempt_failure_origin(
    attempt: GatewayAttemptMetrics,
) -> GatewayFailureOrigin:
    if attempt.outcome == "completed":
        return GatewayFailureOrigin.COMPLETED
    termination = str(attempt.termination or "").lower()
    if "cancel" in termination:
        return GatewayFailureOrigin.CLIENT_CANCEL
    if attempt.outcome == "denied":
        return GatewayFailureOrigin.ADMISSION
    if attempt.upstream_http_status >= 400:
        return GatewayFailureOrigin.UPSTREAM_HTTP
    if attempt.response_headers_at > 0:
        return GatewayFailureOrigin.UPSTREAM_STREAM
    if attempt.first_byte_at > 0 or attempt.emitted:
        return GatewayFailureOrigin.UPSTREAM_STREAM
    if "http" in str(attempt.error_type or "").lower():
        return GatewayFailureOrigin.UPSTREAM_HTTP
    if (
        attempt.response_headers_at <= 0
        and attempt.first_byte_at <= 0
        and attempt.finished_at > 0
    ):
        return GatewayFailureOrigin.UPSTREAM_CONNECT
    if attempt.error_type:
        return GatewayFailureOrigin.GATEWAY_ADAPTER
    return GatewayFailureOrigin.UNKNOWN


def gateway_decision_observation(
    layer: GatewayLayer | str,
    action: str,
    decision: GatewayDecision,
    *,
    provider: str = "",
    model: str = "",
    route_id: str = "",
) -> GatewayDecisionObservation | None:
    normalized = str(action or "").strip().lower()
    selected_layer = GatewayLayer(layer)
    if "identity" in normalized or "auth" in normalized:
        stage = GatewayDecisionStage.AUTHENTICATION
    elif "depend" in normalized:
        stage = GatewayDecisionStage.DEPENDENCY
    elif "protocol" in normalized:
        stage = GatewayDecisionStage.PROTOCOL
    elif "admit" in normalized or "quota" in normalized:
        stage = GatewayDecisionStage.QUOTA
    elif "route" in normalized:
        stage = GatewayDecisionStage.ROUTING
    elif "deny" in normalized:
        stage = GatewayDecisionStage.POLICY
    else:
        return None
    return GatewayDecisionObservation(
        stage=stage,
        result="allow" if decision.allowed else "deny",
        action=normalized,
        reason_code=_reason_code(decision.reason),
        layer=selected_layer.value,
        provider=provider,
        model=model,
        route_id=route_id or decision.route,
    )


def record_gateway_decision(
    metrics: object,
    layer: GatewayLayer | str,
    action: str,
    decision: GatewayDecision,
    *,
    provider: str = "",
    model: str = "",
    route_id: str = "",
) -> None:
    recorder = getattr(metrics, "record_decision", None)
    if not callable(recorder):
        return
    observation = gateway_decision_observation(
        layer,
        action,
        decision,
        provider=provider,
        model=model,
        route_id=route_id,
    )
    if observation is None:
        return
    try:
        recorder(observation)
    except Exception:
        return


def _reason_code(reason: str) -> str:
    normalized = str(reason or "").strip().lower()
    if not normalized:
        return ""
    for marker, code in (
        ("auth", "authentication"),
        ("identity", "identity"),
        ("permission", "permission"),
        ("policy", "policy"),
        ("quota", "quota"),
        ("budget", "budget"),
        ("route", "route"),
        ("protocol", "protocol"),
        ("dependency", "dependency"),
    ):
        if marker in normalized:
            return code
    return "other"


__all__ = [
    "attempt_failure_origin",
    "attempt_stage_durations",
    "gateway_decision_observation",
    "record_gateway_decision",
]
