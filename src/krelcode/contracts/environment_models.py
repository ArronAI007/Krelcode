"""Value objects for portable execution Environment contracts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Sequence


class EnvironmentKind(str, Enum):
    LOCAL_WORKSPACE = "local_workspace"
    ISOLATED_WORKSPACE = "isolated_workspace"
    CONTAINER = "container"
    MANAGED = "managed"
    REMOTE = "remote"


class EnvironmentIsolation(str, Enum):
    STATIC = "static"
    PROCESS = "process"
    OS = "os"
    CONTAINER = "container"
    MICROVM = "microvm"
    VM = "vm"


class EnvironmentState(str, Enum):
    REQUESTED = "requested"
    PREPARING = "preparing"
    READY = "ready"
    RUNNING = "running"
    PAUSED = "paused"
    SNAPSHOTTING = "snapshotting"
    STOPPED = "stopped"
    FAILED = "failed"
    DISPOSED = "disposed"

    @property
    def terminal(self) -> bool:
        return self in {
            EnvironmentState.FAILED,
            EnvironmentState.DISPOSED,
        }


class MountMode(str, Enum):
    READ_ONLY = "ro"
    READ_WRITE = "rw"


class NetworkMode(str, Enum):
    DENY = "deny"
    ALLOW = "allow"
    ALLOWLIST = "allowlist"


class SecretDelivery(str, Enum):
    ENV = "env"
    FILE = "file"
    SOCKET = "socket"


class PersistenceMode(str, Enum):
    EPHEMERAL = "ephemeral"
    TASK = "task"
    SESSION = "session"
    PERSISTENT = "persistent"


class CleanupMode(str, Enum):
    KEEP = "keep"
    ON_SUCCESS = "on_success"
    ON_TERMINAL = "on_terminal"
    IMMEDIATE = "immediate"


@dataclass(frozen=True)
class EnvironmentImage:
    reference: str = ""
    digest: str = ""
    os: str = ""
    architecture: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("reference", "digest", "os", "architecture"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "reference": self.reference,
            "digest": self.digest,
            "os": self.os,
            "architecture": self.architecture,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "EnvironmentImage":
        return cls(
            reference=str(raw.get("reference") or ""),
            digest=str(raw.get("digest") or ""),
            os=str(raw.get("os") or ""),
            architecture=str(raw.get("architecture") or ""),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class FilesystemMount:
    source: str
    target: str
    mode: MountMode | str = MountMode.READ_ONLY
    required: bool = True
    persistent: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("source", "target"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.source or not self.target:
            raise ValueError("FilesystemMount.source/target 不能为空")
        object.__setattr__(self, "mode", MountMode(self.mode))
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(self, "persistent", bool(self.persistent))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "target": self.target,
            "mode": MountMode(self.mode).value,
            "required": self.required,
            "persistent": self.persistent,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "FilesystemMount":
        return cls(
            source=str(raw.get("source") or ""),
            target=str(raw.get("target") or ""),
            mode=str(raw.get("mode") or MountMode.READ_ONLY.value),
            required=bool(raw.get("required", True)),
            persistent=bool(raw.get("persistent", False)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class NetworkPolicy:
    mode: NetworkMode | str = NetworkMode.DENY
    allowed_domains: tuple[str, ...] = ()
    allowed_ports: tuple[int, ...] = ()
    allowed_protocols: tuple[str, ...] = ("https",)
    allow_ingress: bool = False
    max_egress_bytes: Optional[int] = None
    require_enforcement: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", NetworkMode(self.mode))
        object.__setattr__(
            self, "allowed_domains",
            tuple(dict.fromkeys(
                str(item).strip().lower()
                for item in self.allowed_domains
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "allowed_ports",
            tuple(dict.fromkeys(
                max(1, min(65535, int(port)))
                for port in self.allowed_ports
            )),
        )
        object.__setattr__(
            self,
            "allowed_protocols",
            tuple(dict.fromkeys(
                str(item).strip().lower()
                for item in self.allowed_protocols
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "allow_ingress", bool(self.allow_ingress))
        if self.max_egress_bytes is not None:
            object.__setattr__(
                self, "max_egress_bytes", max(1, int(self.max_egress_bytes)))
        object.__setattr__(
            self, "require_enforcement", bool(self.require_enforcement))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def permits_network(self) -> bool:
        return NetworkMode(self.mode) is not NetworkMode.DENY

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": NetworkMode(self.mode).value,
            "allowed_domains": list(self.allowed_domains),
            "allowed_ports": list(self.allowed_ports),
            "allowed_protocols": list(self.allowed_protocols),
            "allow_ingress": self.allow_ingress,
            "max_egress_bytes": self.max_egress_bytes,
            "require_enforcement": self.require_enforcement,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "NetworkPolicy":
        ports = raw.get("allowed_ports")
        return cls(
            mode=str(raw.get("mode") or NetworkMode.DENY.value),
            allowed_domains=_strings(raw.get("allowed_domains")),
            allowed_ports=tuple(
                int(item) for item in (ports if isinstance(ports, list) else ())
                if isinstance(item, (int, str))
                and str(item).isdigit()
            ),
            allowed_protocols=(
                _strings(raw.get("allowed_protocols")) or ("https",)),
            allow_ingress=bool(raw.get("allow_ingress", False)),
            max_egress_bytes=_optional_int(raw.get("max_egress_bytes")),
            require_enforcement=bool(
                raw.get("require_enforcement", True)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class SecretReference:
    name: str
    reference: str
    delivery: SecretDelivery | str = SecretDelivery.ENV
    required: bool = True
    ttl_seconds: int = 300
    allowed_tools: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("name", "reference"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.name or not self.reference:
            raise ValueError("SecretReference.name/reference 不能为空")
        object.__setattr__(self, "delivery", SecretDelivery(self.delivery))
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(self, "ttl_seconds", max(1, int(self.ttl_seconds)))
        object.__setattr__(
            self, "allowed_tools", _strings(self.allowed_tools))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def allows_tool(self, tool_name: str) -> bool:
        return not self.allowed_tools or tool_name in self.allowed_tools

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "reference": self.reference,
            "delivery": SecretDelivery(self.delivery).value,
            "required": self.required,
            "ttl_seconds": self.ttl_seconds,
            "allowed_tools": list(self.allowed_tools),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "SecretReference":
        return cls(
            name=str(raw.get("name") or ""),
            reference=str(raw.get("reference") or ""),
            delivery=str(raw.get("delivery") or SecretDelivery.ENV.value),
            required=bool(raw.get("required", True)),
            ttl_seconds=_optional_int(raw.get("ttl_seconds")) or 300,
            allowed_tools=_strings(raw.get("allowed_tools")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class PackageRequirement:
    name: str
    version: str = ""
    manager: str = ""
    source: str = ""
    required: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("name", "version", "manager", "source"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.name:
            raise ValueError("PackageRequirement.name 不能为空")
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "version": self.version,
            "manager": self.manager,
            "source": self.source,
            "required": self.required,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "PackageRequirement":
        return cls(
            name=str(raw.get("name") or ""),
            version=str(raw.get("version") or ""),
            manager=str(raw.get("manager") or ""),
            source=str(raw.get("source") or ""),
            required=bool(raw.get("required", True)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class EnvironmentResourceLimits:
    cpu_seconds: Optional[int] = None
    memory_mb: Optional[int] = None
    storage_mb: Optional[int] = None
    process_limit: Optional[int] = None
    gpu_count: Optional[int] = None
    max_open_files: Optional[int] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "cpu_seconds", "memory_mb", "storage_mb", "process_limit",
            "gpu_count", "max_open_files",
        ):
            value = getattr(self, name)
            object.__setattr__(
                self, name, max(0 if name == "gpu_count" else 1, int(value))
                if value is not None else None)
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "cpu_seconds": self.cpu_seconds,
            "memory_mb": self.memory_mb,
            "storage_mb": self.storage_mb,
            "process_limit": self.process_limit,
            "gpu_count": self.gpu_count,
            "max_open_files": self.max_open_files,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "EnvironmentResourceLimits":
        return cls(
            cpu_seconds=_optional_int(raw.get("cpu_seconds")),
            memory_mb=_optional_int(raw.get("memory_mb")),
            storage_mb=_optional_int(raw.get("storage_mb")),
            process_limit=_optional_int(raw.get("process_limit")),
            gpu_count=_optional_int(raw.get("gpu_count")),
            max_open_files=_optional_int(raw.get("max_open_files")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class PersistencePolicy:
    mode: PersistenceMode | str = PersistenceMode.TASK
    snapshot_on_start: bool = False
    snapshot_on_complete: bool = False
    snapshot_on_failure: bool = True
    retain_workspace: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", PersistenceMode(self.mode))
        object.__setattr__(
            self, "snapshot_on_start", bool(self.snapshot_on_start))
        object.__setattr__(
            self, "snapshot_on_complete", bool(self.snapshot_on_complete))
        object.__setattr__(
            self, "snapshot_on_failure", bool(self.snapshot_on_failure))
        object.__setattr__(
            self, "retain_workspace", bool(self.retain_workspace))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": PersistenceMode(self.mode).value,
            "snapshot_on_start": self.snapshot_on_start,
            "snapshot_on_complete": self.snapshot_on_complete,
            "snapshot_on_failure": self.snapshot_on_failure,
            "retain_workspace": self.retain_workspace,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "PersistencePolicy":
        return cls(
            mode=str(raw.get("mode") or PersistenceMode.TASK.value),
            snapshot_on_start=bool(raw.get("snapshot_on_start", False)),
            snapshot_on_complete=bool(
                raw.get("snapshot_on_complete", False)),
            snapshot_on_failure=bool(raw.get("snapshot_on_failure", True)),
            retain_workspace=bool(raw.get("retain_workspace", True)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class CleanupPolicy:
    on_success: CleanupMode | str = CleanupMode.ON_SUCCESS
    # Failed/crashed task workspaces are retained by default for debugging,
    # diff inspection and resumable recovery; explicit policies may still opt
    # into ON_TERMINAL/IMMEDIATE when retention is not wanted.
    on_failure: CleanupMode | str = CleanupMode.KEEP
    revoke_secrets: bool = True
    require_artifact_transfer: bool = True
    retain_days: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "on_success", CleanupMode(self.on_success))
        object.__setattr__(self, "on_failure", CleanupMode(self.on_failure))
        object.__setattr__(
            self, "revoke_secrets", bool(self.revoke_secrets))
        object.__setattr__(
            self,
            "require_artifact_transfer",
            bool(self.require_artifact_transfer),
        )
        object.__setattr__(
            self, "retain_days", max(0, int(self.retain_days)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "on_success": CleanupMode(self.on_success).value,
            "on_failure": CleanupMode(self.on_failure).value,
            "revoke_secrets": self.revoke_secrets,
            "require_artifact_transfer": self.require_artifact_transfer,
            "retain_days": self.retain_days,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "CleanupPolicy":
        return cls(
            on_success=str(
                raw.get("on_success") or CleanupMode.ON_SUCCESS.value),
            on_failure=str(
                raw.get("on_failure") or CleanupMode.KEEP.value),
            revoke_secrets=bool(raw.get("revoke_secrets", True)),
            require_artifact_transfer=bool(
                raw.get("require_artifact_transfer", True)),
            retain_days=_optional_int(raw.get("retain_days")) or 0,
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class EnvironmentAuditPolicy:
    record_manifest: bool = True
    record_commands: bool = True
    record_network: bool = True
    record_secret_use: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "record_manifest", "record_commands", "record_network",
            "record_secret_use",
        ):
            object.__setattr__(self, name, bool(getattr(self, name)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "record_manifest": self.record_manifest,
            "record_commands": self.record_commands,
            "record_network": self.record_network,
            "record_secret_use": self.record_secret_use,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "EnvironmentAuditPolicy":
        return cls(
            record_manifest=bool(raw.get("record_manifest", True)),
            record_commands=bool(raw.get("record_commands", True)),
            record_network=bool(raw.get("record_network", True)),
            record_secret_use=bool(raw.get("record_secret_use", True)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class EnvironmentWorkspacePolicy:
    """Task workspace layout and preservation policy."""

    enabled: bool = False
    standard_directories: tuple[str, ...] = (
        "inputs",
        "scratch",
        "state",
        "scripts",
        "artifacts",
        "evidence",
        "logs",
    )
    transfer_directories: tuple[str, ...] = (
        "inputs",
        "scripts",
        "logs",
        "artifacts",
        "evidence",
    )
    manifest_filename: str = "workspace.manifest.json"
    require_manifest: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "enabled", bool(self.enabled))
        object.__setattr__(
            self,
            "standard_directories",
            _workspace_directories(self.standard_directories),
        )
        object.__setattr__(
            self,
            "transfer_directories",
            _workspace_directories(self.transfer_directories),
        )
        filename = str(self.manifest_filename or "").strip()
        if (
            not filename
            or filename in {".", ".."}
            or "/" in filename
            or "\\" in filename
        ):
            raise ValueError("Workspace manifest_filename 必须是根目录文件名")
        object.__setattr__(self, "manifest_filename", filename)
        object.__setattr__(
            self, "require_manifest", bool(self.require_manifest))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "standard_directories": list(self.standard_directories),
            "transfer_directories": list(self.transfer_directories),
            "manifest_filename": self.manifest_filename,
            "require_manifest": self.require_manifest,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "EnvironmentWorkspacePolicy":
        return cls(
            enabled=bool(raw.get("enabled", False)),
            standard_directories=(
                _strings(raw.get("standard_directories"))
                or cls().standard_directories
            ),
            transfer_directories=(
                _strings(raw.get("transfer_directories"))
                or cls().transfer_directories
            ),
            manifest_filename=str(
                raw.get("manifest_filename") or "workspace.manifest.json"),
            require_manifest=bool(raw.get("require_manifest", True)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class EnvironmentContract:
    environment_id: str = "workspace"
    kind: EnvironmentKind | str = EnvironmentKind.LOCAL_WORKSPACE
    image: EnvironmentImage = field(default_factory=EnvironmentImage)
    mounts: tuple[FilesystemMount, ...] = ()
    network: NetworkPolicy = field(default_factory=NetworkPolicy)
    secrets: tuple[SecretReference, ...] = ()
    packages: tuple[PackageRequirement, ...] = ()
    resources: EnvironmentResourceLimits = field(
        default_factory=EnvironmentResourceLimits)
    required_tools: tuple[str, ...] = ()
    timeout_seconds: Optional[float] = None
    idle_timeout_seconds: Optional[float] = None
    max_concurrency: int = 1
    persistence: PersistencePolicy = field(default_factory=PersistencePolicy)
    cleanup: CleanupPolicy = field(default_factory=CleanupPolicy)
    audit: EnvironmentAuditPolicy = field(
        default_factory=EnvironmentAuditPolicy)
    metadata: Mapping[str, object] = field(default_factory=dict)
    workspace: EnvironmentWorkspacePolicy = field(
        default_factory=EnvironmentWorkspacePolicy)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "environment_id",
            str(self.environment_id or "workspace").strip(),
        )
        object.__setattr__(self, "kind", EnvironmentKind(self.kind))
        object.__setattr__(self, "mounts", tuple(self.mounts))
        object.__setattr__(self, "secrets", tuple(self.secrets))
        object.__setattr__(self, "packages", tuple(self.packages))
        object.__setattr__(
            self, "required_tools", _strings(self.required_tools))
        if self.timeout_seconds is not None:
            object.__setattr__(
                self,
                "timeout_seconds",
                max(0.1, float(self.timeout_seconds)),
            )
        if self.idle_timeout_seconds is not None:
            object.__setattr__(
                self,
                "idle_timeout_seconds",
                max(0.1, float(self.idle_timeout_seconds)),
            )
        object.__setattr__(
            self, "max_concurrency", max(1, int(self.max_concurrency)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "environment_id": self.environment_id,
            "kind": EnvironmentKind(self.kind).value,
            "image": self.image.to_dict(),
            "mounts": [item.to_dict() for item in self.mounts],
            "network": self.network.to_dict(),
            "secrets": [item.to_dict() for item in self.secrets],
            "packages": [item.to_dict() for item in self.packages],
            "resources": self.resources.to_dict(),
            "required_tools": list(self.required_tools),
            "timeout_seconds": self.timeout_seconds,
            "idle_timeout_seconds": self.idle_timeout_seconds,
            "max_concurrency": self.max_concurrency,
            "persistence": self.persistence.to_dict(),
            "cleanup": self.cleanup.to_dict(),
            "audit": self.audit.to_dict(),
            "workspace": self.workspace.to_dict(),
            "metadata": dict(self.metadata),
        }

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "EnvironmentContract":
        return cls(
            environment_id=str(raw.get("environment_id") or "workspace"),
            kind=str(raw.get("kind") or EnvironmentKind.LOCAL_WORKSPACE.value),
            image=EnvironmentImage.from_mapping(_mapping(raw.get("image"))),
            mounts=tuple(
                FilesystemMount.from_mapping(item)
                for item in _sequence(raw.get("mounts"))
                if isinstance(item, Mapping) and item.get("source")
                and item.get("target")
            ),
            network=NetworkPolicy.from_mapping(_mapping(raw.get("network"))),
            secrets=tuple(
                SecretReference.from_mapping(item)
                for item in _sequence(raw.get("secrets"))
                if isinstance(item, Mapping) and item.get("name")
                and item.get("reference")
            ),
            packages=tuple(
                PackageRequirement.from_mapping(item)
                for item in _sequence(raw.get("packages"))
                if isinstance(item, Mapping) and item.get("name")
            ),
            resources=EnvironmentResourceLimits.from_mapping(
                _mapping(raw.get("resources"))),
            required_tools=_strings(raw.get("required_tools")),
            timeout_seconds=_optional_float(raw.get("timeout_seconds")),
            idle_timeout_seconds=_optional_float(
                raw.get("idle_timeout_seconds")),
            max_concurrency=_optional_int(raw.get("max_concurrency")) or 1,
            persistence=PersistencePolicy.from_mapping(
                _mapping(raw.get("persistence"))),
            cleanup=CleanupPolicy.from_mapping(_mapping(raw.get("cleanup"))),
            audit=EnvironmentAuditPolicy.from_mapping(
                _mapping(raw.get("audit"))),
            workspace=EnvironmentWorkspacePolicy.from_mapping(
                _mapping(raw.get("workspace"))),
            metadata=_mapping(raw.get("metadata")),
        )


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray)
    ):
        return tuple(
            str(item).strip() for item in value if str(item).strip())
    return ()


def _sequence(value: object) -> tuple[object, ...]:
    return tuple(value) if isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ) else ()


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _workspace_directories(value: object) -> tuple[str, ...]:
    directories = _strings(value)
    for directory in directories:
        if (
            directory.startswith("/")
            or "\\" in directory
            or any(part in {"", ".", ".."} for part in directory.split("/"))
        ):
            raise ValueError(f"非法 Workspace 目录: {directory}")
    return directories


def _optional_int(value: object) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _optional_float(value: object) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


__all__ = [
    "CleanupMode",
    "CleanupPolicy",
    "EnvironmentAuditPolicy",
    "EnvironmentContract",
    "EnvironmentImage",
    "EnvironmentIsolation",
    "EnvironmentKind",
    "EnvironmentResourceLimits",
    "EnvironmentState",
    "EnvironmentWorkspacePolicy",
    "FilesystemMount",
    "MountMode",
    "NetworkMode",
    "NetworkPolicy",
    "PackageRequirement",
    "PersistenceMode",
    "PersistencePolicy",
    "SecretDelivery",
    "SecretReference",
]
