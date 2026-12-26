"""Stable Knowledge/Memory anchors to code-graph entities."""

from __future__ import annotations

from typing import Mapping, Sequence

from krelcode.contracts.ontology import CodeEntityAnchor
from .code_graph import code_entity_id


def parse_code_entity_anchors(
    value: object,
) -> tuple[CodeEntityAnchor, ...]:
    raw_items: Sequence[object]
    if isinstance(value, (str, Mapping)):
        raw_items = (value,)
    elif isinstance(value, (list, tuple)):
        raw_items = tuple(value)
    else:
        return ()
    anchors: dict[str, CodeEntityAnchor] = {}
    for raw in raw_items:
        anchor = _parse_anchor(raw)
        if anchor is not None:
            anchors.setdefault(anchor.entity_id, anchor)
    return tuple(sorted(anchors.values(), key=lambda item: item.entity_id))


def anchors_from_metadata(
    metadata: Mapping[str, object] | None,
) -> tuple[CodeEntityAnchor, ...]:
    if not metadata:
        return ()
    return parse_code_entity_anchors(
        metadata.get("code_entities")
        or metadata.get("code_anchors")
        or ())


def anchors_to_dicts(
    anchors: Sequence[CodeEntityAnchor],
) -> list[dict[str, object]]:
    return [item.to_dict() for item in anchors]


def _parse_anchor(raw: object) -> CodeEntityAnchor | None:
    if isinstance(raw, CodeEntityAnchor):
        return raw
    if isinstance(raw, str):
        return _parse_short_anchor(raw)
    if not isinstance(raw, Mapping):
        return None
    entity_id = str(raw.get("entity_id") or "").strip()
    entity_type = str(raw.get("entity_type") or "").strip()
    source = str(raw.get("source") or raw.get("path") or "").strip()
    qualified_name = str(
        raw.get("qualified_name") or raw.get("name") or "").strip()
    if not entity_id:
        entity_id = _entity_id_for(
            entity_type, source, qualified_name)
    if not entity_id or not entity_type and not source:
        return None
    resolved_type = entity_type or _type_from_id(entity_id)
    return CodeEntityAnchor(
        entity_id=entity_id,
        entity_type=resolved_type,
        source=source,
        line=_int(raw.get("line")),
        confidence=_float(raw.get("confidence"), 1.0),
        basis=str(raw.get("basis") or "declared"),
    )


def _parse_short_anchor(value: str) -> CodeEntityAnchor | None:
    text = str(value or "").strip()
    kind, separator, target = text.partition(":")
    if not separator or kind not in {"module", "symbol", "test"}:
        return None
    source, _, symbol = target.partition("#")
    if not source:
        return None
    entity_type = kind
    entity_id = _entity_id_for(entity_type, source, symbol)
    return CodeEntityAnchor(
        entity_id=entity_id,
        entity_type=entity_type,
        source=source,
        basis="declared-shortform",
    )


def _entity_id_for(
    entity_type: str,
    source: str,
    qualified_name: str,
) -> str:
    kind = str(entity_type or "").strip()
    if kind == "module":
        return code_entity_id("module", source)
    if kind in {"symbol", "test"}:
        return code_entity_id(
            "symbol", source, qualified_name or source)
    return ""


def _type_from_id(entity_id: str) -> str:
    parts = entity_id.split(":")
    return parts[1] if len(parts) > 1 else "unknown"


def _int(value: object) -> int:
    try:
        return max(0, int(str(value or "0")))
    except (TypeError, ValueError):
        return 0


def _float(value: object, default: float) -> float:
    try:
        return max(0.0, min(1.0, float(str(value))))
    except (TypeError, ValueError):
        return default


__all__ = [
    "anchors_from_metadata",
    "anchors_to_dicts",
    "parse_code_entity_anchors",
]
