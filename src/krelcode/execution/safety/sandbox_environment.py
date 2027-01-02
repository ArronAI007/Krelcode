"""Project a concrete Sandbox backend into Environment contracts."""

from __future__ import annotations

import platform
import threading
import time
from pathlib import Path
from typing import Mapping, Optional, Sequence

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
        domain_egress_control=backend == "container",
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
        supports_agent_in_sandbox=backend == "container",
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
            "allowlist_enforcement": "container_egress_proxy_when_configured; static_precheck_when_enabled",
            "supports_artifact_transfer": backend == "container",
            "optional_features": ["persistent_exec", "file_api", "artifact_export", "egress_proxy", "agent_in_sandbox"],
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


def container_network_plan(
    policy: object,
    *,
    network_allowed: bool,
    default_allowed_domains: Sequence[str] = (),
) -> tuple[list[str], dict[str, str], dict[str, object]]:
    """Resolve container network/proxy enforcement from policy metadata.

    Fail closed when an allowlist is requested without an egress proxy; when
    a proxy is configured, direct container bridge access is replaced by the
    proxy contract plus standard proxy environment variables.
    """
    metadata = getattr(policy, "metadata", None)
    meta = metadata if isinstance(metadata, Mapping) else {}
    if not network_allowed:
        return ["--network", "none"], {}, {
            "mode": "none", "proxy": "", "allowlist": [], "enforced": True}
    allowlist = tuple(
        str(item).strip().lower()
        for item in (meta.get("network_allowlist")
                     or meta.get("allowed_domains")
                     or default_allowed_domains or ())
        if str(item).strip())
    proxy = str(meta.get("network_proxy_url") or meta.get("egress_proxy_url") or "").strip()
    require_proxy = bool(meta.get("require_egress_proxy", bool(allowlist)))
    if require_proxy and not proxy:
        raise ValueError(
            "container 网络 allowlist 需要 egress proxy；拒绝直接 bridge 出网")
    network_name = str(meta.get("network_name") or "").strip()
    if proxy and allowlist and not network_name:
        network_name = "bridge"
    args = ["--network", network_name or "bridge"]
    env: dict[str, str] = {}
    if proxy:
        no_proxy = str(meta.get("no_proxy") or "localhost,127.0.0.1").strip()
        env = {
            "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy,
            "ALL_PROXY": proxy, "NO_PROXY": no_proxy,
            "http_proxy": proxy, "https_proxy": proxy,
            "all_proxy": proxy, "no_proxy": no_proxy,
        }
    return args, env, {
        "mode": "proxy" if proxy else "bridge",
        "proxy": proxy, "allowlist": list(allowlist),
        "enforced": bool(proxy and allowlist),
        "network_name": network_name or "bridge",
    }


class ContainerRuntimeMetrics:
    """Thread-safe container runtime metrics sink for event_sink callables."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.containers_started = 0
            self.containers_active: set[str] = set()
            self.exec_count = 0
            self.exec_failures = 0
            self.exec_duration_ms_total = 0.0
            self.artifact_exports = 0
            self.image_pulls = 0
            self.image_cache_hits = 0
            self.image_pruned = 0
            self.snapshots_committed = 0
            self.workspace_exports = 0
            self.workspace_restores = 0
            self.by_container: dict[str, int] = {}
            self.last_event_at = 0.0

    def record(self, event: Mapping[str, object]) -> None:
        event_type = str(event.get("event_type") or "")
        container = str(event.get("container_name") or event.get("image_reference") or "image")
        with self._lock:
            self.last_event_at = max(self.last_event_at, float(str(event.get("timestamp") or time.time())))
            self.by_container[container] = self.by_container.get(container, 0) + 1
            if event_type == "container.started":
                self.containers_started += 1
                self.containers_active.add(container)
            elif event_type in {"container.cleaned_up", "container.stopped"}:
                self.containers_active.discard(container)
            elif event_type == "container.exec":
                self.exec_count += 1
                if int(str(event.get("exit_code") or 0)) != 0:
                    self.exec_failures += 1
                self.exec_duration_ms_total += float(str(event.get("duration_ms") or 0.0))
            elif event_type == "container.artifact_exported":
                self.artifact_exports += 1
            elif event_type == "container.image_pulled":
                self.image_pulls += 1
            elif event_type == "container.image_cache_hit":
                self.image_cache_hits += 1
            elif event_type == "container.image_pruned":
                self.image_pruned += 1
            elif event_type == "container.snapshot_committed":
                self.snapshots_committed += 1
            elif event_type == "container.workspace_exported":
                self.workspace_exports += 1
            elif event_type == "container.workspace_restored":
                self.workspace_restores += 1

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            average = (
                self.exec_duration_ms_total / self.exec_count
                if self.exec_count else 0.0)
            return {
                "schema": "container-runtime-metrics-v1",
                "containers_started": self.containers_started,
                "containers_active": len(self.containers_active),
                "exec_count": self.exec_count,
                "exec_failures": self.exec_failures,
                "exec_duration_ms_total": round(self.exec_duration_ms_total, 3),
                "exec_duration_ms_avg": round(average, 3),
                "artifact_exports": self.artifact_exports,
                "image_pulls": self.image_pulls,
                "image_cache_hits": self.image_cache_hits,
                "image_pruned": self.image_pruned,
                "snapshots_committed": self.snapshots_committed,
                "workspace_exports": self.workspace_exports,
                "workspace_restores": self.workspace_restores,
                "by_container": dict(self.by_container),
                "last_event_at": self.last_event_at,
            }


def build_container_runtime_metrics(
    events: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    metrics = ContainerRuntimeMetrics()
    for event in events:
        if isinstance(event, Mapping):
            metrics.record(event)
    return metrics.snapshot()
