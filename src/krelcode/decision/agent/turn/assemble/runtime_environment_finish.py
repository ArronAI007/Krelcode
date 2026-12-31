"""Environment completion for a turn: release, workspace completion and affinity."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type"

from __future__ import annotations

from dataclasses import replace
from typing import Mapping
from krelcode.contracts.architecture import ResourceKind, ResourceRef
from krelcode.contracts.state_pointers import ObjectReference
from krelcode.contracts.checkpoint import CheckpointTrigger
from krelcode.contracts.environment import EnvironmentSnapshotRef
from krelcode.contracts.environment_runtime import EnvironmentLease
from krelcode.contracts.workspace_lifecycle import DependencySnapshot, SessionAffinity
from .runtime_environment_support import (
    EnvironmentQueryHost,
    _restore_expectation,
    _running_fallback,
    _snapshot_from_workspace_continuation,
    _string_tuple,
    _unconfirmed_side_effect_ids,
    _validate_restore_expectation,
    _workspace_mount_policies,
)


class EnvironmentFinishMixin:
        async def _finish_environment_for_task(
            self: EnvironmentQueryHost,
            task_id: str,
            success: bool,
            *,
            capture_snapshot: bool | None = None,
        ) -> None:
            lease = self._environment_leases.pop(task_id, None)
            if lease is None:
                suspended = self._suspended_environments.pop(task_id, None)
                if suspended is not None and self.workspace_store is not None:
                    workspace_id = str(
                        suspended.metadata.get("workspace_id") or "")
                    if workspace_id:
                        self.workspace_store.clear_lease(
                            workspace_id,
                            expected_lease_id=str(
                                suspended.metadata.get(
                                    "workspace_lease_id") or ""),
                            expected_generation=int(str(
                                suspended.metadata.get(
                                    "workspace_generation") or 0)),
                            execution_epoch=int(str(
                                suspended.metadata.get(
                                    "execution_epoch") or 0)),
                            fence_token=str(
                                suspended.metadata.get("fence_token") or ""),
                        )
                return
            await self._finish_environment_lease(
                lease, success=success, capture_snapshot=capture_snapshot)


        async def _finish_environment_lease(
            self: EnvironmentQueryHost,
            lease: EnvironmentLease,
            success: bool,
            *,
            capture_snapshot: bool | None = None,
        ) -> None:
            if self.environment_lifecycle is None:
                return
            has_workspace_lease = bool(
                str(lease.metadata.get("workspace_lease_id") or ""))
            try:
                release = getattr(self.environment_pool, "release", None)
                if callable(release):
                    completion = await release(
                        lease,
                        success=success,
                        actor="runtime",
                        keep_for_reuse=lease.contract.persistence.retain_workspace,
                        capture_snapshot=capture_snapshot,
                    )
                else:
                    completion = await self.environment_lifecycle.finish(
                        lease,
                        success=success,
                        actor="runtime",
                        capture_snapshot=capture_snapshot,
                    )
                if has_workspace_lease:
                    self._record_workspace_completion(lease, completion)
            except Exception as exc:
                self.last_close_errors = (
                    *self.last_close_errors,
                    f"environment lifecycle: {type(exc).__name__}: {exc}",
                )
                if has_workspace_lease:
                    self._clear_workspace_lease(lease)


        def _clear_workspace_lease(
            self: EnvironmentQueryHost,
            lease: EnvironmentLease,
        ) -> None:
            if self.workspace_store is None:
                return
            workspace_id = str(lease.metadata.get("workspace_id") or "")
            clear = getattr(self.workspace_store, "clear_lease", None)
            if not workspace_id or not callable(clear):
                return
            try:
                clear(
                    workspace_id,
                    expected_lease_id=str(
                        lease.metadata.get("workspace_lease_id") or ""),
                    expected_generation=int(str(
                        lease.metadata.get("workspace_generation") or 0)),
                    execution_epoch=int(str(
                        lease.metadata.get("execution_epoch") or 0)),
                    fence_token=str(lease.metadata.get("fence_token") or ""),
                )
            except Exception as exc:
                self.last_close_errors = (
                    *self.last_close_errors,
                    f"workspace lease cleanup: {type(exc).__name__}: {exc}",
                )


        def _record_workspace_completion(
            self: EnvironmentQueryHost,
            lease: EnvironmentLease,
            completion: object,
        ) -> None:
            if self.workspace_store is None:
                return
            workspace_id = str(lease.metadata.get("workspace_id") or "")
            if not workspace_id:
                return
            snapshot = getattr(completion, "snapshot_ref", None)
            dependency_snapshot_raw = lease.metadata.get("dependency_snapshot")
            dependency_snapshot = (
                DependencySnapshot.from_mapping(dependency_snapshot_raw)
                if (
                    isinstance(dependency_snapshot_raw, Mapping)
                    and dependency_snapshot_raw.get("snapshot_id")
                ) else None
            )
            workspace = self.workspace_store.record_completion(
                workspace_id,
                environment_id=str(getattr(completion, "environment_id", "")),
                expected_lease_id=str(
                    lease.metadata.get("workspace_lease_id") or ""),
                expected_generation=int(str(
                    lease.metadata.get("workspace_generation") or 0)),
                execution_epoch=int(str(
                    lease.metadata.get("execution_epoch") or 0)),
                fence_token=str(lease.metadata.get("fence_token") or ""),
                snapshot=(
                    snapshot.to_dict()
                    if isinstance(snapshot, EnvironmentSnapshotRef) else None
                ),
                dependency_layer_id=str(
                    lease.metadata.get("dependency_layer_id") or ""),
                dependency_snapshot=dependency_snapshot,
                image_digest=str(lease.metadata.get("image_digest") or ""),
                service_refs=_string_tuple(lease.metadata.get("service_refs")),
                browser_state_ref=str(
                    lease.metadata.get("browser_state_ref") or ""),
            )
            snapshot_id = (
                str(getattr(snapshot, "snapshot_id", "") or "")
                if isinstance(snapshot, EnvironmentSnapshotRef) else "")
            artifact_ref_ids: list[str] = []
            evidence_ref_ids: list[str] = []
            reference_registry = getattr(
                self, "object_reference_registry", None)
            add_reference = getattr(reference_registry, "add", None)
            update_pointer = getattr(
                self.task_runtime, "update_state_pointer", None)
            if callable(update_pointer) and lease.task_id:
                update_pointer(
                    lease.task_id,
                    workspace_id=workspace.workspace_id,
                    workspace_generation=workspace.generation,
                    workspace_snapshot_id=(
                        workspace.latest_continuation.snapshot_id
                        if workspace.latest_continuation is not None else ""),
                )
            put_resource = getattr(
                getattr(self, "data_plane_port", None), "put", None)
            if callable(put_resource):
                put_resource(ResourceRef(
                    ref_id="",
                    kind=ResourceKind.WORKSPACE,
                    stable_id=workspace.workspace_id,
                    version=str(workspace.generation),
                    generation=workspace.generation,
                    uri=f"workspace:{workspace.workspace_id}",
                    task_id=lease.task_id,
                    owner_principal_id=workspace.owner_principal_id,
                    storage_backend="workspace_store",
                    retention=workspace.retention,
                    metadata={
                        "environment_id": str(
                            getattr(completion, "environment_id", "")),
                        "snapshot_id": (
                            snapshot.snapshot_id
                            if isinstance(snapshot, EnvironmentSnapshotRef)
                            else ""),
                    },
                ))
                manifest_id = str(
                    getattr(completion, "workspace_manifest_id", "") or "")
                if manifest_id:
                    put_resource(ResourceRef(
                        ref_id="",
                        kind=ResourceKind.EVIDENCE,
                        stable_id=manifest_id,
                        uri=str(
                            getattr(
                                completion, "workspace_manifest_path", "") or ""),
                        task_id=lease.task_id,
                        owner_principal_id=workspace.owner_principal_id,
                        storage_backend="workspace_manifest",
                        content_type="application/json",
                        retention=workspace.retention,
                        metadata={
                            "evidence_type": "workspace_manifest",
                            "environment_id": str(
                                getattr(completion, "environment_id", "")),
                        },
                    ))
                    evidence_ref_ids.append(manifest_id)
                    if callable(add_reference):
                        add_reference(ObjectReference(
                            reference_id="",
                            source_object_id=lease.task_id,
                            target_object_id=manifest_id,
                            reference_type="task_evidence",
                            created_by_task=lease.task_id,
                        ))
                artifacts = getattr(completion, "artifacts", ())
                for artifact in artifacts:
                    artifact_id = str(
                        getattr(artifact, "artifact_id", "")
                        or getattr(artifact, "id", "")
                        or "")
                    if not artifact_id:
                        continue
                    put_resource(ResourceRef(
                        ref_id="",
                        kind=ResourceKind.ARTIFACT,
                        stable_id=artifact_id,
                        version=str(getattr(artifact, "version", "") or ""),
                        digest=str(getattr(artifact, "digest", "") or ""),
                        uri=str(
                            getattr(artifact, "uri", "")
                            or getattr(artifact, "path", "")
                            or ""),
                        task_id=lease.task_id,
                        owner_principal_id=workspace.owner_principal_id,
                        storage_backend="artifact_store",
                        content_type=str(
                            getattr(artifact, "content_type", "") or ""),
                        retention=workspace.retention,
                    ))
                    artifact_ref_ids.append(artifact_id)
                    if callable(add_reference):
                        add_reference(ObjectReference(
                            reference_id="",
                            source_object_id=lease.task_id,
                            target_object_id=artifact_id,
                            reference_type="task_artifact",
                            created_by_task=lease.task_id,
                        ))
                if callable(add_reference):
                    add_reference(ObjectReference(
                        reference_id="",
                        source_object_id=lease.task_id,
                        target_object_id=workspace.workspace_id,
                        reference_type="task_workspace",
                        created_by_task=lease.task_id,
                    ))
                    if snapshot_id:
                        add_reference(ObjectReference(
                            reference_id="",
                            source_object_id=workspace.workspace_id,
                            target_object_id=snapshot_id,
                            reference_type="workspace_snapshot",
                            strong=True,
                            created_by_task=lease.task_id,
                        ))
                        add_reference(ObjectReference(
                            reference_id="",
                            source_object_id=lease.task_id,
                            target_object_id=snapshot_id,
                            reference_type="task_workspace_snapshot",
                            strong=True,
                            created_by_task=lease.task_id,
                        ))
                record_workspace_state = getattr(
                    self.task_runtime, "record_workspace_state", None)
                if callable(record_workspace_state) and lease.task_id:
                    record_workspace_state(
                        lease.task_id,
                        workspace_generation=workspace.generation,
                        workspace_snapshot_id=(
                            workspace.latest_continuation.snapshot_id
                            if workspace.latest_continuation is not None else ""),
                        artifact_refs=tuple(artifact_ref_ids),
                        evidence_refs=tuple(evidence_ref_ids),
                    )
                elif callable(update_pointer) and lease.task_id:
                    update_pointer(
                        lease.task_id,
                        workspace_generation=workspace.generation,
                        workspace_snapshot_id=(
                            workspace.latest_continuation.snapshot_id
                            if workspace.latest_continuation is not None else ""),
                        artifact_refs=tuple(artifact_ref_ids),
                        evidence_refs=tuple(evidence_ref_ids),
                    )
            self._upsert_affinity(
                workspace,
                session_id=lease.session_id or self._session_id,
                principal_id=str(lease.metadata.get("principal_id") or ""),
                active_environment_id="",
                active_environment_lease_id="",
                active_workspace_lease_id="",
            )
            record_continuation = (
                getattr(self.task_runtime, "record_continuation", None)
                if self.task_runtime is not None else None
            )
            terminal_task = False
            terminal_state = None
            inspect_terminal = getattr(self.task_runtime, "inspect", None)
            if callable(inspect_terminal):
                try:
                    terminal_state = inspect_terminal(lease.task_id)
                    terminal_task = bool(
                        getattr(terminal_state.status, "terminal", False))
                except (KeyError, RuntimeError):
                    terminal_task = False
            if (
                not terminal_task
                and
                workspace.latest_continuation is not None
                and callable(record_continuation)
                and lease.task_id
            ):
                try:
                    if terminal_state is not None:
                        continuation = getattr(
                            terminal_state, "continuation", None)
                        if continuation is not None:
                            record_continuation(
                                lease.task_id,
                                replace(
                                    continuation,
                                    workspace_continuation=(
                                        workspace.latest_continuation),
                                ),
                            )
                except (KeyError, RuntimeError, TypeError, ValueError):
                    pass
            checkpoint = getattr(
                self.task_runtime, "request_checkpoint", None)
            if callable(checkpoint) and lease.task_id and not terminal_task:
                checkpoint(
                    lease.task_id,
                    CheckpointTrigger.WORKSPACE_CHANGE,
                    reason="workspace completion recorded",
                    metadata={
                        "workspace_id": workspace.workspace_id,
                        "workspace_generation": workspace.generation,
                        "workspace_snapshot_id": (
                            workspace.latest_continuation.snapshot_id
                            if workspace.latest_continuation is not None else ""),
                        "artifact_count": len(artifact_ref_ids),
                        "evidence_count": len(evidence_ref_ids),
                    },
                )


        def _upsert_affinity(
            self: EnvironmentQueryHost,
            workspace: object,
            *,
            session_id: str,
            principal_id: str,
            active_environment_id: str,
            active_environment_lease_id: str,
            active_workspace_lease_id: str,
        ) -> None:
            put = getattr(
                getattr(self, "affinity_store", None), "put", None)
            if not callable(put) or not session_id:
                return
            latest = getattr(workspace, "latest_continuation", None)
            try:
                put(SessionAffinity(
                    session_id=session_id,
                    workspace_id=str(getattr(workspace, "workspace_id", "")),
                    principal_id=principal_id,
                    
                    project_id=str(getattr(workspace, "project_id", "")),
                    active_environment_id=active_environment_id,
                    active_environment_lease_id=active_environment_lease_id,
                    active_workspace_lease_id=active_workspace_lease_id,
                    current_generation=int(
                        getattr(workspace, "generation", 0) or 0),
                    current_snapshot_id=str(
                        getattr(latest, "snapshot_id", "") or ""),
                ))
            except (TypeError, ValueError):
                return
