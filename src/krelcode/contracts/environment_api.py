"""Public developer-facing Environment API contracts."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from .architecture import ResourceRef
from .isolation import (
    IsolationAttestation,
    IsolationBackendManifest,
    TaskCapabilityGrant,
)


class EnvironmentApiOperation(str, Enum):
    EXECUTE = "execute"
    READ_FILE = "read_file"
    WRITE_FILE = "write_file"
    LIST_FILES = "list_files"
    SNAPSHOT = "snapshot"
    RESTORE = "restore"
    FORK = "fork"
    PAUSE = "pause"
    RESUME = "resume"
    EVENTS = "events"
    CAPACITY = "capacity"


class EnvironmentErrorCode(str, Enum):
    INVALID_REQUEST = "invalid_request"
    TEMPLATE_NOT_FOUND = "template_not_found"
    ENVIRONMENT_NOT_FOUND = "environment_not_found"
    CAPACITY_REJECTED = "capacity_rejected"
    GRANT_DENIED = "grant_denied"
    WORKSPACE_FENCE_REJECTED = "workspace_fence_rejected"
    ISOLATION_ATTESTATION_FAILED = "isolation_attestation_failed"
    SNAPSHOT_UNSUPPORTED = "snapshot_unsupported"
    OPERATION_UNSUPPORTED = "operation_unsupported"
    OPERATION_CONFLICT = "operation_conflict"
    ENVIRONMENT_NOT_READY = "environment_not_ready"
    CURSOR_INVALID = "cursor_invalid"
    EXEC_FAILED = "exec_failed"
    FILE_ACCESS_DENIED = "file_access_denied"
    INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True)
class EnvironmentApiError:
    code: EnvironmentErrorCode | str
    message: str
    retryable: bool = False
    retry_after_seconds: float = 0.0
    environment_id: str = ""
    operation: str = ""
    details: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "code", EnvironmentErrorCode(self.code))
        object.__setattr__(self, "message", str(self.message or "").strip())
        for name in ("environment_id", "operation"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "retryable", bool(self.retryable))
        object.__setattr__(
            self,
            "retry_after_seconds",
            max(0.0, float(self.retry_after_seconds)),
        )
        object.__setattr__(
            self, "details", MappingProxyType(dict(self.details)))

    def to_dict(self) -> dict[str, object]:
        return {
            "code": EnvironmentErrorCode(self.code).value,
            "message": self.message,
            "retryable": self.retryable,
            "retry_after_seconds": self.retry_after_seconds,
            "environment_id": self.environment_id,
            "operation": self.operation,
            "details": dict(self.details),
        }


class EnvironmentApiException(RuntimeError):
    def __init__(self, error: EnvironmentApiError) -> None:
        self.error = error
        super().__init__(
            f"{EnvironmentErrorCode(error.code).value}: {error.message}")


@dataclass(frozen=True)
class EnvironmentCapabilitySet:
    operations: tuple[EnvironmentApiOperation, ...] = ()
    isolation_manifest: IsolationBackendManifest | None = None
    attestation: IsolationAttestation | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "operations",
            tuple(EnvironmentApiOperation(item) for item in self.operations),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def supports(self, operation: EnvironmentApiOperation | str) -> bool:
        return EnvironmentApiOperation(operation) in self.operations

    def to_dict(self) -> dict[str, object]:
        return {
            "operations": [item.value for item in self.operations],
            "isolation_manifest": (
                self.isolation_manifest.to_dict()
                if self.isolation_manifest is not None else None),
            "attestation": (
                self.attestation.to_dict()
                if self.attestation is not None else None),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EnvironmentSession:
    environment_id: str
    task_id: str
    template_id: str
    template_version: str
    template_digest: str
    contract_digest: str
    state: str
    workspace_id: str = ""
    isolation_manifest_digest: str = ""
    attestation_digest: str = ""
    capability_grant_digest: str = ""
    event_cursor: int = 0
    expires_at: float = 0.0
    capabilities: EnvironmentCapabilitySet = field(
        default_factory=EnvironmentCapabilitySet)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "environment_id", "task_id", "template_id", "template_version",
            "template_digest", "contract_digest", "state", "workspace_id",
            "isolation_manifest_digest", "attestation_digest",
            "capability_grant_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.environment_id:
            raise ValueError("EnvironmentSession.environment_id 不能为空")
        object.__setattr__(
            self, "event_cursor", max(0, int(self.event_cursor)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "environment_id": self.environment_id,
            "task_id": self.task_id,
            "template_id": self.template_id,
            "template_version": self.template_version,
            "template_digest": self.template_digest,
            "contract_digest": self.contract_digest,
            "state": self.state,
            "workspace_id": self.workspace_id,
            "isolation_manifest_digest": self.isolation_manifest_digest,
            "attestation_digest": self.attestation_digest,
            "capability_grant_digest": self.capability_grant_digest,
            "event_cursor": self.event_cursor,
            "expires_at": self.expires_at,
            "capabilities": self.capabilities.to_dict(),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EnvironmentApiCreateRequest:
    template_id: str
    version: str = ""
    workspace_id: str = ""
    task_id: str = ""
    tenant_id: str = ""
    principal_id: str = ""
    project_id: str = ""
    idempotency_key: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    capability_grant: TaskCapabilityGrant | None = None
    ttl_seconds: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "template_id", "version", "workspace_id", "task_id",
            "tenant_id", "principal_id", "project_id",
            "idempotency_key",
            "fence_token",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.template_id:
            raise ValueError("EnvironmentApiCreateRequest.template_id 不能为空")
        object.__setattr__(
            self, "ttl_seconds", max(0.0, float(self.ttl_seconds)))
        object.__setattr__(
            self, "execution_epoch",
            max(0, int(self.execution_epoch)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class EnvironmentExecRequest:
    command: str
    cwd: str = "."
    timeout_seconds: float = 30.0
    env: Mapping[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "command", str(self.command or "").strip())
        if not self.command:
            raise ValueError("EnvironmentExecRequest.command 不能为空")
        object.__setattr__(
            self, "cwd", str(self.cwd or ".").strip())
        object.__setattr__(
            self,
            "timeout_seconds",
            max(0.1, float(self.timeout_seconds)),
        )
        object.__setattr__(
            self, "env", MappingProxyType(dict(self.env)))


@dataclass(frozen=True)
class EnvironmentExecResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    termination: Mapping[str, object] = field(default_factory=dict)
    artifacts: tuple[ResourceRef, ...] = ()
    event_cursor: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
            "termination": dict(self.termination),
            "artifacts": [item.to_dict() for item in self.artifacts],
            "event_cursor": self.event_cursor,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EnvironmentFileEntry:
    path: str
    kind: str
    size_bytes: int = 0
    digest: str = ""
    modified_at: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "kind": self.kind,
            "size_bytes": self.size_bytes,
            "digest": self.digest,
            "modified_at": self.modified_at,
        }


@dataclass(frozen=True)
class EnvironmentFileReadResult:
    path: str
    content: str
    encoding: str = "utf-8"
    digest: str = ""
    event_cursor: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "content": self.content,
            "encoding": self.encoding,
            "digest": self.digest,
            "event_cursor": self.event_cursor,
        }


@dataclass(frozen=True)
class EnvironmentApiEvent:
    sequence: int
    event_id: str
    environment_id: str
    event_type: str
    payload: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "sequence", max(1, int(self.sequence)))
        object.__setattr__(
            self,
            "event_id",
            str(self.event_id or f"env-event-{uuid.uuid4().hex[:16]}"),
        )
        for name in ("environment_id", "event_type"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "payload", MappingProxyType(dict(self.payload)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "sequence": self.sequence,
            "event_id": self.event_id,
            "environment_id": self.environment_id,
            "event_type": self.event_type,
            "payload": dict(self.payload),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class EnvironmentLifecycleValidation:
    operation: str
    supported: bool
    enforced: bool
    evidence: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "operation": self.operation,
            "supported": self.supported,
            "enforced": self.enforced,
            "evidence": self.evidence,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EnvironmentLifecycleMatrix:
    backend_manifest_digest: str
    validations: tuple[EnvironmentLifecycleValidation, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(
            item.enforced
            for item in self.validations
            if item.supported
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "backend_manifest_digest": self.backend_manifest_digest,
            "passed": self.passed,
            "validations": [
                item.to_dict() for item in self.validations],
            "metadata": dict(self.metadata),
        }


class EnvironmentApiPort(Protocol):
    def list_templates(self) -> Sequence[Mapping[str, object]]: ...

    def get_template(
        self,
        template_id: str,
        version: str = "",
    ) -> Mapping[str, object] | None: ...

    async def create(
        self,
        request: EnvironmentApiCreateRequest,
    ) -> EnvironmentSession: ...

    async def inspect(self, environment_id: str) -> EnvironmentSession: ...

    async def execute(
        self,
        environment_id: str,
        request: EnvironmentExecRequest,
    ) -> EnvironmentExecResult: ...

    async def list_files(
        self,
        environment_id: str,
        path: str = ".",
    ) -> tuple[EnvironmentFileEntry, ...]: ...

    async def read_file(
        self,
        environment_id: str,
        path: str,
    ) -> EnvironmentFileReadResult: ...

    async def write_file(
        self,
        environment_id: str,
        path: str,
        content: str,
        *,
        encoding: str = "utf-8",
    ) -> EnvironmentFileReadResult: ...

    async def snapshot(
        self,
        environment_id: str,
        *,
        purpose: str = "",
    ) -> Mapping[str, object]: ...

    async def fork(
        self,
        environment_id: str,
        *,
        count: int = 1,
    ) -> tuple[EnvironmentSession, ...]: ...

    async def pause(self, environment_id: str) -> EnvironmentSession: ...

    async def resume(self, environment_id: str) -> EnvironmentSession: ...

    async def release(
        self,
        environment_id: str,
        *,
        keep_for_reuse: bool = False,
    ) -> Mapping[str, object]: ...

    def events(
        self,
        environment_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> tuple[EnvironmentApiEvent, ...]: ...

    def capacity_snapshot(self) -> Mapping[str, object]: ...

    def lifecycle_matrix(
        self,
        environment_id: str,
    ) -> EnvironmentLifecycleMatrix: ...

    def close(self) -> None: ...


__all__ = [
    "EnvironmentApiError",
    "EnvironmentApiEvent",
    "EnvironmentApiException",
    "EnvironmentApiOperation",
    "EnvironmentApiPort",
    "EnvironmentCapabilitySet",
    "EnvironmentApiCreateRequest",
    "EnvironmentErrorCode",
    "EnvironmentExecRequest",
    "EnvironmentExecResult",
    "EnvironmentFileEntry",
    "EnvironmentFileReadResult",
    "EnvironmentLifecycleMatrix",
    "EnvironmentLifecycleValidation",
    "EnvironmentSession",
]
