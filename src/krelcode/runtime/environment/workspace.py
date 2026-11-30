"""Standard task workspace layout, manifest and deterministic verification."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from ...contracts.environment_models import EnvironmentWorkspacePolicy
from ...contracts.workspace import (
    WorkspaceArea,
    WorkspaceManifest,
    WorkspaceObject,
    WorkspaceObjectStatus,
    WorkspaceRetention,
)


@dataclass(frozen=True)
class TaskWorkspaceVerification:
    allowed: bool
    manifest_path: str
    manifest: WorkspaceManifest
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "manifest_path": self.manifest_path,
            "manifest": self.manifest.to_dict(),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


def prepare_task_workspace(
    root: Path,
    policy: EnvironmentWorkspacePolicy,
    *,
    task_id: str = "",
    session_id: str = "",
) -> WorkspaceManifest:
    if not policy.enabled:
        return build_task_workspace_manifest(
            root,
            policy,
            task_id=task_id,
            session_id=session_id,
            write=False,
        )
    workspace = Path(root).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    for directory in policy.standard_directories:
        (workspace / directory).mkdir(parents=True, exist_ok=True)
    return build_task_workspace_manifest(
        workspace,
        policy,
        task_id=task_id,
        session_id=session_id,
    )


def build_task_workspace_manifest(
    root: Path,
    policy: EnvironmentWorkspacePolicy,
    *,
    task_id: str = "",
    session_id: str = "",
    write: bool = True,
) -> WorkspaceManifest:
    workspace = Path(root).resolve()
    objects: list[WorkspaceObject] = []
    for directory in policy.standard_directories:
        area = _workspace_area(directory)
        base = workspace / directory
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(workspace).as_posix()
            payload = path.read_bytes()
            now = path.stat().st_mtime
            objects.append(WorkspaceObject(
                object_id=_workspace_object_id(
                    task_id, session_id, area, relative),
                area=area,
                path=relative,
                content_type=(
                    mimetypes.guess_type(path.name)[0]
                    or "application/octet-stream"
                ),
                creator="environment",
                source=f"task-workspace:{area.value}",
                task_id=task_id,
                session_id=session_id,
                status=WorkspaceObjectStatus.READY,
                retention=WorkspaceRetention.TASK,
                digest=hashlib.sha256(payload).hexdigest(),
                size=len(payload),
                created_at=now,
                updated_at=now,
                metadata={"standard_directory": directory},
            ))
    manifest = WorkspaceManifest(
        workspace_id=_workspace_id(workspace),
        objects=tuple(objects),
        generated_at=time.time(),
        task_id=task_id,
        session_id=session_id,
        standard_directories=policy.standard_directories,
    )
    if write and policy.enabled:
        _atomic_write_json(workspace / policy.manifest_filename, manifest.to_dict())
    return manifest


def verify_task_workspace(
    root: Path,
    policy: EnvironmentWorkspacePolicy,
    *,
    task_id: str = "",
    session_id: str = "",
) -> TaskWorkspaceVerification:
    workspace = Path(root).resolve()
    manifest_path = workspace / policy.manifest_filename
    errors: list[str] = []
    warnings: list[str] = []
    for directory in policy.standard_directories:
        path = workspace / directory
        if path.is_symlink():
            errors.append(f"标准目录不能是 symlink: {directory}")
        elif not path.is_dir():
            errors.append(f"缺少标准目录: {directory}")
        elif any(item.is_symlink() for item in path.rglob("*")):
            errors.append(f"标准目录包含 symlink: {directory}")
    if not policy.enabled:
        return TaskWorkspaceVerification(
            allowed=True,
            manifest_path=str(manifest_path),
            manifest=build_task_workspace_manifest(
                workspace,
                policy,
                task_id=task_id,
                session_id=session_id,
                write=False,
            ),
            errors=tuple(errors),
            warnings=tuple(warnings),
        )
    if policy.require_manifest and not manifest_path.is_file():
        errors.append(f"缺少 Workspace Manifest: {manifest_path.name}")
        manifest = build_task_workspace_manifest(
            workspace,
            policy,
            task_id=task_id,
            session_id=session_id,
            write=False,
        )
    else:
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest = WorkspaceManifest.from_dict(raw)
            expected_digest = (
                str(raw.get("manifest_digest") or "")
                if isinstance(raw, Mapping) else ""
            )
            actual_digest = str(manifest.to_dict().get("manifest_digest") or "")
            if expected_digest and expected_digest != actual_digest:
                errors.append("Workspace Manifest digest 不匹配")
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            errors.append(
                f"Workspace Manifest 无法读取: {type(exc).__name__}: {exc}")
            manifest = build_task_workspace_manifest(
                workspace,
                policy,
                task_id=task_id,
                session_id=session_id,
                write=False,
            )
    if manifest.task_id and manifest.task_id != task_id:
        errors.append(
            f"Workspace Manifest task_id 不匹配: {manifest.task_id}")
    if manifest.session_id and manifest.session_id != session_id:
        errors.append(
            f"Workspace Manifest session_id 不匹配: {manifest.session_id}")
    actual = build_task_workspace_manifest(
        workspace,
        policy,
        task_id=task_id,
        session_id=session_id,
        write=False,
    )
    recorded = {
        item.path: item.digest
        for item in manifest.objects
    }
    current = {
        item.path: item.digest
        for item in actual.objects
    }
    missing = sorted(set(recorded) - set(current))
    unexpected = sorted(set(current) - set(recorded))
    changed = sorted(
        path for path in set(recorded) & set(current)
        if recorded[path] != current[path]
    )
    if missing:
        errors.append(f"Manifest 记录了不存在文件: {', '.join(missing[:10])}")
    if unexpected:
        errors.append(f"Manifest 未记录新增文件: {', '.join(unexpected[:10])}")
    if changed:
        errors.append(f"Manifest 文件摘要已变化: {', '.join(changed[:10])}")
    if not current:
        warnings.append("Task Workspace 尚无输入、脚本、日志、产物或证据")
    return TaskWorkspaceVerification(
        allowed=not errors,
        manifest_path=str(manifest_path),
        manifest=manifest,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def transfer_directories(
    policy: EnvironmentWorkspacePolicy,
) -> tuple[str, ...]:
    if not policy.enabled or not policy.transfer_directories:
        return ("artifacts", "evidence")
    return policy.transfer_directories


def _workspace_area(directory: str) -> WorkspaceArea:
    try:
        return WorkspaceArea(directory)
    except ValueError as exc:
        raise ValueError(f"未知标准 Workspace 目录: {directory}") from exc


def _workspace_object_id(
    task_id: str,
    session_id: str,
    area: WorkspaceArea,
    path: str,
) -> str:
    scope = task_id or session_id or "shared"
    return "ws-" + hashlib.sha256(
        f"{scope}\0{area.value}\0{path}".encode("utf-8")
    ).hexdigest()[:24]


def _workspace_id(root: Path) -> str:
    return "workspace-" + hashlib.sha256(
        str(root).encode("utf-8")).hexdigest()[:16]


def _atomic_write_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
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
    os.replace(temporary, path)


__all__ = [
    "TaskWorkspaceVerification",
    "build_task_workspace_manifest",
    "prepare_task_workspace",
    "transfer_directories",
    "verify_task_workspace",
]
