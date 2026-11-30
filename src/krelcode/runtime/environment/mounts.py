"""Authorized, verifiable Workspace mount adapters."""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Iterable

from ...contracts.environment import EnvironmentInstance
from ...contracts.workspace_runtime import (
    WorkspaceMountMode,
    WorkspaceMountPolicy,
    WorkspaceMountResult,
    WorkspaceMountStrategy,
)


class WorkspaceMountError(RuntimeError):
    pass


class LocalWorkspaceMountAdapter:
    def apply(
        self,
        instance: EnvironmentInstance,
        policies: tuple[WorkspaceMountPolicy, ...],
        *,
        principal_id: str,
        tenant_id: str,
        project_id: str,
    ) -> tuple[WorkspaceMountResult, ...]:
        return apply_workspace_mounts(
            instance,
            policies,
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id,
        )


def apply_workspace_mounts(
    instance: EnvironmentInstance,
    policies: Iterable[WorkspaceMountPolicy],
    *,
    principal_id: str,
    tenant_id: str,
    project_id: str,
) -> tuple[WorkspaceMountResult, ...]:
    root = Path(instance.workspace_root).resolve()
    results: list[WorkspaceMountResult] = []
    for policy in policies:
        _authorize(policy, principal_id, tenant_id, project_id)
        source = Path(policy.source).expanduser().resolve()
        if not source.exists() and not policy.required:
            results.append(WorkspaceMountResult(
                mount_id=policy.mount_id,
                source=str(source),
                target=policy.target,
                mode=policy.mode,
                strategy=policy.strategy,
                source_version=policy.source_version,
                source_digest=policy.source_digest,
                warnings=("optional mount source missing",),
            ))
            continue
        if not source.exists():
            raise WorkspaceMountError(
                f"Workspace mount source 不存在: {source}")
        if source.is_symlink():
            raise WorkspaceMountError(
                f"Workspace mount source 不能是 symlink: {source}")
        target = _target_path(root, policy.target)
        source_digest = _tree_digest(source)
        if policy.source_digest and policy.source_digest != source_digest:
            raise WorkspaceMountError(
                f"Workspace mount source digest 不匹配: {policy.mount_id}")
        if target.exists():
            target_digest = _tree_digest(target)
            if target_digest != source_digest:
                raise WorkspaceMountError(
                    f"Workspace mount target 已存在且内容不同: {policy.target}")
            results.append(WorkspaceMountResult(
                mount_id=policy.mount_id,
                source=str(source),
                target=policy.target,
                mode=policy.mode,
                strategy=policy.strategy,
                source_version=policy.source_version,
                source_digest=source_digest,
                target_digest=target_digest,
                mounted=True,
            ))
            continue
        if WorkspaceMountStrategy(policy.strategy) is not (
            WorkspaceMountStrategy.COPY
        ):
            raise WorkspaceMountError(
                "Local mount 仅支持 copy strategy: "
                f"{WorkspaceMountStrategy(policy.strategy).value}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(
                source,
                target,
                symlinks=False,
                ignore_dangling_symlinks=True,
            )
        else:
            shutil.copy2(source, target)
        if WorkspaceMountMode(policy.mode) is WorkspaceMountMode.READ_ONLY:
            _make_read_only(target)
        target_digest = _tree_digest(target)
        if target_digest != source_digest:
            raise WorkspaceMountError(
                f"Workspace mount 校验失败: {policy.mount_id}")
        results.append(WorkspaceMountResult(
            mount_id=policy.mount_id,
            source=str(source),
            target=policy.target,
            mode=policy.mode,
            strategy=policy.strategy,
            source_version=policy.source_version,
            source_digest=source_digest,
            target_digest=target_digest,
            mounted=True,
        ))
    return tuple(results)


def _authorize(
    policy: WorkspaceMountPolicy,
    principal_id: str,
    tenant_id: str,
    project_id: str,
) -> None:
    if policy.tenant_id and tenant_id and policy.tenant_id != tenant_id:
        raise WorkspaceMountError(
            f"Workspace mount tenant 不匹配: {policy.mount_id}")
    if policy.project_id and project_id and policy.project_id != project_id:
        raise WorkspaceMountError(
            f"Workspace mount project 不匹配: {policy.mount_id}")
    if (
        policy.allowed_principal_ids
        and principal_id not in policy.allowed_principal_ids
    ):
        raise WorkspaceMountError(
            f"Workspace mount 不允许 Principal {principal_id}: "
            f"{policy.mount_id}")
    if (
        policy.owner_principal_id
        and not policy.allowed_principal_ids
        and not policy.project_id
        and principal_id != policy.owner_principal_id
    ):
        raise WorkspaceMountError(
            f"Workspace mount 不属于 Principal {principal_id}: "
            f"{policy.mount_id}")


def _target_path(root: Path, value: str) -> Path:
    candidate = Path(value)
    if candidate.is_absolute() or any(
        part in {"", ".", ".."} for part in candidate.parts
    ):
        raise WorkspaceMountError(f"非法 Workspace mount target: {value}")
    target = (root / candidate).resolve(strict=False)
    if not target.is_relative_to(root):
        raise WorkspaceMountError(f"Workspace mount target 越界: {value}")
    return target


def _tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    paths = (path,) if path.is_file() else sorted(path.rglob("*"))
    for item in paths:
        if item.is_symlink():
            raise WorkspaceMountError(f"Workspace mount 包含 symlink: {item}")
        if item.is_dir():
            digest.update(f"D:{item.relative_to(path)}\n".encode())
            continue
        if not item.is_file():
            continue
        digest.update(f"F:{item.relative_to(path)}\n".encode())
        with item.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


def _make_read_only(path: Path) -> None:
    targets = [path, *path.rglob("*")] if path.is_dir() else [path]
    for item in reversed(targets):
        try:
            mode = 0o555 if item.is_dir() else 0o444
            os.chmod(item, mode)
        except OSError:
            continue


__all__ = [
    "LocalWorkspaceMountAdapter",
    "WorkspaceMountError",
    "apply_workspace_mounts",
]
