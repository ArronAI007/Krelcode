"""Isolation manifests, attestations and capability-grant validation."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Mapping, Sequence

from ...contracts.environment import EnvironmentCapabilities
from ...contracts.environment_models import (
    EnvironmentContract,
    MountMode,
    NetworkMode,
)
from ...contracts.isolation import (
    IsolationAttestation,
    IsolationAttestationCheck,
    IsolationBackendKind,
    IsolationBackendManifest,
    IsolationEnforcement,
    IsolationRuntimeProfile,
    TaskCapabilityGrant,
)


def isolation_manifest_for_capabilities(
    capabilities: EnvironmentCapabilities,
    *,
    image_digest: str = "",
) -> IsolationBackendManifest:
    backend_text = str(capabilities.backend or "static").lower()
    backend = _backend_kind(backend_text)
    profile = IsolationRuntimeProfile(
        shared_host_kernel=backend not in {
            IsolationBackendKind.FIRECRACKER,
            IsolationBackendKind.MICROVM,
            IsolationBackendKind.VM,
        },
        user_namespace=backend in {
            IsolationBackendKind.BUBBLEWRAP,
            IsolationBackendKind.CONTAINER,
            IsolationBackendKind.GVISOR,
        },
        pid_namespace=backend in {
            IsolationBackendKind.CONTAINER,
            IsolationBackendKind.GVISOR,
            IsolationBackendKind.FIRECRACKER,
            IsolationBackendKind.MICROVM,
            IsolationBackendKind.VM,
        },
        mount_namespace=backend in {
            IsolationBackendKind.BUBBLEWRAP,
            IsolationBackendKind.CONTAINER,
            IsolationBackendKind.GVISOR,
            IsolationBackendKind.FIRECRACKER,
            IsolationBackendKind.MICROVM,
            IsolationBackendKind.VM,
        },
        network_namespace=bool(capabilities.network_isolation),
        seccomp_profile=(
            "default" if backend in {
                IsolationBackendKind.BUBBLEWRAP,
                IsolationBackendKind.CONTAINER,
                IsolationBackendKind.GVISOR,
            } else ""
        ),
        drop_all_capabilities=backend in {
            IsolationBackendKind.CONTAINER,
            IsolationBackendKind.GVISOR,
        },
        no_new_privileges=backend in {
            IsolationBackendKind.BUBBLEWRAP,
            IsolationBackendKind.CONTAINER,
            IsolationBackendKind.GVISOR,
        },
        read_only_rootfs=backend in {
            IsolationBackendKind.GVISOR,
            IsolationBackendKind.FIRECRACKER,
            IsolationBackendKind.MICROVM,
        },
        host_mounts=backend not in {
            IsolationBackendKind.STATIC,
            IsolationBackendKind.FIRECRACKER,
            IsolationBackendKind.MICROVM,
            IsolationBackendKind.VM,
        },
        device_access=bool(capabilities.supports_gpu),
        syscall_filtering=backend in {
            IsolationBackendKind.BUBBLEWRAP,
            IsolationBackendKind.CONTAINER,
            IsolationBackendKind.GVISOR,
        },
        guest_kernel=backend in {
            IsolationBackendKind.FIRECRACKER,
            IsolationBackendKind.MICROVM,
            IsolationBackendKind.VM,
        },
        network_enforcement=(
            IsolationEnforcement.KERNEL_ENFORCED
            if capabilities.network_isolation
            else IsolationEnforcement.NONE
        ),
        domain_enforcement=(
            IsolationEnforcement.KERNEL_ENFORCED
            if capabilities.domain_egress_control
            else IsolationEnforcement.NONE
        ),
        secret_isolation=bool(capabilities.supports_secret_broker),
        metadata={"capability_backend": capabilities.backend},
    )
    return IsolationBackendManifest(
        manifest_id="",
        backend=backend,
        implementation=capabilities.backend,
        image_digest=image_digest,
        profile=profile,
        supported_features=_capability_features(capabilities),
        unsupported_features=_unsupported_features(capabilities),
    )


def attest_isolation(
    manifest: IsolationBackendManifest,
    *,
    task_id: str = "",
    environment_id: str = "",
    probes: Mapping[str, Callable[[], object]] | None = None,
    required_probes: Sequence[str] = (),
) -> IsolationAttestation:
    checks: list[IsolationAttestationCheck] = [
        IsolationAttestationCheck(
            name="manifest.integrity",
            passed=bool(manifest.digest and manifest.implementation),
            evidence={"digest": manifest.digest},
        ),
        IsolationAttestationCheck(
            name="profile.consistency",
            passed=not (
                manifest.profile.guest_kernel
                and manifest.profile.shared_host_kernel
            ),
            evidence={
                "guest_kernel": manifest.profile.guest_kernel,
                "shared_host_kernel": manifest.profile.shared_host_kernel,
            },
        ),
    ]
    available = dict(probes or {})
    for name in required_probes:
        probe = available.get(name)
        if probe is None:
            checks.append(IsolationAttestationCheck(
                name=name,
                passed=False,
                detail="required isolation probe is not configured",
            ))
            continue
        try:
            result = probe()
            passed, detail, evidence = _probe_result(result)
        except Exception as exc:
            passed = False
            detail = f"{type(exc).__name__}: {exc}"
            evidence = {}
        checks.append(IsolationAttestationCheck(
            name=name,
            passed=passed,
            detail=detail,
            evidence=evidence,
        ))
    return IsolationAttestation(
        attestation_id="",
        backend_manifest_digest=manifest.digest,
        checks=tuple(checks),
        task_id=task_id,
        environment_id=environment_id,
        metadata={"manifest": manifest.to_dict()},
    )


def validate_capability_grant(
    grant: TaskCapabilityGrant,
    contract: EnvironmentContract,
    capabilities: EnvironmentCapabilities,
    manifest: IsolationBackendManifest,
) -> tuple[str, ...]:
    errors: list[str] = []
    if grant.expired:
        errors.append("TaskCapabilityGrant 已过期")
    if grant.require_minimum_isolation:
        actual = str(getattr(capabilities.isolation, "value", capabilities.isolation))
        required = grant.require_minimum_isolation
        if _isolation_rank(actual) < _isolation_rank(required):
            errors.append(
                f"Capability Grant 要求 {required}，实际 {actual}")
    network = contract.network
    mode = NetworkMode(network.mode)
    grant_domains = set(grant.network_domains)
    contract_domains = set(network.allowed_domains)
    if mode is NetworkMode.DENY and grant_domains:
        errors.append("网络 Capability Grant 与 DENY contract 冲突")
    if mode is NetworkMode.ALLOWLIST and not grant_domains:
        errors.append("ALLOWLIST contract 需要任务域名 Grant")
    if grant_domains and contract_domains and not (
        grant_domains <= contract_domains
    ):
        errors.append("任务域名 Grant 超出 Environment Contract")
    if grant.require_network_enforcement and (
        not capabilities.network_isolation
        or manifest.profile.network_enforcement is IsolationEnforcement.NONE
    ):
        errors.append("Backend 不能强制执行网络 Grant")
    if grant.require_domain_acl_enforcement and (
        not capabilities.domain_egress_control
        or manifest.profile.domain_enforcement is IsolationEnforcement.NONE
    ):
        errors.append("Backend 不能强制执行域名 ACL")
    contract_mounts = {
        str(item.metadata.get("mount_id") or item.target)
        for item in contract.mounts
    }
    unknown_mounts = {
        item for item in grant.mount_ids
        if item not in contract_mounts
    }
    if unknown_mounts:
        errors.append(
            "Mount Grant 超出 contract: " + ", ".join(sorted(unknown_mounts)))
    contract_secrets = {item.name for item in contract.secrets}
    unknown_secrets = set(grant.secret_names) - contract_secrets
    if unknown_secrets:
        errors.append(
            "Secret Grant 超出 contract: "
            + ", ".join(sorted(unknown_secrets)))
    if grant.require_secret_isolation and not (
        capabilities.supports_secret_broker
        and manifest.profile.secret_isolation
    ):
        errors.append("Backend 不能强制执行 Secret 隔离")
    if contract.packages and not grant.package_install:
        errors.append("Contract 需要 Package Install，但 Grant 未允许")
    required_features = contract.metadata.get("required_features", ())
    if (
        isinstance(required_features, (list, tuple, set, frozenset))
        and "browser" in {str(item) for item in required_features}
        and not grant.browser
    ):
        errors.append("Contract 需要 Browser，但 Grant 未允许")
    contract_devices = _strings(contract.metadata.get("required_devices"))
    unknown_devices = set(grant.devices) - set(contract_devices)
    if unknown_devices:
        errors.append(
            "Device Grant 超出 contract: "
            + ", ".join(sorted(unknown_devices)))
    write_roots = tuple(
        item.target for item in contract.mounts
        if MountMode(item.mode) is MountMode.READ_WRITE
    )
    unknown_writes = set(grant.write_roots) - set(write_roots)
    if unknown_writes:
        errors.append(
            "Write Root Grant 超出可写 Mount: "
            + ", ".join(sorted(unknown_writes)))
    return tuple(errors)


def isolation_required_errors(
    contract: EnvironmentContract,
    capabilities: EnvironmentCapabilities,
    manifest: IsolationBackendManifest,
) -> tuple[str, ...]:
    errors: list[str] = []
    network_required = bool(
        contract.network.require_enforcement
        or contract.metadata.get("require_network_enforcement")
        or contract.metadata.get("fail_closed")
    )
    if (
        NetworkMode(contract.network.mode) is NetworkMode.DENY
        and not capabilities.network_isolation
        and network_required
    ):
        errors.append("Fail-closed: 后端不能强制执行网络禁用")
    if (
        NetworkMode(contract.network.mode) is NetworkMode.ALLOWLIST
        and not capabilities.domain_egress_control
        and (
            contract.network.require_enforcement
            or contract.metadata.get("require_domain_acl_enforcement")
            or contract.metadata.get("fail_closed")
        )
    ):
        errors.append("Fail-closed: 后端不能强制执行域名 ACL")
    if (
        contract.metadata.get("require_secret_isolation") is True
        and not (
            capabilities.supports_secret_broker
            and manifest.profile.secret_isolation
        )
    ):
        errors.append("Fail-closed: 后端不能强制执行 Secret 隔离")
    if (
        contract.metadata.get("require_attestation") is True
        and not manifest.digest
    ):
        errors.append("Fail-closed: 缺少 Isolation Attestation")
    return tuple(errors)


def _backend_kind(backend: str) -> IsolationBackendKind:
    return {
        "seatbelt": IsolationBackendKind.SEATBELT,
        "bubblewrap": IsolationBackendKind.BUBBLEWRAP,
        "container": IsolationBackendKind.CONTAINER,
        "gvisor": IsolationBackendKind.GVISOR,
        "firecracker": IsolationBackendKind.FIRECRACKER,
        "microvm": IsolationBackendKind.MICROVM,
        "vm": IsolationBackendKind.VM,
        "remote": IsolationBackendKind.REMOTE,
    }.get(backend, IsolationBackendKind.STATIC)


def _capability_features(caps: EnvironmentCapabilities) -> tuple[str, ...]:
    features: list[str] = []
    for name in (
        "supports_snapshots", "supports_isolated_workspace",
        "supports_secret_broker", "supports_mounts", "supports_packages",
        "supports_browser", "supports_desktop", "supports_code_execution",
        "supports_process_pause", "supports_memory_snapshot",
        "supports_filesystem_snapshot", "supports_service_resume",
        "supports_port_resume", "supports_credential_rebind",
    ):
        if bool(getattr(caps, name, False)):
            features.append(name)
    if caps.network_isolation:
        features.append("network_isolation")
    if caps.domain_egress_control:
        features.append("domain_egress_control")
    return tuple(features)


def _unsupported_features(caps: EnvironmentCapabilities) -> tuple[str, ...]:
    known = set(_capability_features(caps))
    return tuple(sorted({
        "supports_secret_broker", "supports_mounts", "supports_packages",
        "supports_browser", "supports_process_pause",
        "supports_memory_snapshot", "supports_filesystem_snapshot",
        "supports_service_resume", "supports_port_resume",
        "supports_credential_rebind", "network_isolation",
        "domain_egress_control",
    } - known))


def _isolation_rank(value: str) -> int:
    return {
        "static": 0,
        "process": 1,
        "os": 2,
        "container": 3,
        "microvm": 4,
        "vm": 5,
    }.get(str(value), 0)


def _probe_result(
    value: object,
) -> tuple[bool, str, dict[str, object]]:
    if isinstance(value, Mapping):
        evidence = value.get("evidence")
        return (
            bool(value.get("passed", value.get("allowed", False))),
            str(value.get("detail") or value.get("reason") or ""),
            dict(evidence) if isinstance(evidence, Mapping) else {},
        )
    return bool(value), "", {}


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
    "attest_isolation",
    "isolation_manifest_for_capabilities",
    "isolation_required_errors",
    "validate_capability_grant",
]
