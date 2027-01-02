"""Truthful isolation manifests, attestations and task capability grants."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from .memory_governance import MemoryAccessGrant


class IsolationBackendKind(str, Enum):
    STATIC = "static"
    SEATBELT = "seatbelt"
    BUBBLEWRAP = "bubblewrap"
    CONTAINER = "container"
    GVISOR = "gvisor"
    FIRECRACKER = "firecracker"
    MICROVM = "microvm"
    VM = "vm"
    REMOTE = "remote"


class IsolationEnforcement(str, Enum):
    NONE = "none"
    STATIC_AUDIT = "static_audit"
    KERNEL_ENFORCED = "kernel_enforced"
    HYPERVISOR_ENFORCED = "hypervisor_enforced"


@dataclass(frozen=True)
class IsolationRuntimeProfile:
    shared_host_kernel: bool = True
    user_namespace: bool = False
    pid_namespace: bool = False
    mount_namespace: bool = False
    network_namespace: bool = False
    seccomp_profile: str = ""
    drop_all_capabilities: bool = False
    no_new_privileges: bool = False
    read_only_rootfs: bool = False
    host_mounts: bool = False
    device_access: bool = False
    syscall_filtering: bool = False
    guest_kernel: bool = False
    network_enforcement: IsolationEnforcement | str = (
        IsolationEnforcement.NONE)
    domain_enforcement: IsolationEnforcement | str = (
        IsolationEnforcement.NONE)
    secret_isolation: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "seccomp_profile",
            str(self.seccomp_profile or "").strip())
        object.__setattr__(
            self,
            "network_enforcement",
            IsolationEnforcement(self.network_enforcement),
        )
        object.__setattr__(
            self,
            "domain_enforcement",
            IsolationEnforcement(self.domain_enforcement),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "shared_host_kernel": self.shared_host_kernel,
            "user_namespace": self.user_namespace,
            "pid_namespace": self.pid_namespace,
            "mount_namespace": self.mount_namespace,
            "network_namespace": self.network_namespace,
            "seccomp_profile": self.seccomp_profile,
            "drop_all_capabilities": self.drop_all_capabilities,
            "no_new_privileges": self.no_new_privileges,
            "read_only_rootfs": self.read_only_rootfs,
            "host_mounts": self.host_mounts,
            "device_access": self.device_access,
            "syscall_filtering": self.syscall_filtering,
            "guest_kernel": self.guest_kernel,
            "network_enforcement": IsolationEnforcement(
                self.network_enforcement).value,
            "domain_enforcement": IsolationEnforcement(
                self.domain_enforcement).value,
            "secret_isolation": self.secret_isolation,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "IsolationRuntimeProfile":
        return cls(
            shared_host_kernel=bool(raw.get("shared_host_kernel", True)),
            user_namespace=bool(raw.get("user_namespace", False)),
            pid_namespace=bool(raw.get("pid_namespace", False)),
            mount_namespace=bool(raw.get("mount_namespace", False)),
            network_namespace=bool(raw.get("network_namespace", False)),
            seccomp_profile=str(raw.get("seccomp_profile") or ""),
            drop_all_capabilities=bool(
                raw.get("drop_all_capabilities", False)),
            no_new_privileges=bool(raw.get("no_new_privileges", False)),
            read_only_rootfs=bool(raw.get("read_only_rootfs", False)),
            host_mounts=bool(raw.get("host_mounts", False)),
            device_access=bool(raw.get("device_access", False)),
            syscall_filtering=bool(raw.get("syscall_filtering", False)),
            guest_kernel=bool(raw.get("guest_kernel", False)),
            network_enforcement=str(
                raw.get("network_enforcement") or "none"),
            domain_enforcement=str(
                raw.get("domain_enforcement") or "none"),
            secret_isolation=bool(raw.get("secret_isolation", False)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class IsolationBackendManifest:
    manifest_id: str
    backend: IsolationBackendKind | str
    implementation: str
    runtime_version: str = ""
    image_digest: str = ""
    profile: IsolationRuntimeProfile = field(
        default_factory=IsolationRuntimeProfile)
    supported_features: tuple[str, ...] = ()
    unsupported_features: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "manifest_id",
            str(
                self.manifest_id
                or f"isolation-{uuid.uuid4().hex[:16]}"
            ).strip(),
        )
        object.__setattr__(self, "backend", IsolationBackendKind(self.backend))
        for name in ("implementation", "runtime_version", "image_digest"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.implementation:
            raise ValueError("IsolationBackendManifest.implementation 不能为空")
        object.__setattr__(
            self,
            "supported_features",
            _strings(self.supported_features),
        )
        object.__setattr__(
            self,
            "unsupported_features",
            _strings(self.unsupported_features),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "manifest_id": self.manifest_id,
            "backend": IsolationBackendKind(self.backend).value,
            "implementation": self.implementation,
            "runtime_version": self.runtime_version,
            "image_digest": self.image_digest,
            "profile": self.profile.to_dict(),
            "supported_features": list(self.supported_features),
            "unsupported_features": list(self.unsupported_features),
            "metadata": dict(self.metadata),
        }
        if include_digest:
            record["digest"] = self.digest
        return record

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "IsolationBackendManifest":
        profile = raw.get("profile")
        return cls(
            manifest_id=str(raw.get("manifest_id") or ""),
            backend=str(raw.get("backend") or "static"),
            implementation=str(raw.get("implementation") or ""),
            runtime_version=str(raw.get("runtime_version") or ""),
            image_digest=str(raw.get("image_digest") or ""),
            profile=(
                IsolationRuntimeProfile.from_mapping(profile)
                if isinstance(profile, Mapping)
                else IsolationRuntimeProfile()
            ),
            supported_features=_strings(raw.get("supported_features")),
            unsupported_features=_strings(raw.get("unsupported_features")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class IsolationAttestationCheck:
    name: str
    passed: bool
    required: bool = True
    detail: str = ""
    evidence: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "passed": self.passed,
            "required": self.required,
            "detail": self.detail,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class IsolationAttestation:
    attestation_id: str
    backend_manifest_digest: str
    checks: tuple[IsolationAttestationCheck, ...] = ()
    task_id: str = ""
    environment_id: str = ""
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "attestation_id",
            str(
                self.attestation_id
                or f"attest-{uuid.uuid4().hex[:16]}"
            ).strip(),
        )
        object.__setattr__(
            self,
            "backend_manifest_digest",
            str(self.backend_manifest_digest or "").strip(),
        )
        if not self.backend_manifest_digest:
            raise ValueError("IsolationAttestation 缺少 manifest digest")
        object.__setattr__(self, "checks", tuple(self.checks))
        for name in ("task_id", "environment_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def passed(self) -> bool:
        return (
            not self.expired
            and all(
                item.passed for item in self.checks if item.required)
        )

    @property
    def expired(self) -> bool:
        return self.expires_at > 0 and time.time() >= self.expires_at

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "attestation_id": self.attestation_id,
            "backend_manifest_digest": self.backend_manifest_digest,
            "passed": self.passed,
            "checks": [item.to_dict() for item in self.checks],
            "task_id": self.task_id,
            "environment_id": self.environment_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            record["digest"] = self.digest
        return record

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "IsolationAttestation":
        checks_raw = raw.get("checks")
        checks: list[IsolationAttestationCheck] = []
        if isinstance(checks_raw, Sequence):
            for item in checks_raw:
                if not isinstance(item, Mapping):
                    continue
                evidence = item.get("evidence")
                checks.append(IsolationAttestationCheck(
                    name=str(item.get("name") or ""),
                    passed=bool(item.get("passed", False)),
                    required=bool(item.get("required", True)),
                    detail=str(item.get("detail") or ""),
                    evidence=(
                        dict(evidence)
                        if isinstance(evidence, Mapping) else {}
                    ),
                ))
        return cls(
            attestation_id=str(raw.get("attestation_id") or ""),
            backend_manifest_digest=str(
                raw.get("backend_manifest_digest") or ""),
            checks=tuple(checks),
            task_id=str(raw.get("task_id") or ""),
            environment_id=str(raw.get("environment_id") or ""),
            created_at=_float(raw.get("created_at"), time.time()),
            expires_at=_float(raw.get("expires_at"), 0.0),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class IsolationConformanceResult:
    suite_id: str
    backend_manifest_digest: str
    passed: bool
    checks: tuple[IsolationAttestationCheck, ...] = ()
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "suite_id": self.suite_id,
            "backend_manifest_digest": self.backend_manifest_digest,
            "passed": self.passed,
            "checks": [item.to_dict() for item in self.checks],
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            record["digest"] = self.digest
        return record


@dataclass(frozen=True)
class TaskCapabilityGrant:
    grant_id: str
    task_id: str
    network_domains: tuple[str, ...] = ()
    mount_ids: tuple[str, ...] = ()
    secret_names: tuple[str, ...] = ()
    package_install: bool = False
    browser: bool = False
    devices: tuple[str, ...] = ()
    read_roots: tuple[str, ...] = ()
    write_roots: tuple[str, ...] = ()
    memory_access: MemoryAccessGrant | None = None
    require_network_enforcement: bool = False
    require_domain_acl_enforcement: bool = False
    require_secret_isolation: bool = False
    require_minimum_isolation: str = ""
    issued_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "grant_id",
            str(self.grant_id or f"grant-{uuid.uuid4().hex[:16]}").strip(),
        )
        for name in (
            "grant_id", "task_id", "require_minimum_isolation",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id:
            raise ValueError("TaskCapabilityGrant.task_id 不能为空")
        for name in (
            "network_domains", "mount_ids", "secret_names", "devices",
            "read_roots", "write_roots",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        for name in (
            "package_install", "browser", "require_network_enforcement",
            "require_domain_acl_enforcement", "require_secret_isolation",
        ):
            object.__setattr__(
                self, name, bool(getattr(self, name)))
        if isinstance(self.memory_access, Mapping):
            object.__setattr__(
                self,
                "memory_access",
                MemoryAccessGrant.from_mapping(self.memory_access),
            )
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def expired(self) -> bool:
        return self.expires_at > 0 and time.time() >= self.expires_at

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "grant_id": self.grant_id,
            "task_id": self.task_id,
            "network_domains": list(self.network_domains),
            "mount_ids": list(self.mount_ids),
            "secret_names": list(self.secret_names),
            "package_install": self.package_install,
            "browser": self.browser,
            "devices": list(self.devices),
            "read_roots": list(self.read_roots),
            "write_roots": list(self.write_roots),
            "memory_access": (
                self.memory_access.to_dict()
                if self.memory_access is not None else None),
            "require_network_enforcement": (
                self.require_network_enforcement),
            "require_domain_acl_enforcement": (
                self.require_domain_acl_enforcement),
            "require_secret_isolation": self.require_secret_isolation,
            "require_minimum_isolation": self.require_minimum_isolation,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            record["digest"] = self.digest
        return record

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "TaskCapabilityGrant":
        return cls(
            grant_id=str(raw.get("grant_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            network_domains=_strings(raw.get("network_domains")),
            mount_ids=_strings(raw.get("mount_ids")),
            secret_names=_strings(raw.get("secret_names")),
            package_install=bool(raw.get("package_install", False)),
            browser=bool(raw.get("browser", False)),
            devices=_strings(raw.get("devices")),
            read_roots=_strings(raw.get("read_roots")),
            write_roots=_strings(raw.get("write_roots")),
            memory_access=(
                MemoryAccessGrant.from_mapping(
                    raw["memory_access"])  # type: ignore[arg-type]
                if isinstance(raw.get("memory_access"), Mapping) else None
            ),
            require_network_enforcement=bool(
                raw.get("require_network_enforcement", False)),
            require_domain_acl_enforcement=bool(
                raw.get("require_domain_acl_enforcement", False)),
            require_secret_isolation=bool(
                raw.get("require_secret_isolation", False)),
            require_minimum_isolation=str(
                raw.get("require_minimum_isolation") or ""),
            issued_at=_float(raw.get("issued_at"), time.time()),
            expires_at=_float(raw.get("expires_at"), 0.0),
            metadata=_mapping(raw.get("metadata")),
        )


class IsolationAttestationPort(Protocol):
    def attest(
        self,
        manifest: IsolationBackendManifest,
        *,
        task_id: str = "",
        environment_id: str = "",
    ) -> IsolationAttestation: ...


class RemoteMicroVMPort(Protocol):
    async def create(
        self,
        *,
        task_id: str,
        image_digest: str,
        profile: IsolationRuntimeProfile,
    ) -> "RemoteMicroVMInstance": ...

    async def terminate(self, instance_id: str) -> bool: ...


class RemoteRuntimeSnapshotPort(Protocol):
    """Optional remote runtime snapshot/restore extension."""

    async def snapshot(
        self,
        instance_id: str,
        *,
        purpose: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]: ...

    async def restore(
        self,
        instance_id: str,
        snapshot: Mapping[str, object],
    ) -> "RemoteMicroVMInstance": ...


@dataclass(frozen=True)
class RemoteMicroVMInstance:
    instance_id: str
    workspace_root: str
    backend: str = "microvm"
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("instance_id", "workspace_root", "backend"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.instance_id or not self.workspace_root:
            raise ValueError(
                "RemoteMicroVMInstance 缺少 instance/workspace")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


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


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "IsolationAttestation",
    "IsolationAttestationCheck",
    "IsolationAttestationPort",
    "IsolationBackendKind",
    "IsolationBackendManifest",
    "IsolationConformanceResult",
    "IsolationEnforcement",
    "IsolationRuntimeProfile",
    "RemoteMicroVMPort",
    "RemoteMicroVMInstance",
    "RemoteRuntimeSnapshotPort",
    "TaskCapabilityGrant",
]
