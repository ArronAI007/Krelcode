"""Remote MicroVM environment adapter with truthful capability reporting."""

from __future__ import annotations

import time
from typing import Mapping, Optional

from krelcode.contracts.environment import EnvironmentCapabilities, EnvironmentCompatibility, EnvironmentContract, EnvironmentCreateRequest, EnvironmentInstance, EnvironmentIsolation, EnvironmentKind, EnvironmentRuntimePort, EnvironmentSnapshotRef, EnvironmentState
from krelcode.contracts.environment_derivation import evaluate_environment_contract
from krelcode.contracts.environment_models import EnvironmentResourceLimits
from krelcode.contracts.isolation import IsolationAttestationPort, IsolationBackendManifest, IsolationRuntimeProfile, RemoteMicroVMPort, RemoteMicroVMInstance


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
        self._snapshots: dict[str, EnvironmentSnapshotRef] = {}

    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities(
            backend="microvm",
            kind=EnvironmentKind.MANAGED,
            isolation=EnvironmentIsolation.MICROVM,
            filesystem_isolation=True,
            network_isolation=True,
            domain_egress_control=True,
            supports_snapshots=callable(getattr(self.remote, "snapshot", None))
            and callable(getattr(self.remote, "restore", None)),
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
        instance = self.inspect(instance_id)
        snapshot_fn = getattr(self.remote, "snapshot", None)
        if not callable(snapshot_fn):
            raise RuntimeError("Remote MicroVM Adapter 不支持 Snapshot")
        purpose = str(kwargs.get("purpose") or "")
        metadata = kwargs.get("metadata")
        metadata_map = dict(metadata) if isinstance(metadata, Mapping) else {}
        raw = await snapshot_fn(
            instance_id, purpose=purpose, metadata=metadata_map)
        payload = dict(raw) if isinstance(raw, Mapping) else {}
        snapshot_id = str(payload.get("snapshot_id") or payload.get("id") or f"snapshot-{instance_id}")
        ref = EnvironmentSnapshotRef(
            snapshot_id=snapshot_id,
            environment_id=instance_id,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            workspace_digest=str(payload.get("workspace_digest") or ""),
            image_digest=str(payload.get("image_digest") or instance.metadata.get("image_digest", "")),
            path=str(payload.get("path") or ""),
            purpose=purpose,
            created_by="remote-microvm",
            parent_snapshot_id=str(kwargs.get("parent_snapshot_id") or ""),
            size_bytes=int(str(payload.get("size_bytes") or 0) or 0),
            object_count=int(str(payload.get("object_count") or 0) or 0),
            snapshot_manifest_digest=str(payload.get("snapshot_manifest_digest") or ""),
            task_id=instance.task_id,
            metadata={**metadata_map, "remote_snapshot": payload},
        )
        self._snapshots[snapshot_id] = ref
        return ref

    async def restore(
        self,
        instance_id: str,
        snapshot: EnvironmentSnapshotRef,
    ) -> EnvironmentInstance:
        instance = self.inspect(instance_id)
        restore_fn = getattr(self.remote, "restore", None)
        if not callable(restore_fn):
            raise RuntimeError("Remote MicroVM Adapter 不支持 Restore")
        raw_snapshot = snapshot.metadata.get("remote_snapshot") if isinstance(snapshot.metadata, Mapping) else None
        payload = dict(raw_snapshot) if isinstance(raw_snapshot, Mapping) else snapshot.to_dict()
        restored = await restore_fn(instance_id, payload)
        if isinstance(restored, RemoteMicroVMInstance):
            workspace_root = restored.workspace_root
            metadata_update = dict(restored.metadata)
        elif isinstance(restored, Mapping):
            workspace_root = str(restored.get("workspace_root") or instance.workspace_root)
            metadata_update = dict(restored.get("metadata") or {}) if isinstance(restored.get("metadata"), Mapping) else {}
        else:
            raise RuntimeError("Remote runtime restore 返回非法结果")
        updated = EnvironmentInstance(
            instance_id=instance.instance_id,
            contract_digest=instance.contract_digest,
            kind=instance.kind,
            state=EnvironmentState.READY,
            workspace_root=workspace_root,
            backend=instance.backend,
            capabilities=instance.capabilities,
            task_id=instance.task_id,
            session_id=instance.session_id,
            created_at=instance.created_at,
            updated_at=time.time(),
            metadata={**dict(instance.metadata), **metadata_update, "restored_snapshot_id": snapshot.snapshot_id},
        )
        self._instances[instance_id] = updated
        return updated

    async def dispose(self, instance_id: str) -> bool:
        removed = self._instances.pop(instance_id, None)
        if removed is None:
            return False
        return bool(await self.remote.terminate(instance_id))


__all__ = ["RemoteMicroVMEnvironmentProvisioner"]
