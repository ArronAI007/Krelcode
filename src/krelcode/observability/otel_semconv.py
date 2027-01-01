"""Pinned mapping from Krelcode metrics to OpenTelemetry GenAI attributes."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

from ..contracts.agent_semantics import (
    AgentSemanticKind,
    AgentSemanticSpan,
    AgentSemanticStatus,
    semantic_kind_role,
)
from ..contracts.observability_metrics import MetricObservation

OTEL_GENAI_MAPPING_VERSION = "krelcode-otel-genai-development-v1"
OTEL_SEMCONV_STATUS = "development"

_METRIC_NAMES = {
    "krelcode.scheduling.gateway.attempt.duration": (
        "gen_ai.client.operation.duration", "s", 0.001),
    "krelcode.scheduling.gateway.input_tokens": (
        "gen_ai.client.token.usage", "token", 1.0),
    "krelcode.scheduling.gateway.output_tokens": (
        "gen_ai.client.token.usage", "token", 1.0),
    "krelcode.scheduling.gateway.tpot": (
        "krelcode.scheduling.gateway.tpot", "ms", 1.0),
    "krelcode.scheduling.gateway.output_tokens_per_second": (
        "krelcode.scheduling.gateway.output_tokens_per_second", "token/s", 1.0),
    "krelcode.scheduling.gateway.infrastructure.active_connections": (
        "krelcode.scheduling.gateway.infrastructure.active_connections", "1", 1.0),
    "krelcode.scheduling.gateway.infrastructure.connection_wait": (
        "krelcode.scheduling.gateway.infrastructure.connection_wait", "ms", 1.0),
    "krelcode.scheduling.gateway.infrastructure.requests_running": (
        "krelcode.scheduling.gateway.infrastructure.requests_running", "1", 1.0),
}

_LABEL_NAMES = {
    "layer": "krelcode.scheduling.gateway.layer",
    "provider": "gen_ai.provider.name",
    "logical_model": "gen_ai.request.model",
    "model_version": "gen_ai.response.model",
    "route_id": "krelcode.scheduling.gateway.route_id",
    "endpoint_id": "krelcode.scheduling.gateway.endpoint_id",
    "outcome": "krelcode.scheduling.gateway.outcome",
    "error_kind": "error.type",
    "termination": "krelcode.scheduling.gateway.termination",
    "usage_source": "krelcode.usage.source",
    "settlement_status": "krelcode.usage.settlement_status",
    "reason": "krelcode.reason",
    "kind": "krelcode.kind",
    "tool_name": "gen_ai.tool.name",
    "runtime": "krelcode.scheduling.runtime",
    "outcome": "krelcode.outcome",
    "error_class": "error.type",
    "termination": "krelcode.process.termination",
    "exit_class": "krelcode.process.exit_class",
    "backend": "krelcode.environment.backend",
    "action": "krelcode.environment.action",
    "phase": "krelcode.environment.phase",
    "state": "krelcode.environment.state",
}


@dataclass(frozen=True)
class OTelMappedMetric:
    name: str
    value: float
    unit: str
    attributes: Mapping[str, str] = field(default_factory=dict)
    mapping_version: str = OTEL_GENAI_MAPPING_VERSION
    semconv_status: str = OTEL_SEMCONV_STATUS

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "attributes", MappingProxyType(dict(self.attributes)))

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "value": self.value,
            "unit": self.unit,
            "attributes": dict(self.attributes),
            "mapping_version": self.mapping_version,
            "semconv_status": self.semconv_status,
        }


class OTelSemanticMapper:
    """Map one validated observation without importing the OTel SDK."""

    version = OTEL_GENAI_MAPPING_VERSION

    def map(self, observation: MetricObservation) -> OTelMappedMetric:
        metric_name, unit, scale = _METRIC_NAMES.get(
            observation.name,
            (
                "krelcode." + observation.name.removeprefix("krelcode."),
                "ms" if observation.buckets else "1",
                1.0,
            ),
        )
        attributes = {
            _LABEL_NAMES.get(key, "krelcode." + key): value
            for key, value in observation.labels.items()
        }
        if observation.name == "krelcode.scheduling.gateway.input_tokens":
            attributes["gen_ai.token.type"] = "input"
        elif observation.name == "krelcode.scheduling.gateway.output_tokens":
            attributes["gen_ai.token.type"] = "output"
        elif (
            observation.name.startswith("krelcode.scheduling.gateway.")
            and "gen_ai.operation.name" not in attributes
        ):
            attributes["gen_ai.operation.name"] = "chat"
        return OTelMappedMetric(
            name=metric_name,
            value=observation.value * scale,
            unit=unit,
            attributes=attributes,
        )

    def manifest(self) -> Mapping[str, object]:
        payload = {
            "mapping_version": OTEL_GENAI_MAPPING_VERSION,
            "semconv_status": OTEL_SEMCONV_STATUS,
            "metrics": {
                key: {
                    "name": value[0],
                    "unit": value[1],
                    "scale": value[2],
                }
                for key, value in _METRIC_NAMES.items()
            },
            "labels": dict(_LABEL_NAMES),
            "ids_as_metric_labels": False,
        }
        payload["mapping_hash"] = hashlib.sha256(
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return MappingProxyType(payload)

    def map_span(self, span: AgentSemanticSpan, health: Mapping[str, object] | None = None) -> Mapping[str, object]:
        kind = AgentSemanticKind(span.kind)
        name = {
            AgentSemanticKind.RUN: "run",
            AgentSemanticKind.ENTRY: "entry",
            AgentSemanticKind.AGENT: "invoke_agent",
            AgentSemanticKind.WORKFLOW: "invoke_workflow",
            AgentSemanticKind.STEP: "agent.step",
            AgentSemanticKind.LLM: "chat",
            AgentSemanticKind.RETRIEVAL: "retrieve",
            AgentSemanticKind.MEMORY: "memory",
            AgentSemanticKind.TOOL: "execute_tool",
            AgentSemanticKind.INFRASTRUCTURE: "infrastructure",
            AgentSemanticKind.GUARDRAIL: "guardrail",
            AgentSemanticKind.COMPACTION: "compaction",
            AgentSemanticKind.HITL: "human_in_the_loop",
            AgentSemanticKind.INTERRUPT: "interrupt",
        }[kind]
        attributes = {
            "krelcode.semantic.kind": kind.value,
            "krelcode.semantic.role": semantic_kind_role(kind).value,
            "krelcode.semantic.status": AgentSemanticStatus(
                span.status).value,
            "gen_ai.operation.name": name,
        }
        if span.subtype:
            attributes["krelcode.semantic.subtype"] = span.subtype
        if isinstance(health, Mapping):
            for key, attr in (
                ("score", "health_score"), ("grade", "health_grade"),
                ("severity", "health_severity"),
            ):
                value = health.get(key)
                if value not in (None, ""):
                    attributes[f"krelcode.semantic.{attr}"] = str(value)
        for key in ("agent_id", "agent_role", "model", "provider", "tool_name"):
            value = span.attributes.get(key)
            if value not in (None, ""):
                attributes[f"krelcode.semantic.{key}"] = str(value)
        if kind is AgentSemanticKind.MEMORY:
            for key in (
                "source", "confidence", "ttl_seconds", "valid_to",
                "expires_at", "read_kind", "result_count", "memory_id",
                "candidate_id", "scope", "action", "operation",
                "request_hash", "principal_id", "tokens", "retrieval_ms",
                "status", "deletion_id",
            ):
                value = span.attributes.get(key)
                if isinstance(value, (str, int, float, bool)) and value != "":
                    attributes[f"krelcode.memory.{key}"] = str(value)
            manifest = span.attributes.get("deletion_manifest")
            if isinstance(manifest, Mapping):
                for key in ("deletion_id", "mode", "status"):
                    value = manifest.get(key)
                    if value not in (None, ""):
                        attributes[f"krelcode.memory.deletion.{key}"] = str(value)
        return MappingProxyType({
            "name": span.name,
            "kind": kind.value,
            "status": AgentSemanticStatus(span.status).value,
            "started_at": span.started_at,
            "ended_at": span.ended_at,
            "trace_id": span.trace_id,
            "span_id": span.span_id,
            "parent_span_id": span.parent_span_id,
            "attributes": attributes,
        })


__all__ = [
    "OTEL_GENAI_MAPPING_VERSION",
    "OTEL_SEMCONV_STATUS",
    "OTelMappedMetric",
    "OTelSemanticMapper",
]
