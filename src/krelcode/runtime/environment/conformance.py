"""Strict Environment Contract conformance for production lifecycle use."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence, cast

from ...contracts.environment import EnvironmentCapabilities, EnvironmentCompatibility
from krelcode.contracts.environment_derivation import evaluate_environment_contract
from ...contracts.environment_models import (
    EnvironmentContract,
    EnvironmentKind,
    MountMode,
    NetworkMode,
    SecretDelivery,
)
from ...contracts.environment_runtime import (
    EnvironmentConformanceReport,
    EnvironmentDeploymentMode,
    EnvironmentLoadProfile,
)
from ...contracts.isolation import TaskCapabilityGrant
from .isolation import (
    attest_isolation,
    isolation_manifest_for_capabilities,
    isolation_required_errors,
    validate_capability_grant,
)


class EnvironmentContractConformance:
    def check(
        self,
        contract: EnvironmentContract,
        capabilities: EnvironmentCapabilities,
        *,
        workspace_root: Optional[Path] = None,
        deployment_mode: EnvironmentDeploymentMode | str = (
            EnvironmentDeploymentMode.USE_SANDBOX),
        load_profile: EnvironmentLoadProfile | str = (
            EnvironmentLoadProfile.TOOL_EXECUTION),
        fail_closed: bool = False,
        capability_grant: TaskCapabilityGrant | None = None,
        attestation_probes: Mapping[str, Callable[[], object]] | None = None,
    ) -> EnvironmentConformanceReport:
        compatibility = evaluate_environment_contract(contract, capabilities)
        errors = list(compatibility.errors)
        warnings = list(compatibility.warnings)
        isolation_manifest = isolation_manifest_for_capabilities(
            capabilities,
            image_digest=contract.image.digest,
        )
        attestation = attest_isolation(
            isolation_manifest,
            probes=attestation_probes,
        )
        if fail_closed:
            errors.extend(isolation_required_errors(
                contract,
                capabilities,
                isolation_manifest,
            ))
            if not attestation.passed:
                errors.append("Fail-closed: Isolation Attestation 未通过")
        if capability_grant is not None:
            errors.extend(validate_capability_grant(
                capability_grant,
                contract,
                capabilities,
                isolation_manifest,
            ))
        workspace = str(Path(workspace_root).resolve()) if workspace_root else ""
        unsupported_mounts = [
            mount for mount in contract.mounts
            if not capabilities.supports_mounts
            and not (
                workspace
                and mount.source == workspace
                and mount.target == workspace
                and MountMode(mount.mode) is MountMode.READ_WRITE
            )
        ]
        if unsupported_mounts:
            errors.append(
                "后端不支持额外 FilesystemMount: "
                + ", ".join(item.target for item in unsupported_mounts))
        required_packages = [
            item for item in contract.packages if item.required]
        if required_packages and not capabilities.supports_packages:
            errors.append(
                "后端不支持 PackageRequirement 准备: "
                + ", ".join(item.name for item in required_packages))
        available_tools = capabilities.metadata.get("available_tools")
        if contract.required_tools and isinstance(
            available_tools, (list, tuple, set, frozenset)
        ):
            available = {
                str(item)
                for item in cast(Sequence[object], available_tools)
            }
            missing = sorted(
                set(contract.required_tools)
                - available
            )
            if missing:
                errors.append(
                    "Environment 缺少 required_tools: " + ", ".join(missing))
        elif contract.required_tools:
            warnings.append("后端未声明 available_tools，无法预检 required_tools")
        network = contract.network
        network_mode = NetworkMode(network.mode)
        if network_mode is NetworkMode.ALLOWLIST:
            if not network.allowed_domains:
                errors.append("ALLOWLIST 网络策略缺少 allowed_domains")
            if network.require_enforcement and not (
                capabilities.domain_egress_control
            ):
                errors.append("后端不能强制执行 network.allowlist")
        if (
            network_mode is NetworkMode.ALLOW
            and network.require_enforcement
            and not capabilities.network_isolation
        ):
            errors.append("后端不能强制执行可配置网络隔离")
        if network.allow_ingress and not capabilities.metadata.get(
            "supports_ingress", False
        ):
            errors.append("后端不支持 ingress policy")
        if network.max_egress_bytes is not None and not capabilities.metadata.get(
            "supports_egress_quota", False
        ):
            errors.append("后端不支持 max_egress_bytes 配额")
        raw_delivery_modes = capabilities.metadata.get(
            "secret_delivery_modes", ())
        delivery_modes = {
            str(item) for item in cast(
                Sequence[object],
                raw_delivery_modes
                if isinstance(raw_delivery_modes, (list, tuple, set))
                else (),
            )
        }
        if contract.secrets and not capabilities.supports_secret_broker:
            errors.append("Environment 需要 Secret，但后端不支持 Secret Broker")
        elif contract.secrets:
            unsupported = {
                SecretDelivery(item.delivery).value
                for item in contract.secrets
                if SecretDelivery(item.delivery).value not in delivery_modes
            }
            if unsupported:
                errors.append(
                    "后端不支持 Secret 投递方式: "
                    + ", ".join(sorted(unsupported)))
        if contract.resources.gpu_count and not capabilities.supports_gpu:
            errors.append("Environment 请求 GPU，但后端不支持")
        required_features = contract.metadata.get("required_features", ())
        if isinstance(required_features, (list, tuple, set, frozenset)):
            feature_support = {
                "browser": capabilities.supports_browser,
                "desktop": capabilities.supports_desktop,
                "code_execution": capabilities.supports_code_execution,
                "persistent_kernel": capabilities.supports_persistent_kernel,
            }
            for feature in required_features:
                name = str(feature).strip()
                if name in feature_support and not feature_support[name]:
                    errors.append(f"后端不支持 required feature: {name}")
        if EnvironmentDeploymentMode(deployment_mode) is (
            EnvironmentDeploymentMode.AGENT_IN_SANDBOX
        ) and not capabilities.supports_agent_in_sandbox:
            errors.append("后端不支持 Agent-in-Sandbox 部署模式")
        if EnvironmentLoadProfile(load_profile) in {
            EnvironmentLoadProfile.EVALUATION_TRIAL,
            EnvironmentLoadProfile.RL_EVAL,
        } and not capabilities.supports_pooling:
            errors.append("后端不支持 RL/Eval Environment Pool")
        if contract.cleanup.require_artifact_transfer and not (
            capabilities.metadata.get("supports_artifact_transfer", False)
        ):
            warnings.append("后端未声明 Artifact Transfer，需要外部转存器")
        if (
            contract.workspace.enabled
            and EnvironmentKind(contract.kind) is EnvironmentKind.LOCAL_WORKSPACE
        ):
            errors.append("标准 Task Workspace 需要隔离 Environment")
        return EnvironmentConformanceReport(
            compatibility=EnvironmentCompatibility(
                allowed=not errors,
                capabilities=capabilities,
                errors=tuple(errors),
                warnings=tuple(warnings),
            ),
            errors=tuple(errors),
            warnings=tuple(warnings),
            isolation_manifest=isolation_manifest.to_dict(),
            isolation_attestation=attestation.to_dict(),
        )


__all__ = ["EnvironmentContractConformance"]
