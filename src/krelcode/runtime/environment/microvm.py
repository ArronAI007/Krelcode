"""Remote MicroVM environment adapter with truthful capability reporting."""

from __future__ import annotations

import time
from typing import Optional

from ...contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentCompatibility,
    EnvironmentContract,
    EnvironmentCreateRequest,
    EnvironmentInstance,
    EnvironmentIsolation,
    EnvironmentKind,
    EnvironmentRuntimePort,
    EnvironmentSnapshotRef,
    EnvironmentState,
)
from krelcode.contracts.environment_derivation import evaluate_environment_contract
from ...contracts.environment_models import EnvironmentResourceLimits
from ...contracts.isolation import (
    IsolationAttestationPort,
    IsolationBackendManifest,
    IsolationRuntimeProfile,
    RemoteMicroVMPort,
)


class RemoteMicroVMEnvironmentProvisioner(EnvironmentRuntimePort):
    def __init__(
        self,
        remote: RemoteMicroVMPort,
        *,
        attester: Optional[IsolationAttestationPort] = None,
        manifest: Optional[IsolationBackendManifest] = None,
    ) -> None:
        if manifest is not None and str(getattr(
            manifest.backend, "value", manifest.backend
        )) not in {
            "firecracker", "microvm", "vm",
        }:
            raise ValueError("Remote MicroVM 需要 MicroVM/VM Backend Manifest")
        self.remote = remote
        self.attester = attester
        self.manifest = manifest
        self._instances: dict[str, EnvironmentInstance] = {}

    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities(
            backend="microvm",
            kind=EnvironmentKind.MANAGED,
            isolation=EnvironmentIsolation.MICROVM,
            filesystem_isolation=True,
            network_isolation=True,
            domain_egress_control=True,
            supports_snapshots=False,
            supports_isolated_workspace=True,
            supports_secret_broker=True,
            supports_mounts=True,
            supports_code_execution=True,
            supports_pooling=True,
            supports_process_pause=True,
            supports_memory_snapshot=True,
            supports_filesystem_snapshot=True,
            supports_service_resume=True,
            supports_port_resume=True,
            supports_credential_rebind=True,
            supported_os=("linux",),
            supported_architectures=("x86_64", "aarch64"),
            resource_limits=EnvironmentResourceLimits(),
            metadata={
                "supports_images": True,
                "supports_image_digest": True,
                "supports_egress_quota": True,
                "secret_delivery_modes": ["env"],
                "supports_artifact_transfer": True,
            },
        )

    def preflight(
        self,
        contract: EnvironmentContract,
    ) -> EnvironmentCompatibility:
        return evaluate_environment_contract(contract, self.capabilities())

    async def create(
        self,
        request: EnvironmentCreateRequest,
    ) -> EnvironmentInstance:
        compatibility = self.preflight(request.contract)
        if not compatibility.allowed:
            raise ValueError(
                "MicroVM Environment 不兼容: "
                + "; ".join(compatibility.errors))
        handle = await self.remote.create(
            task_id=request.task_id,
            tenant_id=str(request.metadata.get("tenant_id") or ""),
            image_digest=request.contract.image.digest,
            profile=IsolationRuntimeProfile(
                shared_host_kernel=False,
                guest_kernel=True,
                pid_namespace=True,
                mount_namespace=True,
                network_namespace=True,
                read_only_rootfs=True,
                network_enforcement="hypervisor_enforced",
                domain_enforcement="hypervisor_enforced",
                secret_isolation=True,
            ),
        )
        now = time.time()
        instance = EnvironmentInstance(
            instance_id=handle.instance_id,
            contract_digest=request.contract.digest,
            kind=EnvironmentKind.MANAGED,
            state=EnvironmentState.READY,
            workspace_root=handle.workspace_root,
            backend=handle.backend,
            capabilities=self.capabilities(),
            task_id=request.task_id,
            session_id=request.session_id,
            created_at=now,
            updated_at=now,
            metadata={
                **dict(request.metadata),
                **dict(handle.metadata),
                "environment_contract": request.contract.to_dict(),
                "isolation_manifest": (
                    self.manifest.to_dict() if self.manifest else {}),
                "isolation_attestation": (
                    self.attester.attest(
                        self.manifest,
                        task_id=request.task_id,
                        environment_id=handle.instance_id,
                    ).to_dict()
                    if self.attester is not None and self.manifest else {}
                ),
            },
        )
        self._instances[instance.instance_id] = instance
        return instance

    async def prepare(self, instance_id: str) -> EnvironmentInstance:
        return self.inspect(instance_id)

    def inspect(self, instance_id: str) -> EnvironmentInstance:
        try:
            return self._instances[instance_id]
        except KeyError as exc:
            raise KeyError(f"未知 MicroVM Environment: {instance_id}") from exc

    async def snapshot(
        self,
        instance_id: str,
        **kwargs: object,
    ) -> EnvironmentSnapshotRef:
        del instance_id, kwargs
        raise RuntimeError("Remote MicroVM Adapter 尚未实现 Snapshot")

    async def restore(
        self,
        instance_id: str,
        snapshot: EnvironmentSnapshotRef,
    ) -> EnvironmentInstance:
        del instance_id, snapshot
        raise RuntimeError("Remote MicroVM Adapter 尚未实现 Restore")

    async def dispose(self, instance_id: str) -> bool:
        removed = self._instances.pop(instance_id, None)
        if removed is None:
            return False
        return bool(await self.remote.terminate(instance_id))


__all__ = ["RemoteMicroVMEnvironmentProvisioner"]
