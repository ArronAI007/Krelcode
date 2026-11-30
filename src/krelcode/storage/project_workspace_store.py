"""Durable project workspace index independent of Environment instances."""

from __future__ import annotations

import json
import hashlib
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from ..contracts.workspace_runtime import (
    DependencySnapshot,
    ProjectWorkspace,
    ProjectWorkspaceStatus,
    WorkspaceAccessDecision,
    WorkspaceContinuation,
    WorkspaceLease,
)
from ..core.durable_files import atomic_write_text


class ProjectWorkspaceStoreError(RuntimeError):
    pass


class LocalProjectWorkspaceStore:
    def __init__(self, path: Path | None = None, *, root: Path | None = None) -> None:
        if path is None:
            if root is None:
                raise ValueError("ProjectWorkspaceStore 需要 path 或 root")
            path = Path(root) / ".krelcode" / "workspaces" / "index.json"
        self.path = Path(path)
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
            if (
                current.lease_id
                and current.lease_id != lease.lease_id
                and current.status is ProjectWorkspaceStatus.ACTIVE
            ):
                same_session = (
                    bool(lease.session_id)
                    and lease.session_id == current.session_id
                )
                same_principal = (
                    not lease.principal_id
                    or not current.owner_principal_id
                    or lease.principal_id == current.owner_principal_id
                )
                same_user_scope = (
                    same_principal
                    and not current.project_id
                )
                if not (same_session and same_principal or same_user_scope):
                    raise ProjectWorkspaceStoreError(
                        "ProjectWorkspace 已被其他 Lease 独占: "
                        f"{current.lease_id}")
            updated = ProjectWorkspace(
                workspace_id=current.workspace_id,
                owner_principal_id=current.owner_principal_id,
                tenant_id=current.tenant_id,
                project_id=current.project_id,
                session_id=current.session_id,
                generation=current.generation,
                status=ProjectWorkspaceStatus.ACTIVE,
                latest_environment_id=lease.environment_id,
                latest_continuation=current.latest_continuation,
                retention=current.retention,
                lease_id=lease.lease_id,
                created_at=current.created_at,
                updated_at=time.time(),
                metadata=dict(current.metadata),
            )
            self._records[updated.workspace_id] = updated
            self._save()
            return updated

    def record_completion(
        self,
        workspace_id: str,
        *,
        environment_id: str,
        snapshot: Mapping[str, object] | None = None,
        dependency_layer_id: str = "",
        dependency_snapshot: DependencySnapshot | None = None,
        image_digest: str = "",
        service_refs: tuple[str, ...] = (),
        browser_state_ref: str = "",
    ) -> ProjectWorkspace:
        with self._lock:
            current = self._require(workspace_id)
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
            updated = ProjectWorkspace(
                workspace_id=current.workspace_id,
                owner_principal_id=current.owner_principal_id,
                tenant_id=current.tenant_id,
                project_id=current.project_id,
                session_id=current.session_id,
                generation=generation,
                status=ProjectWorkspaceStatus.IDLE,
                latest_environment_id=environment_id,
                latest_continuation=continuation,
                retention=current.retention,
                lease_id="",
                created_at=current.created_at,
                updated_at=time.time(),
                metadata=dict(current.metadata),
            )
            self._records[workspace_id] = updated
            self._save()
            return updated

    def clear_lease(self, workspace_id: str) -> ProjectWorkspace | None:
        with self._lock:
            current = self._records.get(workspace_id)
            if current is None:
                return None
            updated = ProjectWorkspace(
                workspace_id=current.workspace_id,
                owner_principal_id=current.owner_principal_id,
                tenant_id=current.tenant_id,
                project_id=current.project_id,
                session_id=current.session_id,
                generation=current.generation,
                status=ProjectWorkspaceStatus.IDLE,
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

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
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
            if (
                current.lease_id
                and current.lease_id != lease.lease_id
                and current.status is ProjectWorkspaceStatus.ACTIVE
            ):
                same_scope = (
                    lease.session_id == current.session_id
                    and (
                        not lease.principal_id
                        or lease.principal_id == current.owner_principal_id
                    )
                )
                if not same_scope:
                    raise ProjectWorkspaceStoreError(
                        f"ProjectWorkspace 已被其他 Lease 独占: "
                        f"{current.lease_id}")
            updated = replace(
                current,
                status=ProjectWorkspaceStatus.ACTIVE,
                latest_environment_id=lease.environment_id,
                lease_id=lease.lease_id,
                updated_at=time.time(),
            )
            self._save(updated)
            return updated

    def record_completion(
        self,
        workspace_id: str,
        *,
        environment_id: str,
        snapshot: Mapping[str, object] | None = None,
        dependency_layer_id: str = "",
        dependency_snapshot: DependencySnapshot | None = None,
        image_digest: str = "",
        service_refs: tuple[str, ...] = (),
        browser_state_ref: str = "",
    ) -> ProjectWorkspace:
        with self._lock:
            current = self._require(workspace_id)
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
                updated_at=time.time(),
            )
            self._save(updated)
            return updated

    def clear_lease(self, workspace_id: str) -> ProjectWorkspace | None:
        with self._lock:
            current = self.get(workspace_id)
            if current is None:
                return None
            updated = replace(
                current,
                status=ProjectWorkspaceStatus.IDLE,
                lease_id="",
                updated_at=time.time(),
            )
            self._save(updated)
            return updated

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


__all__ = [
    "LocalPartitionedProjectWorkspaceStore",
    "LocalProjectWorkspaceStore",
    "ProjectWorkspaceStoreError",
]
