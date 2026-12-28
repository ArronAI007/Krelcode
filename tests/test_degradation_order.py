"""Ordered runtime degradation helpers: model health and feature profiles."""

from __future__ import annotations

from krelcode.contracts.degradation import (
    DEGRADATION_ORDER,
    DegradationLevel,
    apply_feature_degradation,
    feature_degradation_profile,
)
from krelcode.core.settings import GatewaySettings, RuntimeSettings
from krelcode.scheduling.gateway.health import LocalProviderHealth


def test_degradation_levels_are_ordered_from_model_to_fail_closed() -> None:
    assert DEGRADATION_ORDER == (
        DegradationLevel.NORMAL,
        DegradationLevel.MODEL_FALLBACK,
        DegradationLevel.FEATURE_REDUCTION,
        DegradationLevel.HUMAN_APPROVAL,
        DegradationLevel.STALE_CACHE,
        DegradationLevel.FAIL_CLOSED,
    )


def test_feature_degradation_profiles_reduce_optional_capabilities() -> None:
    features = frozenset({"web", "browser", "skills", "code_execution"})
    disabled = frozenset({"custom_tool"})

    normal_features, normal_disabled = apply_feature_degradation(
        "normal", features, disabled)
    assert normal_features == features
    assert normal_disabled == disabled

    reduced_features, reduced_disabled = apply_feature_degradation(
        "reduced", features, disabled)
    assert "code_execution" in reduced_features
    assert "web" not in reduced_features
    assert "browser" not in reduced_features
    assert "web_fetch" in reduced_disabled
    assert "spawn_agent" in reduced_disabled
    assert "read_file" not in reduced_disabled
    assert "custom_tool" in reduced_disabled

    minimal_features, minimal_disabled = apply_feature_degradation(
        "minimal", features, disabled)
    assert "code_execution" not in minimal_features
    assert "web_fetch" in minimal_disabled
    assert "read_file" not in minimal_disabled
    assert feature_degradation_profile("NORMAL").name == "normal"


def test_runtime_and_gateway_degradation_settings_are_parsed() -> None:
    runtime = RuntimeSettings()
    assert runtime.degradation_profile == "normal"
    gateway = GatewaySettings()
    assert gateway.provider_failure_threshold == 3
    assert gateway.provider_cooldown_seconds == 30.0
    assert gateway.provider_latency_threshold_ms == 0.0

    from krelcode.core.settings import Settings
    parsed = Settings.from_config({
        "runtime": {"degradation_profile": "reduced"},
        "gateway": {
            "provider_failure_threshold": 2,
            "provider_cooldown_seconds": 10,
            "provider_latency_threshold_ms": 1500,
        },
    })
    assert parsed.runtime.degradation_profile == "reduced"
    assert parsed.gateway.provider_failure_threshold == 2
    assert parsed.gateway.provider_cooldown_seconds == 10.0
    assert parsed.gateway.provider_latency_threshold_ms == 1500.0

    invalid = Settings.from_config({
        "runtime": {"degradation_profile": "turbo"},
    })
    assert invalid.runtime.degradation_profile == "normal"


def test_provider_health_trips_on_slow_successes_and_recovers() -> None:
    now = [0.0]
    health = LocalProviderHealth(
        failure_threshold=2,
        cooldown_seconds=30.0,
        latency_threshold_ms=1_000.0,
        clock=lambda: now[0],
    )
    health.record_success("primary", latency_ms=1_500.0)
    assert health.is_available("primary") is True
    health.record_success("primary", latency_ms=1_500.0)
    assert health.is_available("primary") is False
    now[0] = 31.0
    assert health.is_available("primary") is True
    health.record_success("primary", latency_ms=200.0)
    assert health.is_available("primary") is True
