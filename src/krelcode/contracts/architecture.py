"""Cross-plane architecture, responsibility and resource reference contracts."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence


class ExecutionPlane(str, Enum):
    CONTROL = "control"
    EXECUTION = "execution"
    DATA = "data"
    OBSERVABILITY = "observability"


class ComponentRole(str, Enum):
    HARNESS = "harness"
    AGENT_RUNTIME = "agent_runtime"
    SANDBOX = "sandbox"
    STORAGE = "storage"
    POLICY = "policy"
    OBSERVER = "observer"


class ExecutionLocation(str, Enum):
    IN_PROCESS = "in_process"
    EMBEDDED = "embedded"
    DAEMON = "daemon"
    SELF_HOSTED = "self_hosted"
    MANAGED = "managed"
    REMOTE = "remote"


class ResourceKind(str, Enum):
    TASK = "task"
    WORKSPACE = "workspace"
    ENVIRONMENT = "environment"
    SNAPSHOT = "snapshot"
    ARTIFACT = "artifact"
    EVIDENCE = "evidence"
    CHECKPOINT = "checkpoint"
    STATE = "state"
    TEMPLATE = "template"
    MEMORY = "memory"
    KNOWLEDGE = "knowledge"
    SKILL = "skill"
    WAIT = "wait"
    WAKE = "wake"
    OTHER = "other"


class ControlDecisionValue(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass(frozen=True)
class ExecutionTopology:
    topology_id: str = ""
    harness_location: ExecutionLocation | str = ExecutionLocation.IN_PROCESS
    runtime_location: ExecutionLocation | str = ExecutionLocation.EMBEDDED
    sandbox_location: ExecutionLocation | str = ExecutionLocation.IN_PROCESS
    state_backend: str = "local"
    artifact_backend: str = "local"
    observability_backend: str = "local"
    resume_supported: bool = True
    cancel_supported: bool = True
    checkpoint_kinds: tuple[str, ...] = ()
    idempotency_semantics: str = "task_idempotency_key"
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "topology_id",
            str(
                self.topology_id or f"topology-{uuid.uuid4().hex[:16]}"
            ).strip(),
        )
        for name in (
            "harness_location", "runtime_location", "sandbox_location",
        ):
            object.__setattr__(
                self, name, ExecutionLocation(getattr(self, name)))
        for name in (
            "state_backend", "artifact_backend", "observability_backend",
            "idempotency_semantics",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "checkpoint_kinds",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.checkpoint_kinds
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "resume_supported", bool(self.resume_supported))
        object.__setattr__(
            self, "cancel_supported", bool(self.cancel_supported))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "topology_id": self.topology_id,
            "harness_location": ExecutionLocation(
                self.harness_location).value,
            "runtime_location": ExecutionLocation(
                self.runtime_location).value,
            "sandbox_location": ExecutionLocation(
                self.sandbox_location).value,
            "state_backend": self.state_backend,
            "artifact_backend": self.artifact_backend,
            "observability_backend": self.observability_backend,
            "resume_supported": self.resume_supported,
            "cancel_supported": self.cancel_supported,
            "checkpoint_kinds": list(self.checkpoint_kinds),
            "idempotency_semantics": self.idempotency_semantics,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            record["digest"] = self.digest
        return record

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ExecutionTopology":
        return cls(
            topology_id=str(raw.get("topology_id") or ""),
            harness_location=str(
                raw.get("harness_location") or "in_process"),
            runtime_location=str(
                raw.get("runtime_location") or "embedded"),
            sandbox_location=str(
                raw.get("sandbox_location") or "in_process"),
            state_backend=str(raw.get("state_backend") or "local"),
            artifact_backend=str(
                raw.get("artifact_backend") or "local"),
            observability_backend=str(
                raw.get("observability_backend") or "local"),
            resume_supported=bool(raw.get("resume_supported", True)),
            cancel_supported=bool(raw.get("cancel_supported", True)),
            checkpoint_kinds=_strings(raw.get("checkpoint_kinds")),
            idempotency_semantics=str(
                raw.get("idempotency_semantics")
                or "task_idempotency_key"),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class RuntimeResponsibilityManifest:
    responsibility_id: str = ""
    harness_version: str = ""
    runtime_version: str = ""
    state_schema_version: int = 1
    state_owner: str = ComponentRole.AGENT_RUNTIME.value
    checkpoint_owner: str = ComponentRole.AGENT_RUNTIME.value
    resume_owner: str = ComponentRole.AGENT_RUNTIME.value
    cancel_owner: str = ComponentRole.AGENT_RUNTIME.value
    verification_owner: str = ComponentRole.HARNESS.value
    checkpoint_support: tuple[str, ...] = ("context", "task_state")
    resume_supported: bool = True
    cancel_supported: bool = True
    idempotency_semantics: str = "task_idempotency_key"
    unsupported_fallback: str = "pause_and_require_manual_recovery"
    topology: ExecutionTopology = field(default_factory=ExecutionTopology)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "responsibility_id",
            str(
                self.responsibility_id
                or f"responsibility-{uuid.uuid4().hex[:16]}"
            ).strip(),
        )
        for name in (
            "harness_version", "runtime_version", "state_owner",
            "checkpoint_owner", "resume_owner", "cancel_owner",
            "verification_owner", "idempotency_semantics",
            "unsupported_fallback",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "state_schema_version",
            max(1, int(self.state_schema_version)),
        )
        object.__setattr__(
            self,
            "checkpoint_support",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.checkpoint_support
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "resume_supported", bool(self.resume_supported))
        object.__setattr__(
            self, "cancel_supported", bool(self.cancel_supported))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "responsibility_id": self.responsibility_id,
            "harness_version": self.harness_version,
            "runtime_version": self.runtime_version,
            "state_schema_version": self.state_schema_version,
            "state_owner": self.state_owner,
            "checkpoint_owner": self.checkpoint_owner,
            "resume_owner": self.resume_owner,
            "cancel_owner": self.cancel_owner,
            "verification_owner": self.verification_owner,
            "checkpoint_support": list(self.checkpoint_support),
            "resume_supported": self.resume_supported,
            "cancel_supported": self.cancel_supported,
            "idempotency_semantics": self.idempotency_semantics,
            "unsupported_fallback": self.unsupported_fallback,
            "topology": self.topology.to_dict(),
            "metadata": dict(self.metadata),
        }
        if include_digest:
            record["digest"] = self.digest
        return record

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "RuntimeResponsibilityManifest":
        topology_raw = raw.get("topology")
        return cls(
            responsibility_id=str(raw.get("responsibility_id") or ""),
            harness_version=str(raw.get("harness_version") or ""),
            runtime_version=str(raw.get("runtime_version") or ""),
            state_schema_version=int(str(
                raw.get("state_schema_version") or 1)),
            state_owner=str(
                raw.get("state_owner") or "agent_runtime"),
            checkpoint_owner=str(
                raw.get("checkpoint_owner") or "agent_runtime"),
            resume_owner=str(
                raw.get("resume_owner") or "agent_runtime"),
            cancel_owner=str(
                raw.get("cancel_owner") or "agent_runtime"),
            verification_owner=str(
                raw.get("verification_owner") or "harness"),
            checkpoint_support=_strings(raw.get("checkpoint_support")),
            resume_supported=bool(raw.get("resume_supported", True)),
            cancel_supported=bool(raw.get("cancel_supported", True)),
            idempotency_semantics=str(
                raw.get("idempotency_semantics")
                or "task_idempotency_key"),
            unsupported_fallback=str(
                raw.get("unsupported_fallback")
                or "pause_and_require_manual_recovery"),
            topology=(
                ExecutionTopology.from_mapping(topology_raw)
                if isinstance(topology_raw, Mapping)
                else ExecutionTopology()
            ),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class ResourceRef:
    ref_id: str
    kind: ResourceKind | str
    stable_id: str
    version: str = ""
    generation: int = 0
    digest: str = ""
    uri: str = ""
    task_id: str = ""
    tenant_id: str = ""
    owner_principal_id: str = ""
    storage_backend: str = ""
    content_type: str = ""
    retention: str = ""
    access_scope: str = ""
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "ref_id",
            str(self.ref_id or f"ref-{uuid.uuid4().hex[:16]}").strip(),
        )
        object.__setattr__(self, "kind", ResourceKind(self.kind))
        for name in (
            "ref_id", "stable_id", "version", "digest", "uri", "task_id",
            "tenant_id", "owner_principal_id", "storage_backend",
            "content_type", "retention", "access_scope",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.stable_id:
            raise ValueError("ResourceRef.stable_id 不能为空")
        object.__setattr__(
            self, "generation", max(0, int(self.generation)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "ref_id": self.ref_id,
            "kind": ResourceKind(self.kind).value,
            "stable_id": self.stable_id,
            "version": self.version,
            "generation": self.generation,
            "digest": self.digest,
            "uri": self.uri,
            "task_id": self.task_id,
            "tenant_id": self.tenant_id,
            "owner_principal_id": self.owner_principal_id,
            "storage_backend": self.storage_backend,
            "content_type": self.content_type,
            "retention": self.retention,
            "access_scope": self.access_scope,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ControlDecision:
    decision_id: str
    plane: ExecutionPlane | str
    component: ComponentRole | str
    subject: str
    action: str
    decision: ControlDecisionValue | str
    resource: ResourceRef | None = None
    policy_id: str = ""
    policy_version: str = ""
    reason_code: str = ""
    template_id: str = ""
    template_version: str = ""
    quota_snapshot: Mapping[str, object] = field(default_factory=dict)
    evidence: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "decision_id",
            str(
                self.decision_id or f"decision-{uuid.uuid4().hex[:16]}"
            ).strip(),
        )
        object.__setattr__(self, "plane", ExecutionPlane(self.plane))
        object.__setattr__(self, "component", ComponentRole(self.component))
        object.__setattr__(
            self, "decision", ControlDecisionValue(self.decision))
        for name in (
            "subject", "action", "policy_id", "policy_version",
            "reason_code", "template_id", "template_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "quota_snapshot",
            MappingProxyType(dict(self.quota_snapshot)),
        )
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "decision_id": self.decision_id,
            "plane": ExecutionPlane(self.plane).value,
            "component": ComponentRole(self.component).value,
            "subject": self.subject,
            "action": self.action,
            "decision": ControlDecisionValue(self.decision).value,
            "resource": self.resource.to_dict() if self.resource else None,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "reason_code": self.reason_code,
            "template_id": self.template_id,
            "template_version": self.template_version,
            "quota_snapshot": dict(self.quota_snapshot),
            "evidence": dict(self.evidence),
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TracePlaneContext:
    plane: ExecutionPlane | str
    component: ComponentRole | str
    component_version: str = ""
    contract_version: str = ""
    policy_version: str = ""
    task_id: str = ""
    session_id: str = ""
    environment_id: str = ""
    parent_span_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "plane", ExecutionPlane(self.plane))
        object.__setattr__(self, "component", ComponentRole(self.component))
        for name in (
            "component_version", "contract_version", "policy_version",
            "task_id", "session_id", "environment_id", "parent_span_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "plane": ExecutionPlane(self.plane).value,
            "component": ComponentRole(self.component).value,
            "component_version": self.component_version,
            "contract_version": self.contract_version,
            "policy_version": self.policy_version,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "environment_id": self.environment_id,
            "parent_span_id": self.parent_span_id,
            "metadata": dict(self.metadata),
        }


class DataPlanePort(Protocol):
    def put(self, resource: ResourceRef) -> ResourceRef: ...

    def get(self, ref_id: str) -> ResourceRef | None: ...

    def list_for_task(self, task_id: str) -> tuple[ResourceRef, ...]: ...

    def list_scoped(
        self,
        *,
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        task_id: str = "",
        ref_id: str = "",
        limit: int = 1000,
    ) -> tuple[ResourceRef, ...]: ...

    def verify(self, ref_id: str) -> bool: ...

    def retain(self, ref_id: str, retention: str) -> ResourceRef | None: ...

    def delete(self, ref_id: str) -> bool: ...


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))


__all__ = [
    "ComponentRole",
    "ControlDecision",
    "ControlDecisionValue",
    "DataPlanePort",
    "ExecutionLocation",
    "ExecutionPlane",
    "ExecutionTopology",
    "ResourceKind",
    "ResourceRef",
    "RuntimeResponsibilityManifest",
    "TracePlaneContext",
]
