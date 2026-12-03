"""Authorized, verifiable Workspace mount adapters."""

from __future__ import annotations

import hashlib
import os
import shutil
import time
from pathlib import Path
from typing import Iterable

from ...contracts.environment import EnvironmentInstance
from krelcode.contracts.workspace_runtime import (
    WorkspaceMountMode,
    WorkspaceMountPolicy,
    WorkspaceMountResult,
    WorkspaceMountStrategy,
)
from ...contracts.workspace_layers import (
    WorkspaceBackendCapabilities,
    WorkspaceCopyStrategy,
)
from .workspace_layers import clone_tree, local_workspace_capabilities


class WorkspaceMountError(RuntimeError):
    pass


class LocalWorkspaceMountAdapter:
    def __init__(
        self,
        capabilities: WorkspaceBackendCapabilities | None = None,
    ) -> None:
        self.capabilities = capabilities or local_workspace_capabilities()
        self._metrics = {
            "mount_ms": 0.0,
            "copied_bytes": 0,
            "cow_reused_bytes": 0,
            "mount_failures": 0,
        }

    def apply(
        self,
        instance: EnvironmentInstance,
        policies: tuple[WorkspaceMountPolicy, ...],
        *,
        principal_id: str,
        tenant_id: str,
        project_id: str,
    ) -> tuple[WorkspaceMountResult, ...]:
        try:
            results = apply_workspace_mounts(
                instance,
                policies,
                principal_id=principal_id,
                tenant_id=tenant_id,
                project_id=project_id,
                capabilities=self.capabilities,
            )
        except Exception:
            self._metrics["mount_failures"] += 1
            raise
        for result in results:
            self._metrics["mount_ms"] += result.duration_ms
            self._metrics["copied_bytes"] += result.copied_bytes
            self._metrics["cow_reused_bytes"] += result.cow_reused_bytes
        return results

    def metrics(self) -> dict[str, float]:
        return dict(self._metrics)


def apply_workspace_mounts(
    instance: EnvironmentInstance,
    policies: Iterable[WorkspaceMountPolicy],
    *,
    principal_id: str,
    tenant_id: str,
    project_id: str,
    capabilities: WorkspaceBackendCapabilities | None = None,
) -> tuple[WorkspaceMountResult, ...]:
    root = Path(instance.workspace_root).resolve()
    supported = capabilities or local_workspace_capabilities()
    results: list[WorkspaceMountResult] = []
    for policy in policies:
        started = time.perf_counter()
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
        requested = WorkspaceMountStrategy(policy.strategy)
        warnings: list[str] = []
        actual_strategy = requested
        copied_bytes = 0
        cow_reused_bytes = 0
        if requested is WorkspaceMountStrategy.SOURCE_LINK:
            if WorkspaceMountMode(policy.mode) is WorkspaceMountMode.READ_WRITE:
                if not policy.allow_copy_fallback:
                    raise WorkspaceMountError(
                        "SOURCE_LINK 不允许 ReadWrite，且未授权 Copy 回退")
                actual_strategy = WorkspaceMountStrategy.COPY
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(
                    source,
                    target_is_directory=source.is_dir(),
                )
        if actual_strategy is WorkspaceMountStrategy.COPY:
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(
                    source,
                    target,
                    symlinks=False,
                    ignore_dangling_symlinks=True,
                )
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            copied_bytes = _tree_size(source)
        elif actual_strategy is not WorkspaceMountStrategy.SOURCE_LINK:
            copy_strategy, _supported_strategy = _cow_strategy(
                requested, supported)
            if copy_strategy is None:
                if policy.require_cow or not policy.allow_copy_fallback:
                    raise WorkspaceMountError(
                        "Workspace mount 要求 COW，但后端不支持: "
                        f"{requested.value}")
                warnings.append(
                    f"{requested.value} unsupported; copied instead")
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
                actual_strategy = WorkspaceMountStrategy.COPY
                copied_bytes = _tree_size(source)
            else:
                try:
                    actual, copied, reused = clone_tree(
                        source,
                        target,
                        strategy=copy_strategy,
                    )
                except (OSError, RuntimeError) as exc:
                    if policy.require_cow or not policy.allow_copy_fallback:
                        raise WorkspaceMountError(
                            f"COW Workspace mount 失败: {exc}") from exc
                    warnings.append(
                        f"{requested.value} failed; copied instead: {exc}")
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
                    actual = WorkspaceCopyStrategy.COPY
                    copied = _tree_size(source)
                    reused = 0
                actual_strategy = WorkspaceMountStrategy(
                    actual.value)
                copied_bytes += copied
                cow_reused_bytes += reused
                if actual_strategy is WorkspaceMountStrategy.COPY:
                    warnings.append(
                        "requested COW strategy fell back to copy")
        if WorkspaceMountMode(policy.mode) is WorkspaceMountMode.READ_ONLY:
            if actual_strategy is not WorkspaceMountStrategy.SOURCE_LINK:
                _make_read_only(target)
        target_digest = (
            source_digest
            if actual_strategy is WorkspaceMountStrategy.SOURCE_LINK
            else _tree_digest(target)
        )
        if target_digest != source_digest:
            raise WorkspaceMountError(
                f"Workspace mount 校验失败: {policy.mount_id}")
        results.append(WorkspaceMountResult(
            mount_id=policy.mount_id,
            source=str(source),
            target=policy.target,
            mode=policy.mode,
            strategy=actual_strategy,
            source_version=policy.source_version,
            source_digest=source_digest,
            target_digest=target_digest,
            mounted=True,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            copied_bytes=copied_bytes,
            cow_reused_bytes=cow_reused_bytes,
            warnings=tuple(warnings),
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


def _cow_strategy(
    requested: WorkspaceMountStrategy,
    capabilities: WorkspaceBackendCapabilities,
) -> tuple[WorkspaceCopyStrategy | None, bool]:
    if requested is WorkspaceMountStrategy.REFLINK:
        return (
            WorkspaceCopyStrategy.REFLINK
            if capabilities.supports_reflink else None,
            capabilities.supports_reflink,
        )
    if requested is WorkspaceMountStrategy.GIT_WORKTREE:
        return (
            WorkspaceCopyStrategy.GIT_WORKTREE
            if capabilities.supports_git_worktree else None,
            capabilities.supports_git_worktree,
        )
    if requested is WorkspaceMountStrategy.OVERLAY:
        return (
            WorkspaceCopyStrategy.OVERLAY
            if capabilities.supports_overlay_mount else None,
            capabilities.supports_overlay_mount,
        )
    return None, False


def _tree_size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(
        item.stat().st_size for item in path.rglob("*")
        if item.is_file() and not item.is_symlink()
    )


__all__ = [
    "LocalWorkspaceMountAdapter",
    "WorkspaceMountError",
    "apply_workspace_mounts",
]
