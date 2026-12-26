"""Durable project workspace index independent of Environment instances."""
from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import json
import hashlib
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from krelcode.contracts.workspace_lifecycle import DependencySnapshot, ProjectWorkspace, WorkspaceContinuation, WorkspaceLease, WorkspaceLeaseAcquisition
from krelcode.contracts.workspace_runtime import ProjectWorkspaceStatus, WorkspaceAccessDecision, WorkspaceLeaseAcquireMode, WorkspaceLeaseConflict, WorkspaceLeaseMode, WorkspacePublishConflict
from krelcode.contracts.workspace_control import WorkspaceFencingEvent, WorkspaceFencingEventType
from krelcode.core.durable_files import atomic_write_text


class ProjectWorkspaceStoreError(RuntimeError):
    pass


class LocalProjectWorkspaceStore:
    def __init__(
        self,
        path: Path | None = None,
        *,
        root: Path | None = None,
        metrics_store: object | None = None,
        require_fence: bool = False,
    ) -> None:
        if path is None:
            if root is None:
                raise ValueError("ProjectWorkspaceStore 需要 path 或 root")
            path = WorkspaceLayout.for_workspace(Path(root)).workspace_index
        self.path = Path(path)
        self.metrics_store = metrics_store
        self.require_fence = bool(require_fence)
        self._lock = threading.RLock()
        self._records: dict[str, ProjectWorkspace] = {}
        self._load()

    def get(self, workspace_id: str) -> ProjectWorkspace | None:
        with self._lock:
            return self._records.get(str(workspace_id or ""))

    def get_or_create(
        self,
        workspace_id: str,
        *,
        principal_id: str = "",
        tenant_id: str = "",
        project_id: str = "",
        session_id: str = "",
        retention: str = "project",
    ) -> ProjectWorkspace:
        with self._lock:
            existing = self._records.get(workspace_id)
            if existing is not None:
                decision = self.authorize(
                    workspace_id,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )
                if not decision.allowed:
                    raise ProjectWorkspaceStoreError(decision.reason)
                return existing
            now = time.time()
            created = ProjectWorkspace(
                workspace_id=workspace_id,
                owner_principal_id=principal_id,
                tenant_id=tenant_id,
                project_id=project_id,
                session_id=session_id,
                retention=retention,
                created_at=now,
                updated_at=now,
            )
            self._records[workspace_id] = created
            self._save()
            return created

    def authorize(
        self,
        workspace_id: str,
        *,
        principal_id: str,
        tenant_id: str,
        project_id: str = "",
    ) -> WorkspaceAccessDecision:
        with self._lock:
            current = self._records.get(workspace_id)
            if current is None:
                return WorkspaceAccessDecision(
                    allowed=False,
                    workspace_id=workspace_id,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    reason="Workspace 不存在",
                )
            if tenant_id and current.tenant_id and tenant_id != current.tenant_id:
                return WorkspaceAccessDecision(
                    allowed=False,
                    workspace_id=workspace_id,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    reason="Workspace tenant 不匹配",
                )
            if project_id:
                allowed = (
                    bool(current.project_id)
                    and project_id == current.project_id
                    and (
                        not tenant_id
                        or not current.tenant_id
                        or tenant_id == current.tenant_id
                    )
                )
                return WorkspaceAccessDecision(
                    allowed=allowed,
                    workspace_id=workspace_id,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    basis="tenant_project_scope" if allowed else "",
                    reason="" if allowed else "Principal 不属于该 Project Workspace",
                )
            allowed = (
                (not principal_id and not current.owner_principal_id)
                or (
                    bool(principal_id)
                    and
                    not current.owner_principal_id
                    or principal_id == current.owner_principal_id
                )
            )
            return WorkspaceAccessDecision(
                allowed=allowed,
                workspace_id=workspace_id,
                principal_id=principal_id,
                tenant_id=tenant_id,
                project_id=project_id,
                basis="owner_principal" if allowed else "",
                reason="" if allowed else "Workspace 不属于当前 Principal",
            )

    def record_lease(self, lease: WorkspaceLease) -> ProjectWorkspace:
        return self.acquire_lease(lease).workspace

    def acquire_lease(
        self,
        lease: WorkspaceLease,
        *,
        now: float | None = None,
    ) -> WorkspaceLeaseAcquisition:
        with self._lock:
            current = self._require(lease.workspace_id)
            decision = self.authorize(
                lease.workspace_id,
                principal_id=lease.principal_id,
                tenant_id=current.tenant_id,
                project_id=current.project_id,
            )
            if not decision.allowed:
                raise ProjectWorkspaceStoreError(decision.reason)
            acquisition = _acquire_workspace_lease(
                current,
                lease,
                now=time.time() if now is None else float(now),
                require_fence=self.require_fence,
            )
            self._records[acquisition.workspace.workspace_id] = (
                acquisition.workspace)
            self._save()
            if acquisition.takeover_expired:
                self._record_metric(
                    WorkspaceFencingEventType.LEASE_EXPIRED,
                    current,
                    current.lease_id,
                )
            if acquisition.takeover:
                self._record_metric(
                    WorkspaceFencingEventType.LEASE_TAKEOVER,
                    acquisition.workspace,
                    acquisition.lease.lease_id,
                )
            return acquisition

    def record_completion(
        self,
        workspace_id: str,
        *,
        environment_id: str,
        expected_lease_id: str = "",
        expected_generation: int | None = None,
        execution_epoch: int = 0,
        fence_token: str = "",
        allow_expired_lease: bool = False,
        now: float | None = None,
        snapshot: Mapping[str, object] | None = None,
        dependency_layer_id: str = "",
        dependency_snapshot: DependencySnapshot | None = None,
        image_digest: str = "",
        service_refs: tuple[str, ...] = (),
        browser_state_ref: str = "",
    ) -> ProjectWorkspace:
        with self._lock:
            current = self._require(workspace_id)
            try:
                _validate_publish_lease(
                    current,
                    expected_lease_id=expected_lease_id,
                    expected_generation=expected_generation,
                    execution_epoch=execution_epoch,
                    fence_token=fence_token,
                    require_fence=self.require_fence,
                    allow_expired_lease=allow_expired_lease,
                    now=time.time() if now is None else float(now),
                )
            except WorkspacePublishConflict as exc:
                self._record_metric(
                    (
                        WorkspaceFencingEventType.GENERATION_CONFLICT
                        if "Generation" in str(exc)
                        else WorkspaceFencingEventType.PUBLISH_CONFLICT
                    ),
                    current,
                    expected_lease_id,
                )
                raise
            generation = current.generation + 1
            raw_workspace_layers = (
                snapshot.get("workspace_layers")
                if isinstance(snapshot, Mapping) else None
            )
            continuation = WorkspaceContinuation(
                workspace_id=workspace_id,
                generation=generation,
                environment_id=environment_id,
                snapshot_id=str((snapshot or {}).get("snapshot_id") or ""),
                snapshot_contract_digest=str(
                    (snapshot or {}).get("contract_digest") or ""),
                snapshot_workspace_digest=str(
                    (snapshot or {}).get("workspace_digest") or ""),
                snapshot_path=str((snapshot or {}).get("path") or ""),
                snapshot_backend=str(
                    (snapshot or {}).get("backend") or ""),
                image_digest=image_digest,
                dependency_layer_id=dependency_layer_id,
                dependency_snapshot=dependency_snapshot,
                service_refs=service_refs,
                browser_state_ref=browser_state_ref,
                workspace_layers=(
                    dict(raw_workspace_layers)
                    if isinstance(raw_workspace_layers, Mapping)
                    else {}
                ),
            )
            updated = replace(
                current,
                generation=generation,
                status=ProjectWorkspaceStatus.IDLE,
                latest_environment_id=environment_id,
                latest_continuation=continuation,
                lease_id="",
                lease_task_id="",
                lease_execution_epoch=0,
                lease_fence_token="",
                lease_expires_at=None,
                updated_at=time.time(),
            )
            self._records[workspace_id] = updated
            self._save()
            return updated

    def clear_lease(
        self,
        workspace_id: str,
        *,
        expected_lease_id: str = "",
        expected_generation: int | None = None,
        execution_epoch: int = 0,
        fence_token: str = "",
    ) -> ProjectWorkspace | None:
        with self._lock:
            current = self._records.get(workspace_id)
            if current is None:
                return None
            if self.require_fence and current.lease_id and not expected_lease_id:
                raise WorkspaceLeaseConflict(
                    "Workspace Lease 清理缺少 Lease 证据")
            if expected_lease_id and current.lease_id != expected_lease_id:
                self._record_metric(
                    WorkspaceFencingEventType.STALE_WRITE_REJECTED,
                    current,
                    expected_lease_id,
                )
                raise WorkspaceLeaseConflict(
                    "Workspace Lease 已变化，拒绝旧副本清理")
            if expected_generation and (
                current.generation != expected_generation
            ):
                self._record_metric(
                    WorkspaceFencingEventType.GENERATION_CONFLICT,
                    current,
                    expected_lease_id,
                )
                raise WorkspacePublishConflict(
                    f"Workspace Generation 冲突: "
                    f"{current.generation} != {expected_generation}")
            if current.lease_fence_token and fence_token and (
                current.lease_fence_token != fence_token
            ):
                raise WorkspaceLeaseConflict(
                    "Workspace Fence Token 不匹配")
            updated = replace(
                current,
                status=ProjectWorkspaceStatus.IDLE,
                lease_id="",
                lease_task_id="",
                lease_execution_epoch=0,
                lease_fence_token="",
                lease_expires_at=None,
                updated_at=time.time(),
            )
            self._records[workspace_id] = updated
            self._save()
            return updated

    def bind_lease_fence(
        self,
        workspace_id: str,
        *,
        lease_id: str,
        execution_epoch: int,
        fence_token: str,
        expires_at: float | None = None,
    ) -> ProjectWorkspace:
        with self._lock:
            current = self._require(workspace_id)
            updated = _bind_workspace_fence(
                current,
                lease_id=lease_id,
                execution_epoch=execution_epoch,
                fence_token=fence_token,
                expires_at=expires_at,
            )
            self._records[workspace_id] = updated
            self._save()
            return updated

    def validate_lease(
        self,
        workspace_id: str,
        *,
        task_id: str,
        lease_id: str,
        execution_epoch: int,
        fence_token: str,
        now: float | None = None,
    ) -> bool:
        with self._lock:
            current = self._records.get(str(workspace_id or ""))
            allowed, reason = _validate_workspace_fence(
                current,
                task_id=task_id,
                lease_id=lease_id,
                execution_epoch=execution_epoch,
                fence_token=fence_token,
                now=time.time() if now is None else float(now),
                require_fence=self.require_fence,
            )
            event = (
                WorkspaceFencingEventType.FENCE_VALIDATED
                if allowed else WorkspaceFencingEventType.STALE_WRITE_REJECTED
            )
            self._record_metric(
                event,
                current,
                lease_id,
                detail={"reason": reason} if reason else None,
            )
            return allowed

    def _record_metric(
        self,
        event_type: WorkspaceFencingEventType,
        workspace: ProjectWorkspace | None,
        lease_id: str = "",
        *,
        detail: Mapping[str, object] | None = None,
    ) -> None:
        recorder = getattr(self.metrics_store, "record", None)
        if not callable(recorder):
            return
        try:
            recorder(WorkspaceFencingEvent(
                event_type=event_type,
                task_id=(
                    workspace.lease_task_id if workspace is not None else ""),
                workspace_id=(
                    workspace.workspace_id if workspace is not None else ""),
                lease_id=lease_id,
                execution_epoch=(
                    workspace.lease_execution_epoch
                    if workspace is not None else 0),
                fence_token=(
                    workspace.lease_fence_token
                    if workspace is not None else ""),
                metadata=dict(detail or {}),
            ))
        except Exception:
            pass

    def list_records(self) -> tuple[ProjectWorkspace, ...]:
        with self._lock:
            return tuple(
                sorted(self._records.values(), key=lambda item: item.workspace_id)
            )

    def archive(self, workspace_id: str) -> ProjectWorkspace | None:
        with self._lock:
            current = self._records.get(workspace_id)
            if current is None:
                return None
            if current.lease_id:
                raise ProjectWorkspaceStoreError(
                    "不能归档仍有 Lease 的 ProjectWorkspace")
            updated = ProjectWorkspace(
                workspace_id=current.workspace_id,
                owner_principal_id=current.owner_principal_id,
                tenant_id=current.tenant_id,
                project_id=current.project_id,
                session_id=current.session_id,
                generation=current.generation,
                status=ProjectWorkspaceStatus.ARCHIVED,
                latest_environment_id=current.latest_environment_id,
                latest_continuation=current.latest_continuation,
                retention=current.retention,
                lease_id="",
                created_at=current.created_at,
                updated_at=time.time(),
                metadata=dict(current.metadata),
            )
            self._records[workspace_id] = updated
            self._save()
            return updated

    def _require(self, workspace_id: str) -> ProjectWorkspace:
        current = self._records.get(workspace_id)
        if current is None:
            raise ProjectWorkspaceStoreError(
                f"未知 ProjectWorkspace: {workspace_id}")
        return current

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise ProjectWorkspaceStoreError(
                f"读取 ProjectWorkspace 索引失败: {exc}") from exc
        records = raw.get("workspaces") if isinstance(raw, Mapping) else None
        if not isinstance(records, list):
            return
        for item in records:
            if not isinstance(item, Mapping):
                continue
            try:
                record = ProjectWorkspace.from_mapping(item)
            except (TypeError, ValueError):
                continue
            self._records[record.workspace_id] = record

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {
            "version": 1,
            "workspaces": [
                item.to_dict()
                for item in sorted(
                    self._records.values(),
                    key=lambda value: value.workspace_id,
                )
            ],
        }
        temporary.write_text(
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


class LocalPartitionedProjectWorkspaceStore:
    """Per-workspace metadata files without a global rewrite hotspot."""

    def __init__(
        self,
        directory: Path,
        *,
        metrics_store: object | None = None,
        require_fence: bool = False,
    ) -> None:
        self.directory = Path(directory)
        self.metrics_store = metrics_store
        self.require_fence = bool(require_fence)
        self._lock = threading.RLock()

    def get(self, workspace_id: str) -> ProjectWorkspace | None:
        path = self._record_path(workspace_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, Mapping):
            return None
        try:
            return ProjectWorkspace.from_mapping(raw)
        except (TypeError, ValueError):
            return None

    def get_or_create(
        self,
        workspace_id: str,
        *,
        principal_id: str = "",
        tenant_id: str = "",
        project_id: str = "",
        session_id: str = "",
        retention: str = "project",
    ) -> ProjectWorkspace:
        with self._lock:
            current = self.get(workspace_id)
            if current is not None:
                decision = self.authorize(
                    workspace_id,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )
                if not decision.allowed:
                    raise ProjectWorkspaceStoreError(decision.reason)
                return current
            now = time.time()
            record = ProjectWorkspace(
                workspace_id=workspace_id,
                owner_principal_id=principal_id,
                tenant_id=tenant_id,
                project_id=project_id,
                session_id=session_id,
                retention=retention,
                created_at=now,
                updated_at=now,
            )
            self._save(record)
            return record

    def authorize(
        self,
        workspace_id: str,
        *,
        principal_id: str,
        tenant_id: str,
        project_id: str = "",
    ) -> WorkspaceAccessDecision:
        current = self.get(workspace_id)
        if current is None:
            return WorkspaceAccessDecision(
                allowed=False,
                workspace_id=workspace_id,
                principal_id=principal_id,
                tenant_id=tenant_id,
                project_id=project_id,
                reason="Workspace 不存在",
            )
        if tenant_id and current.tenant_id and tenant_id != current.tenant_id:
            return WorkspaceAccessDecision(
                allowed=False,
                workspace_id=workspace_id,
                principal_id=principal_id,
                tenant_id=tenant_id,
                project_id=project_id,
                reason="Workspace tenant 不匹配",
            )
        if project_id:
            allowed = (
                bool(current.project_id)
                and project_id == current.project_id
                and (
                    not tenant_id
                    or not current.tenant_id
                    or tenant_id == current.tenant_id
                )
            )
            return WorkspaceAccessDecision(
                allowed=allowed,
                workspace_id=workspace_id,
                principal_id=principal_id,
                tenant_id=tenant_id,
                project_id=project_id,
                basis="tenant_project_scope" if allowed else "",
                reason="" if allowed else "Principal 不属于该 Project Workspace",
            )
        allowed = (
            (not principal_id and not current.owner_principal_id)
            or (
                bool(principal_id)
                and (
                    not current.owner_principal_id
                    or principal_id == current.owner_principal_id
                )
            )
        )
        return WorkspaceAccessDecision(
            allowed=allowed,
            workspace_id=workspace_id,
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id,
            basis="owner_principal" if allowed else "",
            reason="" if allowed else "Workspace 不属于当前 Principal",
        )

    def record_lease(self, lease: WorkspaceLease) -> ProjectWorkspace:
        return self.acquire_lease(lease).workspace

    def acquire_lease(
        self,
        lease: WorkspaceLease,
        *,
        now: float | None = None,
    ) -> WorkspaceLeaseAcquisition:
        with self._lock:
            current = self._require(lease.workspace_id)
            decision = self.authorize(
                lease.workspace_id,
                principal_id=lease.principal_id,
                tenant_id=current.tenant_id,
                project_id=current.project_id,
            )
            if not decision.allowed:
                raise ProjectWorkspaceStoreError(decision.reason)
            acquisition = _acquire_workspace_lease(
                current,
                lease,
                now=time.time() if now is None else float(now),
                require_fence=self.require_fence,
            )
            self._save(acquisition.workspace)
            if acquisition.takeover_expired:
                self._record_metric(
                    WorkspaceFencingEventType.LEASE_EXPIRED,
                    current,
                    current.lease_id,
                )
            if acquisition.takeover:
                self._record_metric(
                    WorkspaceFencingEventType.LEASE_TAKEOVER,
                    acquisition.workspace,
                    acquisition.lease.lease_id,
                )
            return acquisition

    def record_completion(
        self,
        workspace_id: str,
        *,
        environment_id: str,
        expected_lease_id: str = "",
        expected_generation: int | None = None,
        execution_epoch: int = 0,
        fence_token: str = "",
        allow_expired_lease: bool = False,
        now: float | None = None,
        snapshot: Mapping[str, object] | None = None,
        dependency_layer_id: str = "",
        dependency_snapshot: DependencySnapshot | None = None,
        image_digest: str = "",
        service_refs: tuple[str, ...] = (),
        browser_state_ref: str = "",
    ) -> ProjectWorkspace:
        with self._lock:
            current = self._require(workspace_id)
            try:
                _validate_publish_lease(
                    current,
                    expected_lease_id=expected_lease_id,
                    expected_generation=expected_generation,
                    execution_epoch=execution_epoch,
                    fence_token=fence_token,
                    require_fence=self.require_fence,
                    allow_expired_lease=allow_expired_lease,
                    now=time.time() if now is None else float(now),
                )
            except WorkspacePublishConflict as exc:
                self._record_metric(
                    (
                        WorkspaceFencingEventType.GENERATION_CONFLICT
                        if "Generation" in str(exc)
                        else WorkspaceFencingEventType.PUBLISH_CONFLICT
                    ),
                    current,
                    expected_lease_id,
                )
                raise
            raw_workspace_layers = (
                snapshot.get("workspace_layers")
                if isinstance(snapshot, Mapping) else None
            )
            continuation = WorkspaceContinuation(
                workspace_id=workspace_id,
                generation=current.generation + 1,
                environment_id=environment_id,
                snapshot_id=str((snapshot or {}).get("snapshot_id") or ""),
                snapshot_contract_digest=str(
                    (snapshot or {}).get("contract_digest") or ""),
                snapshot_workspace_digest=str(
                    (snapshot or {}).get("workspace_digest") or ""),
                snapshot_path=str((snapshot or {}).get("path") or ""),
                snapshot_backend=str(
                    (snapshot or {}).get("backend") or ""),
                image_digest=image_digest,
                dependency_layer_id=dependency_layer_id,
                dependency_snapshot=dependency_snapshot,
                service_refs=service_refs,
                browser_state_ref=browser_state_ref,
                workspace_layers=(
                    dict(raw_workspace_layers)
                    if isinstance(raw_workspace_layers, Mapping)
                    else {}
                ),
            )
            updated = replace(
                current,
                generation=continuation.generation,
                status=ProjectWorkspaceStatus.IDLE,
                latest_environment_id=environment_id,
                latest_continuation=continuation,
                lease_id="",
                lease_task_id="",
                lease_execution_epoch=0,
                lease_fence_token="",
                lease_expires_at=None,
                updated_at=time.time(),
            )
            self._save(updated)
            return updated

    def clear_lease(
        self,
        workspace_id: str,
        *,
        expected_lease_id: str = "",
        expected_generation: int = 0,
        execution_epoch: int = 0,
        fence_token: str = "",
    ) -> ProjectWorkspace | None:
        with self._lock:
            current = self.get(workspace_id)
            if current is None:
                return None
            if self.require_fence and current.lease_id and not expected_lease_id:
                raise WorkspaceLeaseConflict(
                    "Workspace Lease 清理缺少 Lease 证据")
            if expected_lease_id and current.lease_id != expected_lease_id:
                self._record_metric(
                    WorkspaceFencingEventType.STALE_WRITE_REJECTED,
                    current,
                    expected_lease_id,
                )
                raise WorkspaceLeaseConflict(
                    "Workspace Lease 已变化，拒绝旧副本清理")
            if expected_generation and (
                current.generation != expected_generation
            ):
                self._record_metric(
                    WorkspaceFencingEventType.GENERATION_CONFLICT,
                    current,
                    expected_lease_id,
                )
                raise WorkspacePublishConflict(
                    f"Workspace Generation 冲突: "
                    f"{current.generation} != {expected_generation}")
            if current.lease_fence_token and fence_token and (
                current.lease_fence_token != fence_token
            ):
                raise WorkspaceLeaseConflict(
                    "Workspace Fence Token 不匹配")
            updated = replace(
                current,
                status=ProjectWorkspaceStatus.IDLE,
                lease_id="",
                lease_task_id="",
                lease_execution_epoch=0,
                lease_fence_token="",
                lease_expires_at=None,
                updated_at=time.time(),
            )
            self._save(updated)
            return updated

    def bind_lease_fence(
        self,
        workspace_id: str,
        *,
        lease_id: str,
        execution_epoch: int,
        fence_token: str,
        expires_at: float | None = None,
    ) -> ProjectWorkspace:
        with self._lock:
            current = self._require(workspace_id)
            updated = _bind_workspace_fence(
                current,
                lease_id=lease_id,
                execution_epoch=execution_epoch,
                fence_token=fence_token,
                expires_at=expires_at,
            )
            self._save(updated)
            return updated

    def validate_lease(
        self,
        workspace_id: str,
        *,
        task_id: str,
        lease_id: str,
        execution_epoch: int,
        fence_token: str,
        now: float | None = None,
    ) -> bool:
        with self._lock:
            current = self.get(workspace_id)
            allowed, reason = _validate_workspace_fence(
                current,
                task_id=task_id,
                lease_id=lease_id,
                execution_epoch=execution_epoch,
                fence_token=fence_token,
                now=time.time() if now is None else float(now),
                require_fence=self.require_fence,
            )
            event = (
                WorkspaceFencingEventType.FENCE_VALIDATED
                if allowed else WorkspaceFencingEventType.STALE_WRITE_REJECTED
            )
            self._record_metric(
                event,
                current,
                lease_id,
                detail={"reason": reason} if reason else None,
            )
            return allowed

    def _record_metric(
        self,
        event_type: WorkspaceFencingEventType,
        workspace: ProjectWorkspace | None,
        lease_id: str = "",
        *,
        detail: Mapping[str, object] | None = None,
    ) -> None:
        recorder = getattr(self.metrics_store, "record", None)
        if not callable(recorder):
            return
        try:
            recorder(WorkspaceFencingEvent(
                event_type=event_type,
                task_id=(
                    workspace.lease_task_id if workspace is not None else ""),
                workspace_id=(
                    workspace.workspace_id if workspace is not None else ""),
                lease_id=lease_id,
                execution_epoch=(
                    workspace.lease_execution_epoch
                    if workspace is not None else 0),
                fence_token=(
                    workspace.lease_fence_token
                    if workspace is not None else ""),
                metadata=dict(detail or {}),
            ))
        except Exception:
            pass

    def list_records(self) -> tuple[ProjectWorkspace, ...]:
        values: list[ProjectWorkspace] = []
        if self.directory.is_dir():
            for path in self.directory.glob("*/workspace.json"):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    values.append(ProjectWorkspace.from_mapping(raw))
                except (
                    OSError, json.JSONDecodeError, TypeError, ValueError
                ):
                    continue
        return tuple(sorted(values, key=lambda item: item.workspace_id))

    def import_legacy_index(self, path: Path) -> int:
        if not Path(path).is_file():
            return 0
        try:
            legacy = LocalProjectWorkspaceStore(Path(path))
        except ProjectWorkspaceStoreError:
            return 0
        imported = 0
        for record in legacy.list_records():
            if self.get(record.workspace_id) is not None:
                continue
            self._save(record)
            imported += 1
        return imported

    def archive(self, workspace_id: str) -> ProjectWorkspace | None:
        with self._lock:
            current = self.get(workspace_id)
            if current is None:
                return None
            if current.lease_id:
                raise ProjectWorkspaceStoreError(
                    "不能归档仍有 Lease 的 ProjectWorkspace")
            updated = replace(
                current,
                status=ProjectWorkspaceStatus.ARCHIVED,
                updated_at=time.time(),
            )
            self._save(updated)
            return updated

    def _require(self, workspace_id: str) -> ProjectWorkspace:
        current = self.get(workspace_id)
        if current is None:
            raise ProjectWorkspaceStoreError(
                f"未知 ProjectWorkspace: {workspace_id}")
        return current

    def _save(self, record: ProjectWorkspace) -> None:
        atomic_write_text(
            self._record_path(record.workspace_id),
            json.dumps(
                record.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
        )

    def _record_path(self, workspace_id: str) -> Path:
        safe = _safe_workspace_id(workspace_id)
        return self.directory / safe / "workspace.json"


def _safe_workspace_id(workspace_id: str) -> str:
    text = str(workspace_id or "")
    readable = "".join(
        char if char.isalnum() or char in {"-", "_"} else "_"
        for char in text
    )[:80]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"{readable or 'workspace'}-{digest}"


def _acquire_workspace_lease(
    current: ProjectWorkspace,
    lease: WorkspaceLease,
    *,
    now: float,
    require_fence: bool,
) -> WorkspaceLeaseAcquisition:
    mode = WorkspaceLeaseAcquireMode(lease.acquire_mode)
    previous_lease_id = current.lease_id
    previous_environment_id = (
        current.latest_environment_id if previous_lease_id else "")
    expired = _workspace_lease_expired(current, now)
    takeover = bool(
        previous_lease_id and previous_lease_id != lease.lease_id)
    if previous_lease_id and previous_lease_id != lease.lease_id:
        if expired:
            if mode not in {
                WorkspaceLeaseAcquireMode.TAKEOVER_EXPIRED,
                WorkspaceLeaseAcquireMode.FORCE_PREEMPT,
            }:
                raise WorkspaceLeaseConflict(
                    "Workspace Lease 已过期，必须显式过期接管")
            if require_fence and lease.execution_epoch and (
                lease.execution_epoch <= current.lease_execution_epoch
            ):
                raise WorkspaceLeaseConflict(
                    "Workspace 过期接管必须提升 Execution Epoch")
        else:
            if mode not in {
                WorkspaceLeaseAcquireMode.HANDOFF,
                WorkspaceLeaseAcquireMode.FORCE_PREEMPT,
            }:
                raise WorkspaceLeaseConflict(
                    "Workspace Lease 仍有效，必须显式 Handoff")
            same_scope = (
                lease.session_id == current.session_id
                and (
                    not lease.principal_id
                    or not current.owner_principal_id
                    or lease.principal_id == current.owner_principal_id
                )
            )
            if mode is WorkspaceLeaseAcquireMode.HANDOFF and not same_scope:
                raise WorkspaceLeaseConflict(
                    "Workspace Handoff 超出当前 Session/Principal")
    elif previous_lease_id:
        if current.lease_fence_token:
            if lease.fence_token and (
                lease.fence_token != current.lease_fence_token
            ):
                raise WorkspaceLeaseConflict(
                    "Workspace Lease 续约 Fence Token 不匹配")

    execution_epoch = lease.execution_epoch
    fence_token = lease.fence_token
    if (
        previous_lease_id == lease.lease_id
        and current.lease_fence_token
    ):
        execution_epoch = execution_epoch or current.lease_execution_epoch
        fence_token = fence_token or current.lease_fence_token
    updated = replace(
        current,
        status=ProjectWorkspaceStatus.ACTIVE,
        latest_environment_id=lease.environment_id,
        lease_id=lease.lease_id,
        lease_task_id=lease.task_id,
        lease_execution_epoch=max(0, int(execution_epoch)),
        lease_fence_token=str(fence_token or ""),
        lease_expires_at=lease.expires_at,
        updated_at=now,
        metadata={
            **dict(current.metadata),
            "lease_mode": str(WorkspaceLeaseMode(lease.mode).value),
            "lease_acquire_mode": mode.value,
        },
    )
    return WorkspaceLeaseAcquisition(
        workspace=updated,
        lease=replace(
            lease,
            execution_epoch=updated.lease_execution_epoch,
            fence_token=updated.lease_fence_token,
        ),
        previous_lease_id=previous_lease_id,
        previous_environment_id=previous_environment_id,
        takeover=takeover,
        takeover_expired=bool(takeover and expired),
    )


def _bind_workspace_fence(
    current: ProjectWorkspace,
    *,
    lease_id: str,
    execution_epoch: int,
    fence_token: str,
    expires_at: float | None,
) -> ProjectWorkspace:
    lease_id = str(lease_id or "").strip()
    token = str(fence_token or "").strip()
    epoch = max(0, int(execution_epoch))
    if current.lease_id != lease_id:
        raise WorkspaceLeaseConflict(
            "Workspace Lease 已变化，拒绝绑定旧 Fence")
    if current.lease_fence_token:
        if epoch < current.lease_execution_epoch:
            raise WorkspaceLeaseConflict(
                "Workspace Execution Epoch 不能回退")
        if (
            epoch == current.lease_execution_epoch
            and token != current.lease_fence_token
        ):
            raise WorkspaceLeaseConflict(
                "同一 Execution Epoch 不允许替换 Fence Token")
    if not token:
        raise WorkspaceLeaseConflict("Workspace Fence Token 不能为空")
    return replace(
        current,
        lease_execution_epoch=epoch,
        lease_fence_token=token,
        lease_expires_at=(
            float(expires_at)
            if expires_at is not None else current.lease_expires_at
        ),
        updated_at=time.time(),
    )


def _validate_workspace_fence(
    current: ProjectWorkspace | None,
    *,
    task_id: str,
    lease_id: str,
    execution_epoch: int,
    fence_token: str,
    now: float,
    require_fence: bool,
) -> tuple[bool, str]:
    if current is None:
        return False, "Workspace 不存在"
    if current.status is not ProjectWorkspaceStatus.ACTIVE:
        return False, "Workspace 不再处于 Active Lease"
    if not current.lease_id or current.lease_id != str(lease_id or ""):
        return False, "Workspace Lease 不匹配"
    if current.lease_task_id and task_id and (
        current.lease_task_id != str(task_id or "")
    ):
        return False, "Workspace Lease Task 不匹配"
    if _workspace_lease_expired(current, now):
        return False, "Workspace Lease 已过期"
    token = str(fence_token or "").strip()
    if require_fence and (
        not current.lease_fence_token or not token
    ):
        return False, "Workspace 尚未绑定 Execution Fence"
    if current.lease_fence_token and token != current.lease_fence_token:
        return False, "Workspace Fence Token 不匹配"
    if current.lease_execution_epoch and (
        int(execution_epoch) != current.lease_execution_epoch
    ):
        return False, "Workspace Execution Epoch 不匹配"
    return True, ""


def _validate_publish_lease(
    current: ProjectWorkspace,
    *,
    expected_lease_id: str,
    expected_generation: int | None,
    execution_epoch: int,
    fence_token: str,
    require_fence: bool,
    allow_expired_lease: bool,
    now: float,
) -> None:
    if require_fence and expected_generation is None:
        raise WorkspacePublishConflict(
            "Workspace 发布缺少 Generation CAS 证据")
    if expected_generation is not None and (
        current.generation != int(expected_generation)
    ):
        raise WorkspacePublishConflict(
            f"Workspace Generation 冲突: "
            f"{current.generation} != {expected_generation}")
    if current.lease_id:
        if (
            not allow_expired_lease
            and _workspace_lease_expired(current, now)
        ):
            raise WorkspacePublishConflict(
                "Workspace Lease 已过期，拒绝发布")
        if not expected_lease_id:
            if require_fence:
                raise WorkspacePublishConflict(
                    "Workspace 发布缺少 Lease CAS 证据")
        elif str(expected_lease_id) != current.lease_id:
            raise WorkspacePublishConflict(
                "Workspace 发布 Lease 已失效")
        if current.lease_fence_token and (
            str(fence_token or "") != current.lease_fence_token
        ):
            raise WorkspacePublishConflict(
                "Workspace 发布 Fence Token 不匹配")
        if current.lease_execution_epoch and (
            int(execution_epoch) != current.lease_execution_epoch
        ):
            raise WorkspacePublishConflict(
                "Workspace 发布 Execution Epoch 不匹配")
        if require_fence and not current.lease_fence_token:
            raise WorkspacePublishConflict(
                "Workspace 发布缺少 Execution Fence")


def _workspace_lease_expired(
    workspace: ProjectWorkspace,
    now: float,
) -> bool:
    return bool(
        workspace.lease_id
        and workspace.lease_expires_at is not None
        and workspace.lease_expires_at <= now
    )


__all__ = [
    "LocalPartitionedProjectWorkspaceStore",
    "LocalProjectWorkspaceStore",
    "ProjectWorkspaceStoreError",
]
