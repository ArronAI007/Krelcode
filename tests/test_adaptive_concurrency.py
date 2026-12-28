"""P3 adaptive provider concurrency (AIMD) and gateway wiring."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from krelcode.core.errors import LLMHTTPError, LLMErrorKind
from krelcode.core.messages import Message
from krelcode.scheduling.bootstrap.composition.providers import (
    build_adaptive_concurrency,
    build_gateway_quota,
    build_llm,
)
from krelcode.scheduling.bootstrap.parser import build_parser
from krelcode.scheduling.gateway.health import LocalProviderHealth
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.quota import InMemoryTenantQuota
from krelcode.scheduling.gateway.quota_models import (
    AdaptiveConcurrencyLimiter,
)


def test_aimd_decreases_on_rate_limit_and_timeout_and_recovers() -> None:
    limiter = AdaptiveConcurrencyLimiter(
        min_concurrency=1,
        initial_concurrency=4,
        max_concurrency=8,
        increase_after_successes=2,
        decrease_factor=0.5,
    )
    assert limiter.effective_limit("p") == 4
    for _ in range(4):
        assert limiter.try_acquire("p") is True
    assert limiter.try_acquire("p") is False
    assert limiter.snapshot("p")["congestion_rejections"] == 1
    for _ in range(4):
        limiter.release("p")
    assert limiter.snapshot("p")["active"] == 0

    limiter.record_failure("p", error_kind="rate_limited")
    assert limiter.effective_limit("p") == 2
    limiter.record_failure("p", error_kind="timeout")
    assert limiter.effective_limit("p") == 1
    limiter.record_failure("p", error_kind="auth")
    assert limiter.effective_limit("p") == 1

    limiter.record_success("p", latency_ms=20.0)
    assert limiter.effective_limit("p") == 1
    limiter.record_success("p", latency_ms=40.0)
    assert limiter.effective_limit("p") == 2
    snapshot = limiter.snapshot("p")
    assert snapshot["rate_limit_events"] == 1
    assert snapshot["timeout_events"] == 1
    assert snapshot["error_events"] == 3
    assert snapshot["successes"] == 2
    assert snapshot["avg_latency_ms"] == 30.0


def test_adaptive_limiter_disabled_never_blocks() -> None:
    limiter = AdaptiveConcurrencyLimiter(
        enabled=False, initial_concurrency=1, max_concurrency=4)
    assert limiter.try_acquire("p") is True
    assert limiter.effective_limit("p") == 4
    limiter.record_failure("p", error_kind="rate_limited")
    assert limiter.effective_limit("p") == 4


def test_provider_health_feeds_adaptive_limiter() -> None:
    limiter = AdaptiveConcurrencyLimiter(
        min_concurrency=1,
        initial_concurrency=4,
        max_concurrency=8,
        increase_after_successes=1,
    )
    health = LocalProviderHealth(
        failure_threshold=10,
        adaptive_limiter=limiter,
    )
    health.record_failure("primary", LLMHTTPError(429, "slow down"))
    assert health.adaptive_effective_limit("primary") == 2
    snap = health.adaptive_snapshot("primary")
    assert snap["rate_limit_events"] == 1
    health.record_success("primary", latency_ms=50.0)
    assert health.adaptive_effective_limit("primary") == 3
    assert health.adaptive_snapshot("primary")["avg_latency_ms"] == 50.0


def test_quota_enforces_shared_adaptive_concurrency_and_releases() -> None:
    limiter = AdaptiveConcurrencyLimiter(
        min_concurrency=1,
        initial_concurrency=1,
        max_concurrency=4,
        increase_after_successes=1,
    )
    quota = build_gateway_quota(
        {
            "gateway": {
                "quota": {
                    "max_concurrent": 8,
                    "max_requests_per_minute": 100,
                    "max_tokens_per_minute": 100_000,
                    "provider_max_requests_per_minute": 0,
                },
            },
        },
        adaptive_limiter=limiter,
    )
    assert isinstance(quota, InMemoryTenantQuota)
    assert quota.adaptive_limiter is limiter
    first = quota.begin_request(
        "local", request_id="r1", estimated_tokens=10, provider="primary")
    with pytest.raises(Exception) as denied:
        quota.begin_request(
            "local", request_id="r2", estimated_tokens=10,
            provider="primary")
    decision = getattr(denied.value, "decision", None)
    assert decision is not None
    assert decision.route == "quota:adaptive_concurrency"
    assert decision.metadata["provider"] == "primary"
    assert decision.metadata["effective_limit"] == 1

    quota.settle_request(
        first.reservation_id, tokens=10, cost_usd=0.0, usage_known=True)
    assert quota.adaptive_concurrency_snapshot("primary")["active"] == 0

    limiter.record_success("primary", latency_ms=10.0)
    assert limiter.effective_limit("primary") == 2
    third = quota.begin_request(
        "local", request_id="r3", estimated_tokens=10, provider="primary")
    fourth = quota.begin_request(
        "local", request_id="r4", estimated_tokens=10, provider="primary")
    with pytest.raises(Exception):
        quota.begin_request(
            "local", request_id="r5", estimated_tokens=10,
            provider="primary")
    quota.settle_request(
        third.reservation_id, tokens=10, cost_usd=0.0, usage_known=True)
    quota.settle_request(
        fourth.reservation_id, tokens=10, cost_usd=0.0, usage_known=True)
    assert quota.adaptive_concurrency_snapshot("primary")["active"] == 0


def test_build_llm_shares_adaptive_limiter_between_quota_and_health() -> None:
    config = {
        "gateway": {
            "quota": {
                "adaptive_initial_concurrency": 1,
                "adaptive_max_concurrency": 3,
            },
        },
    }
    parser = build_parser()
    args = parser.parse_args(["--provider", "openai"])
    llm = build_llm(args, config)
    assert isinstance(llm, LLMGateway)
    assert isinstance(llm.quota, InMemoryTenantQuota)
    assert isinstance(llm.health, LocalProviderHealth)
    assert llm.quota.adaptive_limiter is llm.health.adaptive_limiter
    assert llm.health.adaptive_effective_limit("openai") == 1
    assert isinstance(
        build_adaptive_concurrency(config), AdaptiveConcurrencyLimiter)
