"""Durable project workspace index independent of Environment instances."""

from __future__ import annotations

import json
import os
import threading
import time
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


__all__ = [
    "LocalProjectWorkspaceStore",
    "ProjectWorkspaceStoreError",
]
