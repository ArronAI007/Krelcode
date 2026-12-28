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
    assert runtime.stale_cache_fallback is False

    from krelcode.core.settings import Settings
    parsed = Settings.from_config({
        "runtime": {
            "degradation_profile": "manual",
            "stale_cache_fallback": True,
        },
    })
    assert parsed.runtime.degradation_profile == "manual"
    assert parsed.runtime.stale_cache_fallback is True
    assert feature_degradation_profile("manual").name == "manual"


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


def test_manual_approval_policy_requires_approval_for_allowed_tool(tmp_path) -> None:
    import asyncio
    from krelcode.contracts.approvals import Decision, deny
    from krelcode.execution.safety.policy import ManualApprovalPolicy

    class Inner:
        def __init__(self, allowed: bool = True) -> None:
            self.allowed = allowed
            self.asked = 0

        async def check(self, tool_call, ctx):
            return Decision(True) if self.allowed else deny("blocked")

        async def _ask(self, tool_call, reason, *, ctx, **kwargs):
            self.asked += 1
            return Decision(True, reason=reason)

    from krelcode.contracts.tool import ToolContext
    from krelcode.core.messages import ToolCall

    inner = Inner(True)
    policy = ManualApprovalPolicy(inner)
    decision = asyncio.run(policy.check(
        ToolCall("call-1", "read_file", {"path": "a.txt"}),
        ToolContext(workspace_root=tmp_path),
    ))
    assert decision.allowed is True
    assert inner.asked == 1

    denied_inner = Inner(False)
    denied = asyncio.run(ManualApprovalPolicy(denied_inner).check(
        ToolCall("call-2", "read_file", {"path": "a.txt"}),
        ToolContext(workspace_root=tmp_path),
    ))
    assert denied.allowed is False
    assert denied_inner.asked == 0


def test_stale_cache_provider_returns_marked_answer_only_after_success() -> None:
    import asyncio
    from krelcode.core.errors import LLMError
    from krelcode.core.messages import Message
    from krelcode.decision.llm.base import (
        ProviderCapabilities,
        StreamFinished,
        TextDelta,
    )
    from krelcode.decision.llm.cache import ResponseCache
    from krelcode.decision.llm.retry import StaleCacheProvider

    class Provider:
        name = "p"
        model = "m"
        capabilities = ProviderCapabilities()

        def __init__(self, script) -> None:
            self.script = list(script)
            self.calls = 0

        async def stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            for event in item:
                yield event

    def success(text: str):
        return (
            TextDelta(text),
            StreamFinished(
                message=Message.assistant(text),
                finish_reason="stop",
                usage={},
            ),
        )

    async def drain(provider, tools=None):
        events = []
        async for event in provider.stream([Message.user("q")], tools):
            events.append(event)
        return events

    now = [0.0]
    cache = ResponseCache(ttl_seconds=10.0, clock=lambda: now[0])
    inner = Provider([
        success("cached answer"),
        LLMError("all providers unavailable"),
        LLMError("all providers unavailable"),
    ])
    provider = StaleCacheProvider(inner, cache)

    first = asyncio.run(drain(provider))
    assert first[-1].message.content == "cached answer"

    second = asyncio.run(drain(provider))
    assert "此结果可能已过期" in second[-1].message.content
    assert "cached answer" in second[-1].message.content

    now[0] = 20.0
    try:
        asyncio.run(drain(provider))
    except LLMError:
        pass
    else:
        raise AssertionError("TTL 过期后不应返回 stale cache")
