"""Model-routing configuration and default Gateway composition."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from krelcode.scheduling.bootstrap.composition.model_routing import build_model_aliases, build_model_routing_plans, model_routing_mode
from krelcode.scheduling.bootstrap.composition.providers import build_llm
from krelcode.scheduling.bootstrap.parser import build_parser
from krelcode.contracts.gateway_routing_policy import (
    ModelRoutingMode,
)
from krelcode.core.errors import ConfigError
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.decision.llm.registry import ProviderSettings


def _config(*, mode: str | None = "shadow") -> dict[str, object]:
    routing: dict[str, object] = {
        "plan_id": "coding-default",
        "version": "1",
        "purpose": "coding",
        "quality_floor": 0.8,
        "profiles": {
            "economy": {
                "model_alias": "coding-economy",
                "cost_weight": 0.2,
            },
            "standard": {
                "model_alias": "coding-standard",
                "cost_weight": 1.0,
            },
            "premium": {
                "model_alias": "coding-premium",
                "cost_weight": 4.0,
            },
        },
    }
    if mode is not None:
        routing["mode"] = mode
    return {
        "default_provider": "openai",
        "llm": {
            "model_aliases": {
                "coding-economy": {
                    "version": "1",
                    "minimum_quality_score": 0.8,
                    "targets": [{
                        "provider": "anthropic",
                        "model": "economy-model",
                        "quality_score": 0.84,
                    }],
                },
                "coding-standard": {
                    "version": "1",
                    "minimum_quality_score": 0.8,
                    "targets": [{
                        "provider": "gemini",
                        "model": "standard-model",
                        "quality_score": 0.92,
                    }],
                },
                "coding-premium": {
                    "version": "1",
                    "minimum_quality_score": 0.8,
                    "targets": [{
                        "provider": "mock",
                        "model": "premium-model",
                        "quality_score": 0.98,
                    }],
                },
            },
        },
        "gateway": {"model_routing": routing},
    }


class FakeProvider:
    def __init__(self, name: str, model: str) -> None:
        self.name = name
        self.model = model
        self.api_key = None


def _settings(
    *,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    config: dict[str, object] | None = None,
) -> ProviderSettings:
    name = str(provider or "openai")
    return ProviderSettings(
        provider=name,
        model=str(model or f"{name}-primary"),
    )


def _provider(settings: ProviderSettings, **kwargs: object) -> FakeProvider:
    return FakeProvider(
        settings.provider,
        str(settings.model or f"{settings.provider}-primary"),
    )


def test_model_routing_mode_defaults_and_cli_override() -> None:
    assert model_routing_mode(None, {}) is ModelRoutingMode.OFF
    assert model_routing_mode(
        None, _config(mode=None)) is ModelRoutingMode.SHADOW
    assert model_routing_mode(
        "enabled", _config(mode="off")) is ModelRoutingMode.ENABLED
    assert build_parser().parse_args(
        ["--model-routing", "shadow"]).model_routing == "shadow"


def test_model_routing_config_builds_alias_and_plan() -> None:
    config = _config()
    aliases = build_model_aliases(config)
    plans = build_model_routing_plans(config, aliases)
    plan = plans["coding-default"]

    assert sorted(aliases) == [
        "coding-economy",
        "coding-premium",
        "coding-standard",
    ]
    assert plan.profile("economy") is not None
    assert plan.profile("economy").cost_weight == 0.2
    assert plan.quality_floor == 0.8


def test_build_llm_off_shadow_and_enabled_modes() -> None:
    args = SimpleNamespace(
        provider="openai",
        model=None,
        base_url=None,
        retries=0,
        mock=False,
        model_routing=None,
    )
    off = build_llm(
        args,
        _config(mode="off"),
        settings_factory=_settings,
        provider_factory=_provider,
    )
    shadow = build_llm(
        args,
        _config(mode="shadow"),
        settings_factory=_settings,
        provider_factory=_provider,
    )
    enabled = build_llm(
        args,
        _config(mode="enabled"),
        settings_factory=_settings,
        provider_factory=_provider,
    )

    assert isinstance(off, LLMGateway)
    assert off.routing_mode is ModelRoutingMode.OFF
    assert set(off.providers) == {"openai"}
    assert isinstance(shadow, LLMGateway)
    assert shadow.routing_mode is ModelRoutingMode.SHADOW
    assert isinstance(enabled, LLMGateway)
    assert enabled.routing_mode is ModelRoutingMode.ENABLED
    assert set(shadow.providers) == {
        "openai", "anthropic", "gemini", "mock"}


def test_configured_routing_requires_complete_aliases() -> None:
    config = _config()
    config["llm"]["model_aliases"]["coding-economy"]["targets"][0][
        "provider"] = ""

    with pytest.raises(ConfigError, match="provider 不能为空"):
        build_model_aliases(config)
