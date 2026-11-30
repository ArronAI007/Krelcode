"""Configuration helpers for task-independent prewarm pools."""

from __future__ import annotations

from typing import Mapping, Sequence

from ...contracts.capacity import PrewarmPoolSpec
from ...contracts.environment_template import (
    EnvironmentTemplateManifest,
    EnvironmentTemplateRegistryPort,
)
from .pool import EnvironmentPool


def configure_prewarm_pools(
    pool: EnvironmentPool,
    registry: EnvironmentTemplateRegistryPort,
    entries: Sequence[object],
) -> tuple[PrewarmPoolSpec, ...]:
    configured: list[PrewarmPoolSpec] = []
    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        template_id = str(raw.get("template_id") or "").strip()
        version = str(raw.get("version") or "").strip()
        if not template_id or not version:
            continue
        template = registry.get(template_id, version)
        if template is None or str(
            getattr(template.status, "value", template.status)
        ) != "published":
            continue
        spec = _spec(raw, template)
        pool.configure_prewarm(template, spec)
        configured.append(spec)
    return tuple(configured)


def _spec(
    raw: Mapping[str, object],
    template: EnvironmentTemplateManifest,
) -> PrewarmPoolSpec:
    return PrewarmPoolSpec(
        template_id=template.template_id,
        version=template.version,
        digest=str(raw.get("digest") or template.digest),
        contract_digest=str(
            raw.get("contract_digest") or template.contract.digest),
        min_ready=_int(raw.get("min_ready"), 0),
        max_ready=_int(raw.get("max_ready"), 2),
        idle_ttl=_float(raw.get("idle_ttl"), 300.0),
        target_utilization=_float(raw.get("target_utilization"), 0.7),
        replenish_interval=_float(raw.get("replenish_interval"), 15.0),
        metadata={
            "configured": True,
        },
    )


def _int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


__all__ = ["configure_prewarm_pools"]
