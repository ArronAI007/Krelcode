"""Live workspace fingerprints used to invalidate restored context."""

from __future__ import annotations

from ...core.layout import (
    MANAGED_SUBDIR,
    RULES_FILENAME,
    WORKSPACE_DIRNAME,
)
import hashlib
import os
import subprocess
import time
from pathlib import Path
from typing import Sequence

from krelcode.agent.context.context_checkpoint_models import (
    MAX_TREE_ENTRIES,
    WorkspaceFingerprint,
)
from krelcode.core.process import process_isolation_kwargs


_MANAGED_INSTRUCTION_RELPATH = (
    Path(WORKSPACE_DIRNAME) / MANAGED_SUBDIR / RULES_FILENAME)


# 进程内指纹缓存：键是 (root, signature)，signature 包含 branch/head/status/
# rules/managed 摘要。status 未变化时复用上次的 tree_digest，避免每个 turn 结束
# 都对整个工作区做 os.walk + stat（最多 5000 文件）。
_FINGERPRINT_CACHE: dict[str, tuple[tuple[object, ...], WorkspaceFingerprint]] = {}
_FINGERPRINT_CACHE_MAX = 32


def workspace_fingerprint(
    workspace_root: Path,
    *,
    rules_content: str = "",
    rules_sources: Sequence[str] = (),
) -> WorkspaceFingerprint:
    root = Path(workspace_root).resolve()
    managed = root / _MANAGED_INSTRUCTION_RELPATH
    managed_digest = ""
    if managed.is_file():
        try:
            managed_digest = hashlib.sha256(managed.read_bytes()).hexdigest()
        except OSError:
            pass
    # 一次 git status --branch 同时取分支名与 porcelain 状态，省一次子进程。
    status_raw = _git(root, "status", "--porcelain=v1", "--branch")
    branch, status_body = _split_branch_status(status_raw)
    if not branch:
        branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    head = _git(root, "rev-parse", "HEAD")
    status_digest = _digest(status_body)
    rules_digest = _digest(rules_content)
    rules_source_tuple = tuple(str(item) for item in rules_sources)
    signature: tuple[object, ...] = (
        branch, head, status_digest, rules_digest, rules_source_tuple,
        managed_digest,
    )
    cacheable = bool(head or status_digest)
    cached = _FINGERPRINT_CACHE.get(str(root)) if cacheable else None
    if cached is not None and cached[0] == signature:
        return WorkspaceFingerprint(
            branch=cached[1].branch,
            head=cached[1].head,
            status_digest=cached[1].status_digest,
            tree_digest=cached[1].tree_digest,
            rules_digest=rules_digest,
            rules_sources=rules_source_tuple,
            managed_digest=managed_digest,
            captured_at=time.time(),
        )
    fingerprint = WorkspaceFingerprint(
        branch=branch,
        head=head,
        status_digest=status_digest,
        tree_digest=_workspace_tree_digest(root),
        rules_digest=rules_digest,
        rules_sources=rules_source_tuple,
        managed_digest=managed_digest,
        captured_at=time.time(),
    )
    if cacheable:
        if len(_FINGERPRINT_CACHE) >= _FINGERPRINT_CACHE_MAX:
            _FINGERPRINT_CACHE.clear()
        _FINGERPRINT_CACHE[str(root)] = (signature, fingerprint)
    return fingerprint


def _split_branch_status(raw: str) -> tuple[str, str]:
    """从 ``git status --porcelain=v1 --branch`` 输出拆出分支名与状态体。"""
    if not raw:
        return "", ""
    lines = raw.splitlines()
    branch = ""
    body_start = 0
    if lines and lines[0].startswith("## "):
        header = lines[0][3:].strip()
        body_start = 1
        if header.startswith("No commits yet on "):
            branch = header.removeprefix("No commits yet on ").strip()
        else:
            branch = header.split("...", 1)[0].strip()
    return branch, "\n".join(lines[body_start:])



def _digest(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest() if value else ""



def _git(root: Path, *args: str) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
            **process_isolation_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


def _workspace_tree_digest(root: Path) -> str:
    """Cheap directory fingerprint for stale-state invalidation evidence."""
    skip = {".git", ".krelcode", "__pycache__", "node_modules", ".venv", "venv"}
    digest = hashlib.sha256()
    count = 0
    try:
        for base, dirs, files in os.walk(root):
            dirs[:] = sorted(
                item for item in dirs
                if item not in skip and not item.startswith(".pytest")
            )
            base_path = Path(base)
            for name in sorted(files):
                if name.endswith((".pyc", ".pyo")):
                    continue
                path = base_path / name
                try:
                    stat = path.stat()
                    rel = path.relative_to(root).as_posix()
                except (OSError, ValueError):
                    continue
                digest.update(
                    f"{rel}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode("utf-8"))
                count += 1
                if count >= MAX_TREE_ENTRIES:
                    return digest.hexdigest()
    except OSError:
        pass
    return digest.hexdigest()


__all__ = ["workspace_fingerprint"]
