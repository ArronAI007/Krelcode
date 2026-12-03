"""Persistent tool-definition drift detection and reauthorization."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Mapping, Optional

from ..contracts.tool import SideEffectKind, ToolDescriptor
from ..contracts.tool_definition_trust import (
    ToolDefinitionIdentity,
    ToolDefinitionTrustDecision,
    ToolDefinitionTrustRecord,
    ToolDefinitionTrustStatus,
)


def tool_definition_identity(
    descriptor: ToolDescriptor,
    prompt_spec: object | None = None,
) -> ToolDefinitionIdentity:
    payload = {
        "name": descriptor.name if hasattr(descriptor, "name") else "",
        "source": descriptor.source.value,
        "mcp_server": descriptor.mcp_server or "",
        "plugin_name": descriptor.plugin_name or "",
        "version": descriptor.version,
        "execution_runtime": descriptor.resolved_execution_runtime.value,
        "read_only": descriptor.read_only,
        "input_schema": _mapping(getattr(prompt_spec, "parameters", {})),
        "output_schema": dict(descriptor.output_schema),
        "description": str(getattr(prompt_spec, "description", "") or ""),
        "instructions": str(getattr(prompt_spec, "instructions", "") or ""),
        "when_to_use": _sequence(getattr(prompt_spec, "when_to_use", ())),
        "when_not_to_use": _sequence(
            getattr(prompt_spec, "when_not_to_use", ())),
        "side_effect": _side_effect_payload(descriptor),
        "metadata": dict(descriptor.metadata),
        "implementation_digest": descriptor.implementation_digest,
    }
    fingerprint = hashlib.sha256(
        _canonical(payload).encode("utf-8")
    ).hexdigest()
    name = str(
        getattr(prompt_spec, "name", "")
        or getattr(descriptor, "name", "")
        or _mapping(descriptor.metadata).get("tool_name", "")
    ).strip()
    if not name:
        name = str(descriptor.metadata.get("name") or "unnamed")
    provider = descriptor.mcp_server or descriptor.plugin_name or (
        descriptor.source.value)
    return ToolDefinitionIdentity(
        name=name,
        source=descriptor.source.value,
        provider=provider,
        fingerprint=fingerprint,
        version=descriptor.version,
        implementation_digest=descriptor.implementation_digest,
        side_effect=SideEffectKind(descriptor.side_effect.kind).value,
        read_only=descriptor.read_only,
    )


class ToolDefinitionTrustStore:
    """Trust-on-first-use baseline with explicit approval after drift."""

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        auto_trust_first_seen: bool = True,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.auto_trust_first_seen = bool(auto_trust_first_seen)
        self._lock = threading.RLock()
        self._records: dict[str, ToolDefinitionTrustRecord] = {}
        self.last_error = ""
        self._load()

    def evaluate(
        self,
        identity: ToolDefinitionIdentity,
    ) -> ToolDefinitionTrustDecision:
        with self._lock:
            record = self._records.get(identity.key)
            if record is None:
                if self.auto_trust_first_seen:
                    record = ToolDefinitionTrustRecord(
                        identity=identity,
                        approved_at=time.time(),
                        approved_by="trust-on-first-use",
                    )
                    self._records[identity.key] = record
                    self._save()
                    return ToolDefinitionTrustDecision(
                        identity=identity,
                        status=ToolDefinitionTrustStatus.BASELINE,
                        approved_fingerprint=identity.fingerprint,
                        reason="tool definition baseline recorded",
                        approved_at=record.approved_at,
                        approved_by=record.approved_by,
                    )
                return ToolDefinitionTrustDecision(
                    identity=identity,
                    status=ToolDefinitionTrustStatus.NEW,
                    requires_reauthorization=True,
                    reason="new external tool definition requires approval",
                )
            if record.revoked:
                return ToolDefinitionTrustDecision(
                    identity=identity,
                    status=ToolDefinitionTrustStatus.REVOKED,
                    requires_reauthorization=True,
                    approved_fingerprint=record.identity.fingerprint,
                    reason="tool definition trust was revoked",
                    approved_at=record.approved_at,
                    approved_by=record.approved_by,
                )
            if record.identity.fingerprint != identity.fingerprint:
                return ToolDefinitionTrustDecision(
                    identity=identity,
                    status=ToolDefinitionTrustStatus.CHANGED,
                    requires_reauthorization=True,
                    approved_fingerprint=record.identity.fingerprint,
                    reason="tool description, schema or implementation changed",
                    approved_at=record.approved_at,
                    approved_by=record.approved_by,
                )
            return ToolDefinitionTrustDecision(
                identity=identity,
                status=ToolDefinitionTrustStatus.TRUSTED,
                approved_fingerprint=identity.fingerprint,
                reason="tool definition fingerprint matches approval",
                approved_at=record.approved_at,
                approved_by=record.approved_by,
            )

    def approve(
        self,
        identity: ToolDefinitionIdentity,
        *,
        approved_by: str,
        metadata: Mapping[str, object] | None = None,
    ) -> ToolDefinitionTrustRecord:
        record = ToolDefinitionTrustRecord(
            identity=identity,
            approved_at=time.time(),
            approved_by=approved_by or "explicit-approval",
            metadata=metadata or {},
        )
        with self._lock:
            self._records[identity.key] = record
            self._save()
        return record

    def revoke(self, identity: ToolDefinitionIdentity) -> bool:
        with self._lock:
            current = self._records.get(identity.key)
            if current is None:
                return False
            self._records[identity.key] = ToolDefinitionTrustRecord(
                identity=current.identity,
                approved_at=current.approved_at,
                approved_by=current.approved_by,
                revoked=True,
                metadata=current.metadata,
            )
            self._save()
            return True

    def records(self) -> tuple[ToolDefinitionTrustRecord, ...]:
        with self._lock:
            return tuple(sorted(
                self._records.values(),
                key=lambda item: item.identity.key,
            ))

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        values = raw.get("records") if isinstance(raw, Mapping) else None
        if not isinstance(values, list):
            return
        for item in values:
            if not isinstance(item, Mapping):
                continue
            try:
                record = ToolDefinitionTrustRecord.from_dict(item)
            except (TypeError, ValueError):
                continue
            self._records[record.identity.key] = record

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = self.path.with_name(
                f".{self.path.name}.{os.getpid()}.tmp")
            encoded = _canonical({
                "schema_version": 1,
                "records": [
                    item.to_dict() for item in self._records.values()
                ],
            }) + "\n"
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                0o600,
            )
            try:
                with os.fdopen(
                    descriptor, "w", encoding="utf-8"
                ) as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.path)
                os.chmod(self.path, 0o600)
            finally:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            self.last_error = ""
        except OSError as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"


def _side_effect_payload(descriptor: ToolDescriptor) -> dict[str, object]:
    value = descriptor.side_effect
    return {
        "kind": SideEffectKind(value.kind).value,
        "replay_safe": value.replay_safe,
        "idempotent": value.idempotent,
        "preflight_check": value.preflight_check,
        "compensation": value.compensation,
        "metadata": dict(value.metadata),
    }


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


def _canonical(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


__all__ = [
    "ToolDefinitionTrustStore",
    "tool_definition_identity",
]
