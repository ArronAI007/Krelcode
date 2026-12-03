"""Identity and execution-envelope values shared by contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from ..core.paths import resolve_path_text
from typing import Mapping, Optional

from .environment import EnvironmentContract
from .environment_models import (
    EnvironmentImage,
    EnvironmentKind,
    EnvironmentResourceLimits,
    FilesystemMount,
    MountMode,
    NetworkMode,
    NetworkPolicy,
)
from .principal import PrincipalVerificationSource, VerifiedPrincipal


@dataclass(frozen=True)
class RuntimeIdentity:
    """Task-scoped identity and tenant binding."""

    principal_id: str = "local"
    tenant_id: str = "local"
    organization_id: str = ""
    auth_method: str = "local"
    scopes: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "principal_id", "tenant_id", "organization_id", "auth_method"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "scopes",
            tuple(dict.fromkeys(
                str(item) for item in self.scopes if str(item))),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def as_verified_principal(
        self,
        *,
        source: PrincipalVerificationSource | str = (
            PrincipalVerificationSource.RUNTIME_CONTEXT),
        trust_domain: str = "runtime",
        authenticated: bool = True,
    ) -> VerifiedPrincipal:
        return VerifiedPrincipal(
            principal_id=self.principal_id,
            tenant_id=self.tenant_id,
            organization_id=self.organization_id,
            auth_method=self.auth_method,
            source=source,
            trust_domain=trust_domain,
            authenticated=authenticated,
            scopes=self.scopes,
            metadata=self.metadata,
        )


@dataclass(frozen=True)
class HarnessReleaseIdentity:
    """Harness/policy artifacts pinned for one task."""

    release_id: str = ""
    release_hash: str = ""
    prompt_release_id: str = ""
    prompt_release_hash: str = ""
    agent_definition_id: str = ""
    policy_version: str = ""
    release_batch_id: str = ""
    release_stage: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "release_id", "release_hash", "prompt_release_id",
            "prompt_release_hash", "agent_definition_id", "policy_version",
            "release_batch_id", "release_stage",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class RuntimeSandboxBinding:
    """Immutable Sandbox/resource envelope selected for one task."""

    profile: str = "workspace"
    backend: str = "auto"
    enabled: bool = True
    network: bool = False
    permission_profile: str = "workspace"
    write_scope: str = "workspace"
    isolation_level: str = "os"
    cpu_seconds: Optional[int] = None
    memory_mb: Optional[int] = None
    storage_mb: Optional[int] = None
    process_limit: Optional[int] = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    environment: Optional[EnvironmentContract] = None

    def __post_init__(self) -> None:
        for name in (
            "profile", "backend", "permission_profile", "write_scope",
            "isolation_level",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "cpu_seconds", "memory_mb", "storage_mb", "process_limit"):
            value = getattr(self, name)
            object.__setattr__(
                self, name, max(1, int(value)) if value is not None else None)
        object.__setattr__(self, "enabled", bool(self.enabled))
        object.__setattr__(self, "network", bool(self.network))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def environment_contract(self, workspace_root: Path) -> EnvironmentContract:
        """Project the legacy binding into the portable Environment Contract."""
        if self.environment is not None:
            return self.environment
        root = resolve_path_text(workspace_root)
        image = EnvironmentImage(
            reference=str(self.metadata.get("container_image") or ""),
            digest=str(self.metadata.get("image_digest") or ""),
            os=str(self.metadata.get("os") or ""),
            architecture=str(self.metadata.get("architecture") or ""),
        )
        return EnvironmentContract(
            environment_id=str(
                self.metadata.get("environment_id")
                or f"sandbox:{self.profile}"
            ),
            kind=(
                EnvironmentKind.CONTAINER
                if self.backend == "container"
                else EnvironmentKind.LOCAL_WORKSPACE
            ),
            image=image,
            mounts=(
                FilesystemMount(
                    source=root,
                    target=root,
                    mode=MountMode.READ_WRITE,
                    required=True,
                    persistent=True,
                ),
            ),
            network=NetworkPolicy(
                mode=(
                    NetworkMode.ALLOW
                    if self.network else NetworkMode.DENY
                ),
                allowed_domains=tuple(
                    str(item) for item in
                    _metadata_strings(self.metadata.get("allowed_domains"))
                ),
                require_enforcement=False,
                metadata={"source": "RuntimeSandboxBinding"},
            ),
            resources=EnvironmentResourceLimits(
                cpu_seconds=self.cpu_seconds,
                memory_mb=self.memory_mb,
                storage_mb=self.storage_mb,
                process_limit=self.process_limit,
            ),
            metadata={
                **dict(self.metadata),
                "minimum_isolation": str(
                    self.metadata.get("minimum_isolation") or "static"),
                "legacy_profile": self.profile,
                "write_scope": self.write_scope,
                "permission_profile": self.permission_profile,
            },
        )


def _metadata_strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value if str(item).strip())
    return ()


__all__ = [
    "HarnessReleaseIdentity",
    "RuntimeIdentity",
    "RuntimeSandboxBinding",
]
