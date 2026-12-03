"""Security provenance and outbound data-flow contracts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence


def _text(value: object) -> str:
    return str(value or "").strip()


def _nonnegative_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(str(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


class SecuritySink(str, Enum):
    FILE_WRITE = "file_write"
    PROCESS = "process"
    NETWORK = "network"
    EXTERNAL_TOOL = "external_tool"
    EXTERNAL_STATE = "external_state"
    SUBAGENT = "subagent"


class DataClassification(str, Enum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"
    SECRET = "secret"


class OutboundDataDisposition(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


@dataclass(frozen=True)
class ProvenanceSourceRef:
    source_type: str
    source_id: str
    trust_level: str
    scope: str = ""
    content_hash: str = ""

    def __post_init__(self) -> None:
        for name in (
            "source_type", "source_id", "trust_level", "scope",
            "content_hash",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.source_type or not self.source_id:
            raise ValueError("ProvenanceSourceRef 缺少 source_type/source_id")

    def to_dict(self) -> dict[str, str]:
        return {
            "source_type": self.source_type,
            "source_id": self.source_id,
            "trust_level": self.trust_level,
            "scope": self.scope,
            "content_hash": self.content_hash,
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "ProvenanceSourceRef":
        return cls(
            source_type=str(raw.get("source_type") or ""),
            source_id=str(raw.get("source_id") or ""),
            trust_level=str(raw.get("trust_level") or ""),
            scope=str(raw.get("scope") or ""),
            content_hash=str(raw.get("content_hash") or ""),
        )


@dataclass(frozen=True)
class SecurityProvenance:
    """Conservative provenance attached to one security-sensitive action."""

    sinks: tuple[SecuritySink, ...] = ()
    sources: tuple[ProvenanceSourceRef, ...] = ()
    untrusted_present: bool = False
    provenance_known: bool = True
    context_manifest_id: str = ""
    context_manifest_digest: str = ""
    basis: str = "unknown"

    def __post_init__(self) -> None:
        object.__setattr__(self, "sinks", tuple(
            SecuritySink(item) for item in self.sinks))
        object.__setattr__(self, "sources", tuple(self.sources))
        object.__setattr__(
            self, "context_manifest_id",
            _text(self.context_manifest_id))
        object.__setattr__(
            self, "context_manifest_digest",
            _text(self.context_manifest_digest))
        object.__setattr__(
            self, "basis", _text(self.basis) or "unknown")

    @property
    def source_types(self) -> tuple[str, ...]:
        return tuple(sorted({
            item.source_type for item in self.sources if item.source_type}))

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, object]:
        return {
            "sinks": [SecuritySink(item).value for item in self.sinks],
            "sources": [item.to_dict() for item in self.sources],
            "untrusted_present": self.untrusted_present,
            "provenance_known": self.provenance_known,
            "context_manifest_id": self.context_manifest_id,
            "context_manifest_digest": self.context_manifest_digest,
            "basis": self.basis,
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object] | None,
    ) -> "SecurityProvenance":
        values = raw if isinstance(raw, Mapping) else {}
        sinks = values.get("sinks")
        sources = values.get("sources")
        return cls(
            sinks=tuple(
                SecuritySink(str(item))
                for item in (sinks if isinstance(sinks, list) else ())
                if str(item) in {entry.value for entry in SecuritySink}
            ),
            sources=tuple(
                ProvenanceSourceRef.from_dict(item)
                for item in (sources if isinstance(sources, list) else ())
                if isinstance(item, Mapping)
            ),
            untrusted_present=bool(values.get("untrusted_present", False)),
            provenance_known=bool(values.get("provenance_known", False)),
            context_manifest_id=str(
                values.get("context_manifest_id") or ""),
            context_manifest_digest=str(
                values.get("context_manifest_digest") or ""),
            basis=str(values.get("basis") or "unknown"),
        )


@dataclass(frozen=True)
class OutboundDataRequest:
    channel: str
    destination: str
    payload: Mapping[str, object] = field(default_factory=dict)
    classification: DataClassification | str = DataClassification.INTERNAL
    tool_name: str = ""
    task_id: str = ""
    environment_id: str = ""
    provenance: SecurityProvenance = field(
        default_factory=SecurityProvenance)

    def __post_init__(self) -> None:
        for name in (
            "channel", "destination", "tool_name", "task_id",
            "environment_id",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(
            self, "classification",
            DataClassification(self.classification))
        object.__setattr__(
            self, "payload", MappingProxyType(dict(self.payload)))

    def to_dict(self) -> dict[str, object]:
        return {
            "channel": self.channel,
            "destination": self.destination,
            "payload": dict(self.payload),
            "classification": DataClassification(self.classification).value,
            "tool_name": self.tool_name,
            "task_id": self.task_id,
            "environment_id": self.environment_id,
            "provenance": self.provenance.to_dict(),
        }


@dataclass(frozen=True)
class OutboundDataDecision:
    disposition: OutboundDataDisposition | str
    reason: str = ""
    matched_categories: tuple[str, ...] = ()
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "disposition",
            OutboundDataDisposition(self.disposition))
        object.__setattr__(self, "reason", _text(self.reason))
        object.__setattr__(
            self,
            "matched_categories",
            tuple(dict.fromkeys(
                _text(item)
                for item in self.matched_categories
                if _text(item)
            )),
        )
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    @property
    def allowed(self) -> bool:
        return self.disposition is OutboundDataDisposition.ALLOW

    def to_dict(self) -> dict[str, object]:
        return {
            "disposition": OutboundDataDisposition(self.disposition).value,
            "reason": self.reason,
            "matched_categories": list(self.matched_categories),
            "evidence": dict(self.evidence),
        }


class OutboundDataGuardPort(Protocol):
    async def evaluate(
        self,
        request: OutboundDataRequest,
    ) -> OutboundDataDecision: ...


@dataclass(frozen=True)
class OutboundDataPolicy:
    deny_classifications: tuple[DataClassification, ...] = (
        DataClassification.SECRET,
    )
    approval_classifications: tuple[DataClassification, ...] = (
        DataClassification.RESTRICTED,
    )
    deny_known_secret_patterns: bool = True
    deny_untrusted_to_network: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "deny_classifications",
            tuple(DataClassification(item)
                  for item in self.deny_classifications),
        )
        object.__setattr__(
            self,
            "approval_classifications",
            tuple(DataClassification(item)
                  for item in self.approval_classifications),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "deny_classifications": [
                item.value for item in self.deny_classifications],
            "approval_classifications": [
                item.value for item in self.approval_classifications],
            "deny_known_secret_patterns": self.deny_known_secret_patterns,
            "deny_untrusted_to_network": self.deny_untrusted_to_network,
        }


class SensitiveDataInspectorPort(Protocol):
    """Optional enterprise DLP/classifier adapter."""

    async def classify(
        self,
        request: OutboundDataRequest,
    ) -> Sequence[str]: ...


__all__ = [
    "DataClassification",
    "OutboundDataDecision",
    "OutboundDataDisposition",
    "OutboundDataGuardPort",
    "OutboundDataPolicy",
    "OutboundDataRequest",
    "ProvenanceSourceRef",
    "SecurityProvenance",
    "SecuritySink",
    "SensitiveDataInspectorPort",
]
