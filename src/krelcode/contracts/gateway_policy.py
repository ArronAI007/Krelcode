"""Content-light Gateway policy identity for runtime releases."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

GATEWAY_POLICY_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class GatewayPolicySnapshot:
    model_aliases: Mapping[str, object] = field(default_factory=dict)
    routing_rules: Mapping[str, object] = field(default_factory=dict)
    fallback_chains: Mapping[str, object] = field(default_factory=dict)
    retry_policy: Mapping[str, object] = field(default_factory=dict)
    budget_policy: Mapping[str, object] = field(default_factory=dict)
    tool_schema_digests: Mapping[str, object] = field(default_factory=dict)
    mcp_routing: Mapping[str, object] = field(default_factory=dict)
    adaptive_endpoint_policy: Mapping[str, object] = field(
        default_factory=dict)
    dependency_failure_policy: Mapping[str, object] = field(
        default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)
    schema_version: int = GATEWAY_POLICY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        for name in (
            "model_aliases",
            "routing_rules",
            "fallback_chains",
            "retry_policy",
            "budget_policy",
            "tool_schema_digests",
            "mcp_routing",
            "adaptive_endpoint_policy",
            "dependency_failure_policy",
            "metadata",
        ):
            value = getattr(self, name)
            object.__setattr__(
                self,
                name,
                MappingProxyType(
                    dict(value) if isinstance(value, Mapping) else {}),
            )

    @property
    def policy_hash(self) -> str:
        encoded = json.dumps(
            self.to_dict(include_hash=False),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_dict(self, *, include_hash: bool = True) -> dict[str, object]:
        result: dict[str, object] = {
            "schema_version": self.schema_version,
            "model_aliases": dict(self.model_aliases),
            "routing_rules": dict(self.routing_rules),
            "fallback_chains": dict(self.fallback_chains),
            "retry_policy": dict(self.retry_policy),
            "budget_policy": dict(self.budget_policy),
            "tool_schema_digests": dict(self.tool_schema_digests),
            "mcp_routing": dict(self.mcp_routing),
            "adaptive_endpoint_policy": dict(
                self.adaptive_endpoint_policy),
            "dependency_failure_policy": dict(
                self.dependency_failure_policy),
            "metadata": dict(self.metadata),
        }
        if include_hash:
            result["policy_hash"] = self.policy_hash
        return result


__all__ = ["GATEWAY_POLICY_SCHEMA_VERSION", "GatewayPolicySnapshot"]
