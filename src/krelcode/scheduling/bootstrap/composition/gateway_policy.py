"""Build the content-light Gateway policy identity for release manifests."""

from __future__ import annotations

from typing import Mapping

from krelcode.contracts.gateway_policy import GatewayPolicySnapshot
from krelcode.observability.models import stable_hash


def build_gateway_policy_snapshot(
    llm: object,
    registry: object,
    config: Mapping[str, object] | None,
    *,
    enterprise_mode: bool = False,
) -> GatewayPolicySnapshot:
    """Build the release-manifest policy identity from explicit components.

    The provider and tool registry are passed directly: composition must not
    reach into a live Agent loop through attribute probing, because that
    bypasses the typed runtime state view.
    """
    root = config if isinstance(config, Mapping) else {}
    gateway_config = _mapping(root.get("gateway"))
    llm_config = _mapping(root.get("llm"))
    runtime_config = _mapping(root.get("runtime"))
    aliases = _model_aliases(
        getattr(llm, "model_aliases", None)
    ) or _mapping(llm_config.get("model_aliases")
                 or gateway_config.get("model_aliases"))
    routes = _mapping(
        getattr(llm, "routes", None)
        or llm_config.get("routes")
        or gateway_config.get("routes")
    )
    fallback = _fallback_chains(llm)
    retry: dict[str, object] = {
        key: runtime_config[key]
        for key in (
            "retry_attempts",
            "retry_backoff_seconds",
            "retry_on_failure",
            "retry_on_timeout",
        )
        if key in runtime_config
    }
    retry.update({
        key: getattr(llm, key)
        for key in ("max_total_attempts", "max_attempts_per_target")
        if getattr(llm, key, None) is not None
    })
    budget = {
        section: {
            key: value
            for key, value in _mapping(root.get(section)).items()
            if key in {
                "max_tokens", "max_cost_usd", "max_output_tokens",
                "max_requests_per_minute", "max_tokens_per_minute",
                "max_concurrent", "budget_guarantee",
            }
        }
        for section in ("budget", "gateway_budget")
        if _mapping(root.get(section))
    }
    schemas: dict[str, object] = {}
    prompt_entries = getattr(registry, "prompt_entries", None)
    if callable(prompt_entries):
        for _tool, _descriptor, prompt_spec in prompt_entries():
            schemas[str(prompt_spec.name)] = {
                "version": str(getattr(prompt_spec, "version", "") or ""),
                "schema_hash": stable_hash(dict(prompt_spec.parameters)),
            }
    adaptive = _mapping(gateway_config.get("adaptive_endpoint_selection"))
    signal_values = adaptive.get("signals")
    adaptive = {
        "enabled": bool(adaptive.get("enabled", False)),
        "scope": "authorized_route_candidates_only",
        "may_expand_models": False,
        "may_change_data_region": False,
        "may_change_tool_scope": False,
        "may_change_budget_scope": False,
        "signals": (
            list(signal_values)
            if isinstance(signal_values, (list, tuple))
            else ["success_rate", "latency", "failures"]
        ),
    }
    dependency_policy = {
        "profile": str(
            gateway_config.get("dependency_policy")
            or ("strict" if enterprise_mode else "best_effort")),
        "observability_failure": "continue_with_evidence",
        "metrics_failure": "continue_with_evidence",
        "derived_view_failure": "read_authoritative_only",
        "authentication_failure": "fail_closed",
    }
    mcp_routing = {
        "server_names": sorted(
            str(name) for name in _mapping(
                root.get("mcp")
                if isinstance(root.get("mcp"), Mapping)
                else gateway_config.get("mcp_servers")
            ) if str(name)
        ),
        "mode": str(gateway_config.get("mcp_routing_mode") or "gateway"),
    }
    routing_plans = getattr(llm, "model_routing_plans", None)
    routing_mode = getattr(llm, "routing_mode", "off")
    model_routing = {
        "mode": str(getattr(routing_mode, "value", routing_mode) or "off"),
        "plan_ids": sorted(
            str(item) for item in routing_plans
        ) if isinstance(routing_plans, Mapping) else [],
        "plans_digest": (
            stable_hash({
                str(key): (
                    value.to_dict()
                    if hasattr(value, "to_dict") else str(value)
                )
                for key, value in routing_plans.items()
            })
            if isinstance(routing_plans, Mapping) else ""
        ),
    }
    return GatewayPolicySnapshot(
        model_aliases=aliases,
        routing_rules=routes,
        fallback_chains=fallback,
        retry_policy=retry,
        budget_policy=budget,
        tool_schema_digests=schemas,
        mcp_routing=mcp_routing,
        adaptive_endpoint_policy=adaptive,
        dependency_failure_policy=dependency_policy,
        metadata={
            "source": "runtime-composition",
            "content_light": True,
            "provider": str(getattr(llm, "name", "") or ""),
            "model": str(getattr(llm, "model", "") or ""),
            "model_routing": model_routing,
        },
    )


def _model_aliases(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    output: dict[str, object] = {}
    for key, alias in value.items():
        record = alias if isinstance(alias, Mapping) else {}
        name = str(
            getattr(alias, "alias", record.get("alias") or key) or "")
        if not name:
            continue
        targets = (
            getattr(alias, "targets", None)
            or record.get("targets")
            or ()
        )
        output[name] = {
            "version": str(
                getattr(alias, "version", record.get("version", "")) or ""),
            "minimum_quality_score": float(
                getattr(
                    alias,
                    "minimum_quality_score",
                    record.get("minimum_quality_score", 0.0),
                ) or 0.0),
            "targets": [
                {
                    "provider": str(
                        getattr(
                            target,
                            "provider",
                            target.get("provider", "")
                            if isinstance(target, Mapping) else "",
                        ) or ""),
                    "model": str(
                        getattr(
                            target,
                            "model",
                            target.get("model", "")
                            if isinstance(target, Mapping) else "",
                        ) or ""),
                    "model_version": str(
                        getattr(
                            target,
                            "model_version",
                            target.get("model_version", "")
                            if isinstance(target, Mapping) else "",
                        ) or ""),
                    "quality_score": float(
                        getattr(
                            target,
                            "quality_score",
                            target.get("quality_score", 0.0)
                            if isinstance(target, Mapping) else 0.0,
                        ) or 0.0),
                    "weight": int(
                        getattr(
                            target,
                            "weight",
                            target.get("weight", 1)
                            if isinstance(target, Mapping) else 1,
                        ) or 1),
                    "enabled": bool(
                        getattr(
                            target,
                            "enabled",
                            target.get("enabled", True)
                            if isinstance(target, Mapping) else True,
                        )),
                }
                for target in (targets or ())
                if isinstance(target, Mapping)
                or hasattr(target, "provider")
            ],
        }
    return output


def _fallback_chains(llm: object) -> dict[str, object]:
    raw = getattr(llm, "_fallback_config", None)
    if isinstance(raw, Mapping):
        return {
            str(key): (
                list(value)
                if isinstance(value, (list, tuple))
                else [str(value)]
                if value else []
            )
            for key, value in raw.items()
        }
    fallback = getattr(llm, "fallback_providers", None)
    if isinstance(fallback, (list, tuple)):
        return {"*": [str(item) for item in fallback]}
    return {}


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = ["build_gateway_policy_snapshot"]
