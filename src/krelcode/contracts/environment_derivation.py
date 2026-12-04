"""Derivations over environment contracts."""

from __future__ import annotations

from .environment_models import EnvironmentContract, EnvironmentIsolation, EnvironmentKind, NetworkMode, SecretDelivery
from .environment import EnvironmentCapabilities, EnvironmentCompatibility

from .environment import _strings

__all__ = ["evaluate_environment_contract"]

_ISOLATION_RANK = {
    EnvironmentIsolation.STATIC: 0,
    EnvironmentIsolation.PROCESS: 1,
    EnvironmentIsolation.OS: 2,
    EnvironmentIsolation.CONTAINER: 3,
    EnvironmentIsolation.MICROVM: 4,
    EnvironmentIsolation.VM: 5,
}

def evaluate_environment_contract(
    contract: EnvironmentContract,
    capabilities: EnvironmentCapabilities,
) -> EnvironmentCompatibility:
    errors: list[str] = []
    warnings: list[str] = []
    kind = EnvironmentKind(contract.kind)
    if kind is EnvironmentKind.ISOLATED_WORKSPACE and not (
        capabilities.supports_isolated_workspace
    ):
        errors.append("后端不支持隔离工作区")
    if kind is EnvironmentKind.CONTAINER and (
        EnvironmentIsolation(capabilities.isolation)
        is not EnvironmentIsolation.CONTAINER
    ):
        errors.append("后端不是容器隔离环境")
    if kind in {EnvironmentKind.MANAGED, EnvironmentKind.REMOTE} and (
        capabilities.kind is not kind
    ):
        errors.append(f"后端不是 {kind.value} Environment")

    requested_isolation = _minimum_isolation(contract)
    actual_isolation = EnvironmentIsolation(capabilities.isolation)
    if _ISOLATION_RANK[actual_isolation] < _ISOLATION_RANK[requested_isolation]:
        errors.append(
            f"隔离级别不足: require={requested_isolation.value} "
            f"actual={actual_isolation.value}")

    if contract.image.reference and not capabilities.metadata.get(
        "supports_images", False
    ):
        errors.append("后端不支持声明镜像")
    if contract.image.digest and not capabilities.metadata.get(
        "supports_image_digest", False
    ):
        errors.append("后端不能校验镜像 digest")
    if contract.image.os and capabilities.supported_os and (
        contract.image.os not in capabilities.supported_os
    ):
        errors.append(f"不支持 OS: {contract.image.os}")
    if contract.image.architecture and capabilities.supported_architectures and (
        contract.image.architecture not in capabilities.supported_architectures
    ):
        errors.append(f"不支持 architecture: {contract.image.architecture}")

    network = contract.network
    if network.mode is NetworkMode.DENY and not capabilities.network_isolation:
        if network.require_enforcement:
            errors.append("后端无法保证网络禁用")
        else:
            warnings.append("网络禁用仅由静态命令审计保证")
    if network.mode is NetworkMode.ALLOWLIST:
        if not network.allowed_domains:
            errors.append("ALLOWLIST 网络策略缺少 allowed_domains")
        if network.require_enforcement and not capabilities.domain_egress_control:
            errors.append("后端不能强制执行域名级 egress allowlist")
        elif not capabilities.domain_egress_control:
            warnings.append("域名 allowlist 仅执行静态预检，不是运行时出口控制")
    if network.allow_ingress and not capabilities.metadata.get(
        "supports_ingress", False
    ):
        errors.append("后端不支持 ingress 暴露")

    if contract.secrets and not capabilities.supports_secret_broker:
        errors.append("后端未配置 Action 级 Secret Broker")
    supported_delivery = _strings(
        capabilities.metadata.get("secret_delivery_modes"))
    unsupported_delivery = {
        SecretDelivery(item.delivery).value
        for item in contract.secrets
        if SecretDelivery(item.delivery).value not in supported_delivery
    }
    if contract.secrets and unsupported_delivery:
        errors.append(
            "后端不支持 Secret 投递方式: "
            + ", ".join(sorted(unsupported_delivery)))

    for name in (
        "cpu_seconds", "memory_mb", "storage_mb", "process_limit",
        "gpu_count", "max_open_files",
    ):
        expected = getattr(contract.resources, name)
        actual = getattr(capabilities.resource_limits, name)
        if expected is None:
            continue
        if actual is None:
            errors.append(f"后端未声明资源能力: {name}")
        elif name == "gpu_count" and actual < expected:
            errors.append(f"GPU 数量不足: require={expected} actual={actual}")
        elif name != "gpu_count" and actual > expected:
            errors.append(
                f"后端资源上限超过环境契约: {name} require<={expected} "
                f"actual={actual}")
    if contract.resources.gpu_count and not capabilities.supports_gpu:
        errors.append("后端不支持 GPU")

    if (
        contract.persistence.snapshot_on_start
        or contract.persistence.snapshot_on_complete
    ) and not capabilities.supports_snapshots:
        errors.append("后端不支持 Environment Snapshot")
    if contract.cleanup.require_artifact_transfer and not capabilities.metadata.get(
        "supports_artifact_transfer", False
    ):
        warnings.append("后端未声明 Artifact 转存能力")
    requested_workspace_caps = _strings(
        contract.metadata.get("required_workspace_capabilities"))
    for name in requested_workspace_caps:
        if not bool(getattr(capabilities, name, False)):
            errors.append(f"后端缺少 Workspace 能力: {name}")
    if bool(contract.metadata.get("require_cow")):
        if not any((
            capabilities.supports_reflink,
            capabilities.supports_overlay_mount,
            capabilities.supports_git_worktree,
        )):
            errors.append("后端不支持任务要求的 Copy-on-Write")

    return EnvironmentCompatibility(
        allowed=not errors,
        capabilities=capabilities,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )

def _minimum_isolation(contract: EnvironmentContract) -> EnvironmentIsolation:
    value = str(
        contract.metadata.get("minimum_isolation")
        or EnvironmentIsolation.STATIC.value
    )
    try:
        return EnvironmentIsolation(value)
    except ValueError:
        return EnvironmentIsolation.STATIC
