"""Configuration parsing for model routing plans and aliases."""

from __future__ import annotations

from typing import Mapping

from krelcode.contracts.gateway_routing import (
    ModelAlias,
    ModelRouteTarget,
)
from krelcode.contracts.gateway_routing_policy import (
    ModelRouteTier,
    ModelRoutingAutonomyPolicy,
    ModelRoutingMode,
    ModelRoutingPlan,
    ModelRoutingProfile,
)
from krelcode.core.errors import ConfigError


def model_routing_mode(
    configured_mode: str | None,
    config: Mapping[str, object],
) -> ModelRoutingMode:
    raw = _mapping(config.get("gateway")).get("model_routing")
    section = raw if isinstance(raw, Mapping) else {}
    plan = section.get("plan")
    has_plan = isinstance(plan, Mapping) and bool(plan.get("profiles"))
    selected = str(
        configured_mode
        or section.get("mode")
        or (
            "shadow"
            if has_plan or section.get("profiles")
            else "off"
        )
    ).strip().lower()
    try:
        return ModelRoutingMode(selected)
    except ValueError as exc:
        raise ConfigError(
            "gateway.model_routing.mode 必须是 off/shadow/enabled") from exc


def build_model_aliases(
    config: Mapping[str, object],
) -> dict[str, ModelAlias]:
    root = _mapping(config.get("llm"))
    raw = root.get("model_aliases")
    if not isinstance(raw, Mapping):
        raw = _mapping(config.get("gateway")).get("model_aliases")
    if not isinstance(raw, Mapping):
        return {}
    output: dict[str, ModelAlias] = {}
    for alias_name, value in raw.items():
        if not isinstance(value, Mapping):
            raise ConfigError(
                f"model_alias {alias_name} 必须是 table")
        targets_raw = value.get("targets")
        if not isinstance(targets_raw, (list, tuple)) or not targets_raw:
            raise ConfigError(
                f"model_alias {alias_name}.targets 不能为空")
        targets = tuple(
            _model_target(item, alias_name)
            for item in targets_raw
        )
        try:
            alias = ModelAlias(
                alias=str(alias_name),
                version=str(value.get("version") or "1"),
                targets=targets,
                minimum_quality_score=float(str(
                    value.get("minimum_quality_score") or 0.0)),
                metadata={
                    **{
                        str(key): item
                        for key, item in value.items()
                        if key not in {
                            "targets", "version", "minimum_quality_score",
                        }
                    },
                },
            )
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        output[alias.alias] = alias
    return output


def build_model_routing_plans(
    config: Mapping[str, object],
    aliases: Mapping[str, ModelAlias],
) -> dict[str, ModelRoutingPlan]:
    gateway = _mapping(config.get("gateway"))
    raw = gateway.get("model_routing")
    if not isinstance(raw, Mapping):
        return {}
    plan_raw = raw.get("plan")
    selected = plan_raw if isinstance(plan_raw, Mapping) else raw
    profiles_raw = selected.get("profiles")
    if profiles_raw is None:
        return {}
    profile_values: list[tuple[str, Mapping[str, object]]] = []
    if isinstance(profiles_raw, Mapping):
        for tier, value in profiles_raw.items():
            if not isinstance(value, Mapping):
                raise ConfigError(
                    f"gateway.model_routing.profiles.{tier} 必须是 table")
            profile_values.append((str(tier), value))
    elif isinstance(profiles_raw, (list, tuple)):
        for value in profiles_raw:
            if not isinstance(value, Mapping):
                raise ConfigError(
                    "gateway.model_routing.profiles 条目必须是 table")
            profile_values.append((str(value.get("tier") or ""), value))
    else:
        raise ConfigError(
            "gateway.model_routing.profiles 必须是 table 或数组")
    profiles = tuple(
        _profile(tier, value, aliases)
        for tier, value in profile_values
    )
    autonomy_raw = selected.get("autonomy")
    autonomy = (
        autonomy_raw if isinstance(autonomy_raw, Mapping) else {}
    )
    try:
        plan = ModelRoutingPlan(
            plan_id=str(selected.get("plan_id") or "coding-default"),
            version=str(selected.get("version") or "1"),
            purpose=str(selected.get("purpose") or "coding"),
            profiles=profiles,
            quality_floor=float(str(
                selected.get("quality_floor") or 0.0)),
            default_tier=str(
                selected.get("default_tier") or "standard"),
            acceptance_contract=_strings(
                selected.get("acceptance_contract")),
            economy_requires_autonomy=bool(
                selected.get("economy_requires_autonomy", True)),
            autonomy_policy=ModelRoutingAutonomyPolicy(
                minimum_scored_steps=int(str(
                    autonomy.get("minimum_scored_steps") or 30)),
                minimum_sessions=int(str(
                    autonomy.get("minimum_sessions") or 3)),
                minimum_score_coverage=float(str(
                    autonomy.get("minimum_score_coverage") or 0.60)),
                promote_acceptable_rate=float(str(
                    autonomy.get("promote_acceptable_rate") or 0.85)),
                revoke_minimum_scored_steps=int(str(
                    autonomy.get("revoke_minimum_scored_steps") or 30)),
                revoke_acceptable_rate=float(str(
                    autonomy.get("revoke_acceptable_rate") or 0.70)),
            ),
            metadata={"source": "gateway.model_routing"},
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(str(exc)) from exc
    return {plan.plan_id: plan}


def routing_provider_targets(
    aliases: Mapping[str, ModelAlias],
) -> dict[str, str]:
    output: dict[str, str] = {}
    for alias in aliases.values():
        for target in alias.targets:
            previous = output.get(target.provider)
            if previous is not None and previous != target.model:
                raise ConfigError(
                    "当前 Gateway 每个 provider 只能绑定一个模型: "
                    f"{target.provider} -> {previous}/{target.model}")
            output[target.provider] = target.model
    return output


def _profile(
    tier: str,
    raw: Mapping[str, object],
    aliases: Mapping[str, ModelAlias],
) -> ModelRoutingProfile:
    try:
        selected_tier = ModelRouteTier(tier)
    except ValueError as exc:
        raise ConfigError(
            f"未知 model routing tier: {tier}") from exc
    alias = str(raw.get("model_alias") or "").strip()
    if alias not in aliases:
        raise ConfigError(
            f"model routing profile {tier} 引用未知 alias: {alias}")
    try:
        return ModelRoutingProfile(
            tier=selected_tier,
            model_alias=alias,
            cost_weight=float(str(raw.get("cost_weight") or 1.0)),
            metadata={
                **{
                    str(key): item for key, item in raw.items()
                    if key not in {"model_alias", "cost_weight"}
                },
            },
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def _model_target(
    raw: object,
    alias_name: object,
) -> ModelRouteTarget:
    if not isinstance(raw, Mapping):
        raise ConfigError(
            f"model_alias {alias_name}.targets 条目必须是 table")
    try:
        return ModelRouteTarget(
            provider=str(raw.get("provider") or ""),
            model=str(raw.get("model") or ""),
            model_version=str(raw.get("model_version") or ""),
            quality_score=float(str(raw.get("quality_score") or 0.0)),
            weight=int(str(raw.get("weight") or 1)),
            enabled=bool(raw.get("enabled", True)),
            metadata={
                **{
                    str(key): item for key, item in raw.items()
                    if key not in {
                        "provider", "model", "model_version",
                        "quality_score", "weight", "enabled",
                    }
                },
            },
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in value if str(item).strip()))


__all__ = [
    "build_model_aliases",
    "build_model_routing_plans",
    "model_routing_mode",
    "routing_provider_targets",
]
