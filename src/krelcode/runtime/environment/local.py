"""Local and isolated-workspace Environment provisioner."""
from __future__ import annotations

from ...core.layout import WorkspaceLayout

import asyncio
import hashlib
import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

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
from ...contracts.environment_models import EnvironmentResourceLimits, PersistenceMode
from ...core.redact import SecretRedactor
from ...core.secret_guard import classify_secret_path
from ...safety.sandbox import ExecutionSandbox
from .workspace import prepare_task_workspace
from .workspace_layers import (
    build_workspace_snapshot_manifest,
    clone_tree,
    local_workspace_capabilities,
    verify_snapshot_layers,
    workspace_layer_metadata,
)
from ...contracts.workspace_layers import (
    WorkspaceCopyStrategy,
    WorkspaceSnapshotManifest,
)
from ...contracts.storage_lifecycle import StorageRetentionClass


class EnvironmentError(RuntimeError):
    """Environment could not be prepared or restored safely."""


class EnvironmentCompatibilityError(EnvironmentError):
    """Requested Environment exceeds available capabilities."""

    def __init__(self, compatibility: EnvironmentCompatibility) -> None:
        self.compatibility = compatibility
        super().__init__(
            "Environment 不兼容: " + "; ".join(compatibility.errors))


class LocalEnvironmentProvisioner(EnvironmentRuntimePort):
    """Provision local or copy-on-write-style task workspaces durably."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        sandbox: Optional[ExecutionSandbox] = None,
        state_root: Optional[Path] = None,
        redactor: Optional[SecretRedactor] = None,
        log: Optional[Callable[[str], None]] = None,
        supports_secret_broker: bool = False,
        secret_delivery_modes: tuple[str, ...] = (),
        supports_browser: bool = False,
        object_reference_registry: object | None = None,
        copy_ignore_patterns: tuple[str, ...] = (
            ".krelcode", ".venv", "venv", "node_modules", "__pycache__",
            ".pytest_cache", ".mypy_cache", ".ruff_cache", "target",
        ),
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.sandbox = sandbox
        self.state_root = Path(
            state_root
            or WorkspaceLayout.for_workspace(self.workspace_root).environments
        ).resolve()
        self.redactor = redactor
        self.log = log or (lambda _message: None)
        self.supports_secret_broker = bool(supports_secret_broker)
        self.supports_browser = bool(supports_browser)
        self.secret_delivery_modes = tuple(
            dict.fromkeys(
                str(item).strip()
                for item in secret_delivery_modes
                if str(item).strip()
            )
        )
        self.copy_ignore_patterns = tuple(copy_ignore_patterns)
        self.object_reference_registry = object_reference_registry
        self.storage_lifecycle_registry: object | None = None
        self.storage_lifecycle_metrics_store: object | None = None
        self.shared_cache: object | None = None
        self._workspace_metrics = {
            "snapshot_prepare_ms": 0.0,
            "snapshot_copy_bytes": 0,
            "snapshot_cow_reused_bytes": 0,
            "snapshot_write_amplification": 0.0,
            "restore_prepare_ms": 0.0,
            "restore_copy_bytes": 0,
            "mount_ms": 0.0,
            "fork_prepare_ms": 0.0,
            "fork_copy_bytes": 0,
            "fork_validation_failures": 0,
            "shared_layer_hit_rate": 0.0,
            "workspace_restore_integrity_failures": 0,
        }

    def capabilities(self) -> EnvironmentCapabilities:
        if self.sandbox is not None:
            base = self.sandbox.environment_capabilities
            base_delivery_modes = base.metadata.get(
                "secret_delivery_modes", ())
            known_base_modes = (
                tuple(str(item) for item in base_delivery_modes)
                if isinstance(base_delivery_modes, (list, tuple, set))
                else ()
            )
            delivery_modes = tuple(dict.fromkeys((
                *known_base_modes,
                *self.secret_delivery_modes,
            )))
            return EnvironmentCapabilities(
                backend=base.backend,
                kind=base.kind,
                isolation=base.isolation,
                filesystem_isolation=base.filesystem_isolation,
                network_isolation=base.network_isolation,
                domain_egress_control=base.domain_egress_control,
                supports_snapshots=True,
                supports_filesystem_snapshot=True,
                supports_isolated_workspace=True,
                supports_secret_broker=(
                    base.supports_secret_broker
                    or self.supports_secret_broker
                ),
                supports_gpu=base.supports_gpu,
                supports_mounts=base.supports_mounts,
                supports_packages=base.supports_packages,
                supports_browser=(
                    base.supports_browser or self.supports_browser),
                supports_desktop=base.supports_desktop,
                supports_code_execution=base.supports_code_execution,
                supports_persistent_kernel=base.supports_persistent_kernel,
                supports_process_pause=base.supports_process_pause,
                supports_memory_snapshot=base.supports_memory_snapshot,
                supports_service_resume=base.supports_service_resume,
                supports_port_resume=base.supports_port_resume,
                supports_credential_rebind=(
                    base.supports_credential_rebind
                    or self.supports_secret_broker
                ),
                supports_agent_in_sandbox=base.supports_agent_in_sandbox,
                supports_reflink=local_workspace_capabilities().supports_reflink,
                supports_overlay_mount=False,
                supports_git_worktree=(
                    local_workspace_capabilities().supports_git_worktree),
                supports_readonly_shared_layer=True,
                supports_pooling=True,
                supported_os=base.supported_os,
                supported_architectures=base.supported_architectures,
                resource_limits=base.resource_limits,
                metadata={
                    **dict(base.metadata),
                    "supports_artifact_transfer": False,
                    "secret_delivery_modes": list(delivery_modes),
                },
            )
        return EnvironmentCapabilities(
            backend="static",
            kind=EnvironmentKind.LOCAL_WORKSPACE,
            isolation=EnvironmentIsolation.STATIC,
            filesystem_isolation=False,
            network_isolation=False,
            domain_egress_control=False,
            supports_snapshots=True,
            supports_filesystem_snapshot=True,
            supports_isolated_workspace=True,
            supports_secret_broker=self.supports_secret_broker,
            supports_gpu=False,
            supports_mounts=False,
            supports_packages=False,
            supports_browser=self.supports_browser,
            supports_desktop=False,
            supports_code_execution=False,
            supports_persistent_kernel=False,
            supports_process_pause=False,
            supports_memory_snapshot=False,
            supports_service_resume=False,
            supports_port_resume=False,
            supports_credential_rebind=self.supports_secret_broker,
            supports_agent_in_sandbox=False,
            supports_reflink=local_workspace_capabilities().supports_reflink,
            supports_overlay_mount=False,
            supports_git_worktree=(
                local_workspace_capabilities().supports_git_worktree),
            supports_readonly_shared_layer=True,
            supports_pooling=True,
            supported_os=(os.name,),
            supported_architectures=(),
            resource_limits=EnvironmentResourceLimits(),
            metadata={
                "supports_artifact_transfer": False,
                "secret_delivery_modes": list(self.secret_delivery_modes),
            },
        )

    def preflight(
        self,
        contract: EnvironmentContract,
    ) -> EnvironmentCompatibility:
        compatibility = evaluate_environment_contract(
            contract, self.capabilities())
        return compatibility

    async def create(
        self,
        request: EnvironmentCreateRequest,
    ) -> EnvironmentInstance:
        compatibility = self.preflight(request.contract)
        if not compatibility.allowed:
            raise EnvironmentCompatibilityError(compatibility)
        instance_id = f"env-{uuid.uuid4().hex[:16]}"
        instance_root = self._instance_root(instance_id)
        workspace = self._workspace_path(
            instance_id, EnvironmentKind(request.contract.kind))
        instance_root.mkdir(parents=True, exist_ok=True)
        copy_strategy = WorkspaceCopyStrategy.COPY
        if EnvironmentKind(request.contract.kind) in {
            EnvironmentKind.ISOLATED_WORKSPACE,
            EnvironmentKind.CONTAINER,
        }:
            raw_strategy = str(
                request.metadata.get("workspace_copy_strategy")
                or request.contract.metadata.get(
                    "workspace_copy_strategy") or "")
            requested_strategy = (
                WorkspaceCopyStrategy(raw_strategy)
                if raw_strategy else (
                    WorkspaceCopyStrategy.REFLINK
                    if compatibility.capabilities.supports_reflink
                    else WorkspaceCopyStrategy.COPY
                )
            )
            actual_strategy, copied, reused = await asyncio.to_thread(
                clone_tree,
                self.workspace_root,
                workspace,
                strategy=requested_strategy,
                ignore_names=self.copy_ignore_patterns,
                ignore_path=lambda path: (
                    classify_secret_path(path, self.workspace_root)
                    is not None
                ),
            )
            copy_strategy = actual_strategy
            require_cow = bool(
                request.metadata.get("require_cow")
                or request.contract.metadata.get("require_cow"))
            if (
                require_cow
                and actual_strategy is WorkspaceCopyStrategy.COPY
            ):
                shutil.rmtree(workspace, ignore_errors=True)
                raise EnvironmentCompatibilityError(
                    EnvironmentCompatibility(
                        allowed=False,
                        capabilities=compatibility.capabilities,
                        errors=(
                            "任务要求 Copy-on-Write，但本后端只能 Copy",
                        ),
                    ))
            self._workspace_metrics["snapshot_copy_bytes"] += copied
            self._workspace_metrics["snapshot_cow_reused_bytes"] += reused
        else:
            workspace = self.workspace_root
        if request.contract.workspace.enabled:
            prepare_task_workspace(
                workspace,
                request.contract.workspace,
                task_id=request.task_id,
                session_id=request.session_id,
            )
        now = time.time()
        timeout = request.contract.timeout_seconds
        instance = EnvironmentInstance(
            instance_id=instance_id,
            contract_digest=request.contract.digest,
            kind=request.contract.kind,
            state=EnvironmentState.READY,
            workspace_root=str(workspace),
            backend=compatibility.capabilities.backend,
            capabilities=compatibility.capabilities,
            task_id=request.task_id,
            session_id=request.session_id,
            created_at=now,
            updated_at=now,
            expires_at=(
                now + timeout if timeout is not None else None),
            metadata={
                **dict(request.metadata),
                "environment_contract": request.contract.to_dict(),
                "compatibility_warnings": list(compatibility.warnings),
                "workspace_copy_strategy": copy_strategy.value,
                "workspace_layers": workspace_layer_metadata(
                    self.workspace_root,
                    workspace,
                    shared_layer_paths=_shared_layer_paths(request.contract),
                    copy_strategy=copy_strategy,
                ),
            },
        )
        self._save(instance)
        if (
            request.contract.persistence.snapshot_on_start
            and not request.metadata.get("skip_snapshot_on_start", False)
        ):
            await self.snapshot(instance_id)
            instance = self.inspect(instance_id)
        return instance

    async def prepare(self, instance_id: str) -> EnvironmentInstance:
        instance = self.inspect(instance_id)
        workspace = Path(instance.workspace_root)
        try:
            workspace.mkdir(parents=True, exist_ok=True)
            raw_contract = instance.metadata.get("environment_contract")
            if isinstance(raw_contract, dict):
                contract = EnvironmentContract.from_mapping(raw_contract)
                if contract.workspace.enabled:
                    prepare_task_workspace(
                        workspace,
                        contract.workspace,
                        task_id=instance.task_id,
                        session_id=instance.session_id,
                    )
        except (OSError, ValueError) as exc:
            raise EnvironmentError(
                f"无法准备 Environment workspace: {exc}") from exc
        instance = self._replace_instance(
            instance,
            state=EnvironmentState.READY,
            updated_at=time.time(),
        )
        self._save(instance)
        return instance

    def inspect(self, instance_id: str) -> EnvironmentInstance:
        path = self._instance_root(instance_id) / "instance.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise KeyError(f"未知 Environment: {instance_id}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise EnvironmentError(
                f"读取 Environment 失败: {exc}") from exc
        if not isinstance(raw, dict):
            raise EnvironmentError("Environment 元数据必须是 object")
        return EnvironmentInstance.from_mapping(raw)

    async def snapshot(
        self,
        instance_id: str,
        *,
        purpose: str = "",
        created_by: str = "",
        dependency_lock_digest: str = "",
        external_state: Mapping[str, object] | None = None,
    ) -> EnvironmentSnapshotRef:
        started = time.perf_counter()
        instance = self.inspect(instance_id)
        workspace = Path(instance.workspace_root)
        digest = await _workspace_digest(workspace)
        size_bytes, object_count = _workspace_stats(workspace)
        snapshot_id = f"snap-{uuid.uuid4().hex[:16]}"
        snapshot_root = (
            self.state_root / "_snapshots" / instance_id / snapshot_id)
        snapshot_workspace = snapshot_root / "workspace"
        requested_strategy = WorkspaceCopyStrategy(str(
            instance.metadata.get("workspace_copy_strategy")
            or WorkspaceCopyStrategy.COPY.value))
        actual_strategy, copied, reused = await asyncio.to_thread(
            clone_tree,
            workspace,
            snapshot_workspace,
            strategy=requested_strategy,
        )
        layer_manifest = build_workspace_snapshot_manifest(
            instance,
            snapshot_id=snapshot_id,
            writable_path=snapshot_workspace,
            workspace_digest=digest,
            size_bytes=size_bytes,
            object_count=object_count,
            copy_strategy=actual_strategy,
            capabilities=local_workspace_capabilities(),
        )
        contract_raw = instance.metadata.get("environment_contract")
        contract = (
            EnvironmentContract.from_mapping(contract_raw)
            if isinstance(contract_raw, dict) else None
        )
        snapshot = EnvironmentSnapshotRef(
            snapshot_id=snapshot_id,
            environment_id=instance_id,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            workspace_digest=digest,
            image_digest=(
                contract.image.digest if contract is not None else ""),
            path=str(snapshot_workspace),
            purpose=str(purpose or ""),
            created_by=str(created_by or ""),
            parent_snapshot_id=(
                instance.snapshot_refs[-1].snapshot_id
                if instance.snapshot_refs else ""),
            size_bytes=size_bytes,
            object_count=object_count,
            snapshot_manifest_digest=_snapshot_manifest_digest(
                instance=instance,
                workspace_digest=digest,
                size_bytes=size_bytes,
                object_count=object_count,
            ),
            dependency_lock_digest=str(
                dependency_lock_digest
                or instance.metadata.get("dependency_lock_digest", "")
                or ""),
            tenant_id=str(instance.metadata.get("tenant_id") or ""),
            principal_id=str(
                instance.metadata.get("principal_id") or ""),
            project_id=str(instance.metadata.get("project_id") or ""),
            task_id=str(instance.task_id or ""),
            retention_class=StorageRetentionClass(
                str(instance.metadata.get("retention") or "task")),
            external_state=dict(external_state or {}),
            metadata={
                "workspace_root": str(workspace),
                "source_state": EnvironmentState(instance.state).value,
                "workspace_copy_strategy": actual_strategy.value,
                "workspace_snapshot_manifest": layer_manifest.to_dict(),
                "snapshot_copy_bytes": copied,
                "snapshot_cow_reused_bytes": reused,
            },
            workspace_layers=layer_manifest.to_dict(),
        )
        layer_manifest_path = snapshot_root / "workspace-layers.json"
        self._write_json(layer_manifest_path, layer_manifest.to_dict())
        self._write_json(snapshot_root / "snapshot.json", snapshot.to_dict())
        self._record_snapshot_lifecycle(snapshot)
        instance = self._replace_instance(
            instance,
            snapshot_refs=(*instance.snapshot_refs, snapshot),
            updated_at=time.time(),
        )
        self._save(instance)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self._workspace_metrics["snapshot_prepare_ms"] += elapsed_ms
        self._workspace_metrics["snapshot_copy_bytes"] += copied
        self._workspace_metrics["snapshot_cow_reused_bytes"] += reused
        if size_bytes:
            self._workspace_metrics["snapshot_write_amplification"] += (
                copied / size_bytes)
        return snapshot

    def _record_snapshot_lifecycle(
        self,
        snapshot: EnvironmentSnapshotRef,
    ) -> None:
        register = getattr(self.storage_lifecycle_registry, "put", None)
        if not callable(register):
            return
        try:
            from ...contracts.storage_lifecycle import (
                StorageLifecycleRecord,
                StorageLifecycleStatus,
                StorageObjectKind,
                StorageScope,
                StorageTemperature,
            )

            register(StorageLifecycleRecord(
                object_id=snapshot.snapshot_id,
                object_kind=StorageObjectKind.SNAPSHOT,
                scope=StorageScope(
                    tenant_id=snapshot.tenant_id,
                    principal_id=snapshot.principal_id,
                    project_id=snapshot.project_id,
                    task_id=snapshot.task_id,
                ),
                digest=snapshot.workspace_digest,
                physical_backend=snapshot.backend,
                location=snapshot.path,
                size_bytes=snapshot.size_bytes,
                created_at=snapshot.created_at,
                updated_at=snapshot.created_at,
                last_accessed_at=snapshot.created_at,
                retention_class=snapshot.retention_class,
                temperature=StorageTemperature.HOT,
                status=StorageLifecycleStatus.ACTIVE,
                terminal=True,
                metadata={
                    "environment_id": snapshot.environment_id,
                    "purpose": snapshot.purpose,
                },
            ))
            recorder = getattr(
                self.storage_lifecycle_metrics_store, "record", None)
            if callable(recorder):
                from ...contracts.storage_lifecycle import (
                    StorageLifecycleEvent,
                )

                recorder(StorageLifecycleEvent(
                    event_type="recorded",
                    object_kind=StorageObjectKind.SNAPSHOT,
                    object_id=snapshot.snapshot_id,
                    tenant_id=snapshot.tenant_id,
                    size_bytes=snapshot.size_bytes,
                ))
        except Exception:
            pass

    async def restore(
        self,
        instance_id: str,
        snapshot: EnvironmentSnapshotRef,
    ) -> EnvironmentInstance:
        started = time.perf_counter()
        instance = self.inspect(instance_id)
        if EnvironmentKind(instance.kind) not in {
            EnvironmentKind.ISOLATED_WORKSPACE,
            EnvironmentKind.CONTAINER,
        }:
            raise EnvironmentError("只允许恢复隔离工作区，拒绝覆盖用户真实工作区")
        if snapshot.contract_digest != instance.contract_digest:
            raise EnvironmentError("Snapshot 与当前 Environment Contract 不一致")
        snapshot_workspace = Path(snapshot.path)
        if not snapshot_workspace.is_dir():
            raise EnvironmentError("Snapshot workspace 不存在")
        if snapshot.snapshot_manifest_digest:
            expected_manifest_digest = _snapshot_manifest_digest(
                instance=instance,
                workspace_digest=snapshot.workspace_digest,
                size_bytes=snapshot.size_bytes,
                object_count=snapshot.object_count,
            )
            if (
                expected_manifest_digest
                != snapshot.snapshot_manifest_digest
            ):
                raise EnvironmentError("Snapshot Manifest Digest 校验失败")
        if (
            snapshot.workspace_digest
            and await _workspace_digest(snapshot_workspace)
            != snapshot.workspace_digest
        ):
            self._workspace_metrics[
                "workspace_restore_integrity_failures"] += 1
            raise EnvironmentError("Snapshot Workspace Digest 校验失败")
        raw_layers = snapshot.workspace_layers
        if raw_layers:
            manifest = WorkspaceSnapshotManifest.from_mapping(raw_layers)
            layer_errors = verify_snapshot_layers(
                manifest,
                verify_base=False,
                verify_shared=True,
            )
            if layer_errors:
                self._workspace_metrics[
                    "workspace_restore_integrity_failures"] += 1
                raise EnvironmentError(
                    "Snapshot Layer 校验失败: " + ", ".join(layer_errors))
        workspace = Path(instance.workspace_root)
        if workspace.exists():
            shutil.rmtree(workspace)
        requested_strategy = (
            WorkspaceCopyStrategy.REFLINK
            if local_workspace_capabilities().supports_reflink
            else WorkspaceCopyStrategy.COPY
        )
        _, copied, reused = await asyncio.to_thread(
            clone_tree,
            snapshot_workspace,
            workspace,
            strategy=requested_strategy,
        )
        restored_digest = await _workspace_digest(workspace)
        if (
            snapshot.workspace_digest
            and restored_digest != snapshot.workspace_digest
        ):
            self._workspace_metrics[
                "workspace_restore_integrity_failures"] += 1
            raise EnvironmentError("Restore 后 Workspace Digest 校验失败")
        restored = self._replace_instance(
            instance,
            state=EnvironmentState.READY,
            updated_at=time.time(),
            metadata={
                **dict(instance.metadata),
                "restored_snapshot_id": snapshot.snapshot_id,
            },
        )
        self._save(restored)
        self._workspace_metrics["restore_prepare_ms"] += (
            time.perf_counter() - started) * 1000.0
        self._workspace_metrics["restore_copy_bytes"] += copied
        self._workspace_metrics["snapshot_cow_reused_bytes"] += reused
        return restored

    async def dispose(self, instance_id: str) -> bool:
        try:
            instance = self.inspect(instance_id)
        except KeyError:
            return False
        instance_root = self._instance_root(instance_id)
        disposed = self._replace_instance(
            instance,
            state=EnvironmentState.DISPOSED,
            updated_at=time.time(),
        )
        self._save(disposed)
        if EnvironmentKind(instance.kind) in {
            EnvironmentKind.ISOLATED_WORKSPACE,
            EnvironmentKind.CONTAINER,
        }:
            try:
                shutil.rmtree(instance_root)
            except OSError as exc:
                raise EnvironmentError(
                    f"清理 Environment 失败: {exc}") from exc
        return True

    async def workspace_digest(self, instance_id: str) -> str:
        instance = self.inspect(instance_id)
        return await _workspace_digest(Path(instance.workspace_root))

    def workspace_storage_metrics(self) -> dict[str, object]:
        metrics: dict[str, object] = dict(self._workspace_metrics)
        shared_metrics = getattr(self.shared_cache, "metrics", None)
        if callable(shared_metrics):
            metrics.update(shared_metrics())
        return metrics

    async def update_metadata(
        self,
        instance_id: str,
        metadata: Mapping[str, object],
    ) -> EnvironmentInstance:
        instance = self.inspect(instance_id)
        updated = self._replace_instance(
            instance,
            updated_at=time.time(),
            metadata={
                **dict(instance.metadata),
                **dict(metadata),
            },
        )
        self._save(updated)
        return updated

    async def reset(
        self,
        instance_id: str,
        snapshot: Optional[EnvironmentSnapshotRef] = None,
    ) -> EnvironmentInstance:
        instance = self.inspect(instance_id)
        selected = snapshot or (
            instance.snapshot_refs[-1] if instance.snapshot_refs else None)
        if selected is None:
            raise EnvironmentError("Environment 没有可用于 Reset 的 Snapshot")
        return await self.restore(instance_id, selected)

    async def scripted_reset(self, instance_id: str) -> EnvironmentInstance:
        instance = self.inspect(instance_id)
        raw_contract = instance.metadata.get("environment_contract")
        if not isinstance(raw_contract, Mapping):
            raise EnvironmentError("Environment 缺少 contract，无法 Scripted Reset")
        contract = EnvironmentContract.from_mapping(raw_contract)
        reset_command = contract.metadata.get("reset_command")
        if not reset_command:
            raise EnvironmentError(
                "Environment Contract 未声明 metadata.reset_command")
        workspace = Path(instance.workspace_root)
        process = await asyncio.create_subprocess_shell(
            str(reset_command),
            cwd=workspace,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            raise EnvironmentError(
                "Scripted Reset 失败: "
                + stderr.decode("utf-8", errors="replace")[:500])
        reset = self._replace_instance(
            instance,
            state=EnvironmentState.READY,
            updated_at=time.time(),
            metadata={
                **dict(instance.metadata),
                "last_reset": {
                    "mode": "scripted",
                    "stdout": stdout.decode(
                        "utf-8", errors="replace")[:500],
                    "return_code": process.returncode,
                },
            },
        )
        self._save(reset)
        return reset

    async def fork(
        self,
        instance_id: str,
        *,
        count: int = 1,
        branch_metadata: Sequence[Mapping[str, object]] = (),
        parent_snapshot: EnvironmentSnapshotRef | None = None,
    ) -> tuple[EnvironmentInstance, ...]:
        started = time.perf_counter()
        source = self.inspect(instance_id)
        if EnvironmentKind(source.kind) not in {
            EnvironmentKind.ISOLATED_WORKSPACE,
            EnvironmentKind.CONTAINER,
        }:
            raise EnvironmentError("只有隔离 Environment 可以 Fork")
        raw_contract = source.metadata.get("environment_contract")
        if not isinstance(raw_contract, dict):
            raise EnvironmentError("Environment 缺少 contract，无法 Fork")
        contract = EnvironmentContract.from_mapping(raw_contract)
        snapshot = parent_snapshot or await self.snapshot(
            instance_id,
            purpose="fork_parent",
            created_by="environment-provisioner",
        )
        output: list[EnvironmentInstance] = []
        for index in range(max(1, min(int(count), 100))):
            metadata = (
                dict(branch_metadata[index])
                if index < len(branch_metadata) else {}
            )
            forked = await self.create(EnvironmentCreateRequest(
                contract=contract,
                task_id=source.task_id,
                session_id=source.session_id,
                metadata={
                    "forked_from": instance_id,
                    "fork_snapshot_id": snapshot.snapshot_id,
                    **metadata,
                },
            ))
            workspace = Path(forked.workspace_root)
            if workspace.exists():
                shutil.rmtree(workspace)
            strategy = (
                WorkspaceCopyStrategy.REFLINK
                if local_workspace_capabilities().supports_reflink
                else WorkspaceCopyStrategy.COPY
            )
            _, copied, reused = await asyncio.to_thread(
                clone_tree,
                Path(snapshot.path),
                workspace,
                strategy=strategy,
            )
            self._workspace_metrics["fork_copy_bytes"] += copied
            self._workspace_metrics["snapshot_cow_reused_bytes"] += reused
            if (
                snapshot.workspace_digest
                and await _workspace_digest(workspace)
                != snapshot.workspace_digest
            ):
                self._workspace_metrics[
                    "fork_validation_failures"] += 1
                await self.dispose(forked.instance_id)
                raise EnvironmentError("Fork Workspace Digest 校验失败")
            output.append(forked)
        self._workspace_metrics["fork_prepare_ms"] += (
            time.perf_counter() - started) * 1000.0
        return tuple(output)

    async def gc_snapshots(
        self,
        *,
        now: Optional[float] = None,
        max_age_seconds: Optional[float] = None,
        keep_latest_per_environment: int = 1,
        dry_run: bool = False,
    ) -> tuple[str, ...]:
        root = self.state_root / "_snapshots"
        if not root.is_dir():
            return ()
        current = time.time() if now is None else float(now)
        keep_count = max(0, int(keep_latest_per_environment))
        removed: list[str] = []
        for environment_root in sorted(root.iterdir()):
            if not environment_root.is_dir():
                continue
            snapshots: list[EnvironmentSnapshotRef] = []
            for path in sorted(environment_root.glob("*/snapshot.json")):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    snapshots.append(EnvironmentSnapshotRef.from_mapping(raw))
                except (OSError, TypeError, ValueError, json.JSONDecodeError):
                    continue
            snapshots.sort(
                key=lambda item: (item.created_at, item.snapshot_id),
                reverse=True,
            )
            protected = {
                item.snapshot_id for item in snapshots[:keep_count]
            }
            protected.update(
                item.snapshot_id for item in snapshots
                if self._snapshot_has_strong_reference(item.snapshot_id)
            )
            environment_removed: list[str] = []
            for item in snapshots:
                if item.snapshot_id in protected:
                    continue
                if (
                    max_age_seconds is not None
                    and current - item.created_at
                    < max(0.0, float(max_age_seconds))
                ):
                    continue
                removed.append(item.snapshot_id)
                environment_removed.append(item.snapshot_id)
                if not dry_run:
                    snapshot_root = environment_root / item.snapshot_id
                    if snapshot_root.is_dir():
                        shutil.rmtree(snapshot_root)
                    self._mark_snapshot_lifecycle_deleted(
                        item.snapshot_id)
            if environment_removed and not dry_run:
                try:
                    instance = self.inspect(environment_root.name)
                except (KeyError, EnvironmentError):
                    continue
                retained = tuple(
                    item for item in instance.snapshot_refs
                    if item.snapshot_id not in environment_removed
                )
                self._save(self._replace_instance(
                    instance,
                    snapshot_refs=retained,
                    updated_at=time.time(),
                ))
        return tuple(removed)

    async def purge_environment_snapshots(
        self,
        environment_id: str,
    ) -> tuple[str, ...]:
        safe = "".join(
            char if char.isalnum() or char in "-_" else "_"
            for char in str(environment_id or "")
        )
        if not safe:
            return ()
        snapshot_root = self.state_root / "_snapshots" / safe
        if not snapshot_root.is_dir():
            return ()
        removed: list[str] = []
        for path in tuple(snapshot_root.iterdir()):
            if not path.is_dir():
                continue
            if self._snapshot_has_strong_reference(path.name):
                continue
            shutil.rmtree(path)
            self._mark_snapshot_lifecycle_deleted(path.name)
            removed.append(path.name)
        try:
            snapshot_root.rmdir()
        except OSError:
            pass
        return tuple(removed)

    def delete_snapshot(
        self,
        snapshot_id: str,
        path: str,
    ) -> bool:
        snapshot_id = str(snapshot_id or "").strip()
        if not snapshot_id or self._snapshot_has_strong_reference(snapshot_id):
            return False
        snapshot_root = Path(path).parent
        if snapshot_root.name != snapshot_id or not snapshot_root.is_dir():
            return False
        environment_id = snapshot_root.parent.name
        try:
            shutil.rmtree(snapshot_root)
        except OSError:
            return False
        self._mark_snapshot_lifecycle_deleted(snapshot_id)
        try:
            instance = self.inspect(environment_id)
        except (KeyError, EnvironmentError):
            return True
        retained = tuple(
            item for item in instance.snapshot_refs
            if item.snapshot_id != snapshot_id
        )
        self._save(self._replace_instance(
            instance,
            snapshot_refs=retained,
            updated_at=time.time(),
        ))
        return True

    def _snapshot_has_strong_reference(self, snapshot_id: str) -> bool:
        references_to = getattr(
            self.object_reference_registry,
            "references_to",
            None,
        )
        if not callable(references_to):
            return False
        try:
            return bool(references_to(snapshot_id, strong_only=True))
        except Exception:
            return True

    def _mark_snapshot_lifecycle_deleted(self, snapshot_id: str) -> None:
        get = getattr(self.storage_lifecycle_registry, "get", None)
        register = getattr(self.storage_lifecycle_registry, "put", None)
        if not callable(get) or not callable(register):
            return
        try:
            from dataclasses import replace
            from ...contracts.storage_lifecycle import (
                StorageLifecycleStatus,
                StorageTemperature,
            )

            current = get(snapshot_id)
            if current is not None:
                register(replace(
                    current,
                    status=StorageLifecycleStatus.DELETED,
                    temperature=StorageTemperature.ARCHIVED,
                ))
        except Exception:
            pass

    def _instance_root(self, instance_id: str) -> Path:
        safe = "".join(
            char if char.isalnum() or char in "-_" else "_"
            for char in str(instance_id)
        )
        if not safe:
            raise KeyError("非法 Environment id")
        return self.state_root / safe

    def _workspace_path(
        self,
        instance_id: str,
        kind: EnvironmentKind | str,
    ) -> Path:
        if EnvironmentKind(kind) is EnvironmentKind.LOCAL_WORKSPACE:
            return self.workspace_root
        return self._instance_root(instance_id) / "workspace"

    async def _copy_workspace(self, source: Path, target: Path) -> None:
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            source,
            target,
            symlinks=True,
            ignore=self._ignore_workspace_entries,
        )

    def _ignore_workspace_entries(
        self,
        directory: str,
        names: list[str],
    ) -> set[str]:
        ignored = {
            name for name in names
            if name in self.copy_ignore_patterns
        }
        base = Path(directory)
        for name in names:
            if name in ignored:
                continue
            candidate = base / name
            try:
                if (
                    self.state_root not in (
                        candidate,
                        *candidate.parents,
                    )
                    and classify_secret_path(candidate, self.workspace_root)
                ):
                    ignored.add(name)
            except (OSError, ValueError):
                continue
        return ignored

    def _replace_instance(
        self,
        instance: EnvironmentInstance,
        *,
        state: EnvironmentState | str | None = None,
        snapshot_refs: Optional[tuple[EnvironmentSnapshotRef, ...]] = None,
        updated_at: Optional[float] = None,
        metadata: Optional[dict[str, object]] = None,
    ) -> EnvironmentInstance:
        return EnvironmentInstance(
            instance_id=instance.instance_id,
            contract_digest=instance.contract_digest,
            kind=instance.kind,
            state=state or instance.state,
            workspace_root=instance.workspace_root,
            backend=instance.backend,
            capabilities=instance.capabilities,
            task_id=instance.task_id,
            session_id=instance.session_id,
            created_at=instance.created_at,
            updated_at=updated_at or time.time(),
            expires_at=instance.expires_at,
            snapshot_refs=(
                snapshot_refs
                if snapshot_refs is not None else instance.snapshot_refs),
            metadata=(
                metadata if metadata is not None else dict(instance.metadata)),
        )

    def _save(self, instance: EnvironmentInstance) -> None:
        root = self._instance_root(instance.instance_id)
        root.mkdir(parents=True, exist_ok=True)
        self._write_json(root / "instance.json", instance.to_dict())

    def _write_json(self, path: Path, value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        line = json.dumps(
            value, ensure_ascii=False, sort_keys=True, default=str)
        if self.redactor is not None:
            line = self.redactor.redact(line)
        temporary.write_text(line + "\n", encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        temporary.replace(path)


async def _workspace_digest(root: Path) -> str:
    digest = hashlib.sha256()
    if not root.is_dir():
        return digest.hexdigest()
    for path in sorted(root.rglob("*")):
        if path.is_dir() or path.is_symlink():
            if path.is_symlink():
                digest.update(f"L:{path.relative_to(root)}\n".encode())
                digest.update(os.readlink(path).encode())
            continue
        if not path.is_file():
            continue
        digest.update(f"F:{path.relative_to(root)}\n".encode())
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


def _workspace_stats(root: Path) -> tuple[int, int]:
    size_bytes = 0
    object_count = 0
    if not root.is_dir():
        return 0, 0
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            object_count += 1
            try:
                size_bytes += path.stat().st_size
            except OSError:
                continue
    return size_bytes, object_count


def _shared_layer_paths(contract: EnvironmentContract) -> tuple[str, ...]:
    raw = contract.metadata.get("shared_layer_paths")
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return ()
    return tuple(
        str(item).strip() for item in raw if str(item).strip())


def _snapshot_manifest_digest(
    *,
    instance: EnvironmentInstance,
    workspace_digest: str,
    size_bytes: int,
    object_count: int,
) -> str:
    return hashlib.sha256(json.dumps(
        {
            "contract_digest": instance.contract_digest,
            "workspace_digest": workspace_digest,
            "size_bytes": size_bytes,
            "object_count": object_count,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


__all__ = [
    "EnvironmentCompatibilityError",
    "EnvironmentError",
    "LocalEnvironmentProvisioner",
]
