"""Derivations over ``gateway_diagnostics`` contracts."""

from __future__ import annotations

from .gateway_diagnostics import GatewayStageDurations

__all__ = [
    "gateway_stage_durations",
]

def _optional_ms(start: float, end: float) -> float | None:
    if start <= 0 or end <= 0 or end < start:
        return None
    return (end - start) * 1000.0

def gateway_stage_durations(
    *,
    request_started_at: float,
    dispatch_at: float,
    response_headers_at: float,
    first_byte_at: float,
    first_generation_at: float,
    normal_finished_at: float,
    finished_at: float,
) -> GatewayStageDurations:
    return GatewayStageDurations(
        gateway_pre_upstream_ms=_optional_ms(
            request_started_at, dispatch_at),
        upstream_headers_wait_ms=_optional_ms(
            dispatch_at, response_headers_at),
        headers_to_first_byte_ms=_optional_ms(
            response_headers_at, first_byte_at),
        first_byte_to_generation_ms=_optional_ms(
            first_byte_at, first_generation_at),
        generation_ms=_optional_ms(
            first_generation_at, normal_finished_at),
        post_generation_ms=_optional_ms(
            normal_finished_at, finished_at),
    )
