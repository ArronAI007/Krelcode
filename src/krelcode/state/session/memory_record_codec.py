"""Deserialize authoritative scoped memory records with bounded sanitization."""

from __future__ import annotations

import json
from typing import Mapping

from krelcode.contracts.asset import AssetEnvelope
from krelcode.contracts.state_objects import StateObjectStatus
from krelcode.core.redact import SecretRedactor
from .memory_base import MemoryStoreBase
from .memory_models import (
    MAX_TOPIC_CHARS,
    MAX_WHY_CHARS,
    MemoryEntry,
    MemoryKind,
    MemoryScope,
    MemoryType,
    coerce_memory_kind,
    coerce_memory_type,
)
from .memory_utils import sanitize_memory_text


class MemoryStoreRecordMixin(MemoryStoreBase):
    def _load_scope(
        self,
        scope: MemoryScope,
        *,
        include_tombstoned: bool = False,
    ) -> list[MemoryEntry]:
        path = self.scope_path(scope)
        if path is None:
            return list(self._session_entries)
        if not self._safe_scope_path(scope, path):
            return []
        if not path.is_file():
            return []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        entries: list[MemoryEntry] = []
        for line_number, line in enumerate(lines):
            try:
                payload = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            text = payload.get("text")
            created_at = payload.get("created_at", "")
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                safe_text = self._sanitize(text)
            except ValueError:
                continue
            raw_tags = payload.get("tags")
            tags = tuple(
                tag for raw in (
                    raw_tags if isinstance(raw_tags, list) else ())
                if (tag := self._sanitize_tag(raw))
            )
            raw_metadata = payload.get("metadata")
            sanitized_metadata = (
                self._sanitize_metadata(raw_metadata)
                if isinstance(raw_metadata, dict) else {}
            )
            metadata: Mapping[str, object] = (
                sanitized_metadata
                if isinstance(sanitized_metadata, Mapping) else {}
            )
            if scope is MemoryScope.PROJECT and not metadata.get("project_id"):
                metadata = {
                    **dict(metadata),
                    "project_id": str(self.workspace_root),
                }
            if (
                scope is MemoryScope.SESSION
                and self.session_id
                and not metadata.get("session_id")
            ):
                metadata = {
                    **dict(metadata),
                    "session_id": self.session_id,
                }
            raw_asset = payload.get("asset")
            asset = (
                AssetEnvelope.from_dict(raw_asset)
                if isinstance(raw_asset, Mapping) else None
            )
            kind = _kind(payload.get("kind"))
            memory_type = _memory_type(payload.get("memory_type"))
            why, how_to_apply = _structured_fields(
                payload, redactor=self.redactor)
            raw_conflicts = payload.get("conflict_ids")
            raw_supersedes = payload.get("supersedes")
            try:
                entry = MemoryEntry(
                    id=str(payload.get("id") or (
                        f"legacy-{scope.value}-{line_number}")),
                    text=safe_text,
                    created_at=str(created_at),
                    scope=scope,
                    kind=kind,
                    source=str(payload.get("source") or "manual"),
                    tags=tags,
                    updated_at=str(payload.get("updated_at") or created_at),
                    metadata=metadata,
                    pinned=bool(payload.get("pinned", False)),
                    valid_from=str(payload.get("valid_from") or metadata.get("valid_from") or ""),
                    valid_to=str(payload.get("valid_to") or metadata.get("valid_to") or ""),
                    memory_type=memory_type,
                    origin=str(
                        payload.get("origin")
                        or metadata.get("origin")
                        or "unspecified"),
                    stability_layer=str(
                        payload.get("stability_layer")
                        or metadata.get("stability_layer")
                        or "unspecified"),
                    topic=str(payload.get("topic") or "")[:MAX_TOPIC_CHARS],
                    why=why,
                    how_to_apply=how_to_apply,
                    revision=max(1, int(payload.get("revision") or 1)),
                    writer_id=str(payload.get("writer_id") or ""),
                    memory_class=str(
                        payload.get("memory_class") or "semantic"),
                    last_verified_at=str(
                        payload.get("last_verified_at") or ""),
                    last_used_at=str(payload.get("last_used_at") or ""),
                    use_count=max(0, int(payload.get("use_count") or 0)),
                    success_count=max(
                        0, int(payload.get("success_count") or 0)),
                    failure_count=max(
                        0, int(payload.get("failure_count") or 0)),
                    last_outcome=str(payload.get("last_outcome") or ""),
                    confidence=float(str(payload.get("confidence") or 0.5)),
                    applicability=str(payload.get("applicability") or ""),
                    source_event_id=str(
                        payload.get("source_event_id") or ""),
                    conflict_ids=_strings(raw_conflicts),
                    supersedes=_strings(raw_supersedes),
                    review_state=str(
                        payload.get("review_state") or "active"),
                    lifecycle_status=str(
                        payload.get("lifecycle_status")
                        or StateObjectStatus.ACTIVE.value),
                    asset=asset,
                )
            except (TypeError, ValueError):
                continue
            if not include_tombstoned and self._is_tombstoned(entry):
                continue
            entries.append(entry)
        return entries


def _kind(value: object) -> MemoryKind:
    try:
        return coerce_memory_kind(
            value if isinstance(value, (MemoryKind, str)) else None)
    except ValueError:
        return MemoryKind.NOTE


def _memory_type(value: object) -> MemoryType:
    try:
        normalized = (
            value if isinstance(value, (MemoryType, str))
            else MemoryType.REFERENCE
        )
        return coerce_memory_type(normalized)
    except ValueError:
        return MemoryType.REFERENCE


def _structured_fields(
    payload: Mapping[str, object],
    *,
    redactor: SecretRedactor | None,
) -> tuple[str, str]:
    values: list[str] = []
    for key in ("why", "how_to_apply"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            values.append(sanitize_memory_text(
                raw,
                redactor=redactor,
                max_chars=MAX_WHY_CHARS,
            ))
        else:
            values.append("")
    return values[0], values[1]


def _strings(value: object) -> tuple[str, ...]:
    return tuple(
        str(item) for item in (value if isinstance(value, list) else ()))


__all__ = ["MemoryStoreRecordMixin"]
