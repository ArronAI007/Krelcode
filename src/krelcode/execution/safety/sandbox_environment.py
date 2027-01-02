"""Project a concrete Sandbox backend into Environment contracts."""

from __future__ import annotations

import platform
from pathlib import Path
from typing import Optional

from krelcode.contracts.environment import EnvironmentCapabilities, EnvironmentContract, EnvironmentImage, EnvironmentIsolation, EnvironmentKind, EnvironmentResourceLimits, FilesystemMount, MountMode, NetworkMode, NetworkPolicy


def sandbox_environment_capabilities(sandbox: object) -> EnvironmentCapabilities:
    backend = str(getattr(sandbox, "backend", "static"))
    process_platform = getattr(sandbox, "process_platform", None)
    network = bool(getattr(sandbox, "network", False))
    resources = getattr(sandbox, "resource_limits", None)
    isolated = backend in {"seatbelt", "bubblewrap", "container"}
    isolation = (
        EnvironmentIsolation.CONTAINER
        if backend == "container"
        else EnvironmentIsolation.OS
        if isolated
        else EnvironmentIsolation.STATIC
    )
    os_name = str(getattr(process_platform, "system", "unknown"))
    return EnvironmentCapabilities(
        backend=backend,
        kind=(
            EnvironmentKind.CONTAINER
            if backend == "container"
            else EnvironmentKind.LOCAL_WORKSPACE
        ),
        isolation=isolation,
        filesystem_isolation=isolated,
        network_isolation=isolated and not network,
        domain_egress_control=False,
        supports_snapshots=backend == "container",
        supports_isolated_workspace=backend == "container",
        supports_filesystem_snapshot=backend == "container",
        supports_secret_broker=False,
        supports_gpu=False,
        supports_mounts=False,
        supports_packages=backend == "container",
        supports_browser=False,
        supports_desktop=False,
        supports_code_execution=True,
        supports_persistent_kernel=False,
        supports_agent_in_sandbox=False,
        supports_pooling=True,
        supported_os=(os_name,),
        supported_architectures=(platform.machine().lower(),),
        resource_limits=EnvironmentResourceLimits(
            cpu_seconds=getattr(resources, "cpu_seconds", None),
            memory_mb=getattr(resources, "memory_mb", None),
            storage_mb=getattr(resources, "storage_mb", None),
            process_limit=getattr(resources, "process_limit", None),
        ),
        metadata={
            "supports_images": backend == "container",
            "supports_image_digest": backend == "container",
            "secret_delivery_modes": ["env"],
            "allowlist_enforcement": "container_network_none_when_disabled; static_precheck_when_enabled",
            "supports_artifact_transfer": backend == "container",
            "container_image": str(
                getattr(sandbox, "container_image", "")),
        },
    )


def sandbox_environment_contract(
    sandbox: object,
    workspace_root: Optional[Path] = None,
) -> EnvironmentContract:
    caps = sandbox_environment_capabilities(sandbox)
    backend = caps.backend
    network = bool(getattr(sandbox, "network", False))
    domains = tuple(
        str(item) for item in getattr(sandbox, "allowed_domains", ()))
    root = str(Path(
        workspace_root or getattr(sandbox, "workspace_root")).resolve())
    resources = getattr(sandbox, "resource_limits", None)
    process_platform = getattr(sandbox, "process_platform", None)
    return EnvironmentContract(
        environment_id=f"sandbox:{backend}",
        kind=caps.kind,
        image=EnvironmentImage(
            reference=str(getattr(sandbox, "container_image", "")),
            os=str(getattr(process_platform, "system", "")),
            architecture=platform.machine().lower(),
        ) if backend == "container" else EnvironmentImage(),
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
                NetworkMode.ALLOWLIST
                if network and domains
                else NetworkMode.ALLOW
                if network
                else NetworkMode.DENY
            ),
            allowed_domains=domains,
            require_enforcement=False,
            metadata={"enforcement": "static_precheck_only"},
        ),
        resources=EnvironmentResourceLimits(
            cpu_seconds=getattr(resources, "cpu_seconds", None),
            memory_mb=getattr(resources, "memory_mb", None),
            storage_mb=getattr(resources, "storage_mb", None),
            process_limit=getattr(resources, "process_limit", None),
        ),
        metadata={
            "minimum_isolation": EnvironmentIsolation(
                caps.isolation).value,
            "legacy_backend": backend,
            "allowed_domains": list(domains),
            "container_image": str(
                getattr(sandbox, "container_image", "")),
            "permission_profiles": ["workspace", "user-install"],
        },
    )


__all__ = [
    "sandbox_environment_capabilities",
    "sandbox_environment_contract",
]
