"""Standard task workspace layout, manifest and deterministic verification."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from krelcode.contracts.environment import ContainerSessionPolicy, ContainerSessionRef
from krelcode.contracts.environment_models import EnvironmentWorkspacePolicy
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.contracts.workspace import WorkspaceArea, WorkspaceManifest, WorkspaceObject, WorkspaceObjectStatus, WorkspaceRetention
from krelcode.execution.safety.sandbox_runtime import (
    ContainerRunResult,
    ContainerSessionError,
    ContainerSessionManager,
    SandboxRuntimePolicy,
)
from krelcode.state.session.lifecycle import WorkspaceSnapshotStore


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


class ContainerSnapshotManager:
    """Commit container layers and export/restore workspace directories."""

    def __init__(
        self,
        *,
        runner: Callable[[list[str], float], ContainerRunResult] | None = None,
        timeout: float = 60.0,
        event_sink: Callable[[Mapping[str, object]], None] | None = None,
    ) -> None:
        self._runner = runner or _run_snapshot_cli
        self.timeout = max(1.0, float(timeout))
        self.event_sink = event_sink
        self.last_event_error = ""

    @staticmethod
    def _executable() -> str:
        executable = shutil.which("docker") or shutil.which("podman") or shutil.which("nerdctl")
        if not executable:
            raise ContainerSessionError("container snapshot 需要 docker、podman 或 nerdctl")
        return executable

    def _emit(self, event_type: str, ref: ContainerSessionRef, **fields: object) -> None:
        if self.event_sink is None:
            return
        try:
            self.event_sink({
                "event_type": event_type, "timestamp": time.time(),
                "container_name": ref.container_name,
                "session_id": ref.session_id,
                "environment_id": ref.environment_id,
                "container_id": ref.metadata.get("container_id", ""),
                "image_digest": ref.image_digest, **fields,
            })
            self.last_event_error = ""
        except Exception as exc:
            self.last_event_error = f"{type(exc).__name__}: {exc}"

    def commit(
        self,
        ref: ContainerSessionRef,
        image_reference: str,
        *,
        message: str = "",
        timeout: float | None = None,
    ) -> dict[str, object]:
        image = str(image_reference or "").strip()
        if not image:
            raise ValueError("snapshot image_reference 不能为空")
        argv = [self._executable(), "commit"]
        if message:
            argv += ["-m", str(message)[:300]]
        argv += [ref.container_name, image]
        result = self._runner(argv, self.timeout if timeout is None else max(1.0, float(timeout)))
        self._emit("container.snapshot_committed", ref,
                   image_reference=image, exit_code=result.exit_code)
        if result.exit_code != 0:
            raise ContainerSessionError(
                f"container commit 失败: {result.stderr.strip()[:200]}")
        return {
            "schema": "container-snapshot-v1",
            "kind": "image_commit",
            "container_name": ref.container_name,
            "session_id": ref.session_id,
            "image_reference": image,
            "image_id": result.stdout.strip(),
            "message": str(message),
            "created_at": time.time(),
        }

    def export_workspace(
        self,
        ref: ContainerSessionRef,
        host_dir: Path,
        *,
        timeout: float | None = None,
    ) -> dict[str, object]:
        destination = Path(host_dir).expanduser().resolve()
        destination.mkdir(parents=True, exist_ok=True)
        mount = ref.workspace_mount or "/workspace"
        argv = [self._executable(), "cp", f"{ref.container_name}:{mount}/.", str(destination)]
        result = self._runner(argv, self.timeout if timeout is None else max(1.0, float(timeout)))
        self._emit("container.workspace_exported", ref,
                   host_dir=str(destination), exit_code=result.exit_code)
        if result.exit_code != 0:
            raise ContainerSessionError(
                f"container workspace export 失败: {result.stderr.strip()[:200]}")
        return {
            "schema": "container-snapshot-v1",
            "kind": "workspace_export",
            "container_name": ref.container_name,
            "session_id": ref.session_id,
            "host_dir": str(destination),
            "workspace_mount": mount,
            "created_at": time.time(),
        }

    def restore_workspace(
        self,
        ref: ContainerSessionRef,
        host_dir: Path,
        *,
        timeout: float | None = None,
    ) -> dict[str, object]:
        source = Path(host_dir).expanduser().resolve()
        if not source.is_dir():
            raise ValueError(f"workspace snapshot 目录不存在: {source}")
        mount = ref.workspace_mount or "/workspace"
        argv = [self._executable(), "cp", f"{source}/.", f"{ref.container_name}:{mount}"]
        result = self._runner(argv, self.timeout if timeout is None else max(1.0, float(timeout)))
        self._emit("container.workspace_restored", ref,
                   host_dir=str(source), exit_code=result.exit_code)
        if result.exit_code != 0:
            raise ContainerSessionError(
                f"container workspace restore 失败: {result.stderr.strip()[:200]}")
        return {
            "schema": "container-snapshot-v1",
            "kind": "workspace_restore",
            "container_name": ref.container_name,
            "session_id": ref.session_id,
            "host_dir": str(source),
            "workspace_mount": mount,
            "created_at": time.time(),
        }


def _run_snapshot_cli(argv: list[str], timeout: float) -> ContainerRunResult:
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ContainerSessionError(f"container snapshot command timed out after {timeout:g}s") from exc
    except OSError as exc:
        raise ContainerSessionError(f"container snapshot command failed: {exc}") from exc
    return ContainerRunResult(
        exit_code=int(completed.returncode or 0),
        stdout=str(completed.stdout or ""), stderr=str(completed.stderr or ""))


class ContainerRepairExecutor:
    """Run one repair-rerun command inside an isolated container workspace.

    The workspace is materialized from a WorkspaceSnapshotStore snapshot and
    bind-mounted into a task-scoped persistent container. The command is
    expected to write candidate SessionEvent JSONL to ``events_path`` inside
    the container; the executor reads that file back and returns the standard
    executor payload accepted by ``DiagnosisService.validate_repair``.
    """

    def __init__(
        self,
        workspace_root: Path,
        command: Sequence[str] | Callable[[Mapping[str, object]], Sequence[str]],
        *,
        snapshot_id: str = "",
        timeout: float = 120.0,
        network_allowed: bool = False,
        image_reference: str = "python:3.12-slim",
        image_digest: str = "",
        events_path: str = "/workspace/.krelcode-validation-events.jsonl",
        manager: Any = None,
        runtime_policy: SandboxRuntimePolicy | None = None,
        event_sink: Callable[[Mapping[str, object]], None] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.command = command
        self.snapshot_id = str(snapshot_id or "")
        self.timeout = max(1.0, float(timeout))
        self.network_allowed = bool(network_allowed)
        self.image_reference = str(image_reference or "python:3.12-slim")
        self.image_digest = str(image_digest or "")
        self.events_path = str(events_path or "/workspace/.krelcode-validation-events.jsonl")
        self.manager = manager
        self.runtime_policy = runtime_policy
        self.event_sink = event_sink

    @staticmethod
    def _safe_fix_id(value: str) -> str:
        safe = "".join(ch for ch in str(value or "") if ch.isalnum() or ch in "-_.")
        return safe[:80] or "fix"

    def __call__(self, plan: Mapping[str, object]) -> dict[str, object]:
        fix_id = self._safe_fix_id(str(plan.get("fix_id") or "fix"))
        store = WorkspaceSnapshotStore(self.workspace_root)
        snapshot_id = self.snapshot_id or str(store.snapshot(
            session_id=str(plan.get("run_id") or ""),
            event="repair_validation", phase="pre_tool", force=True).get("snapshot_id") or "")
        if not snapshot_id:
            raise ValueError("无法创建 repair validation snapshot")
        isolated = store.layout.time_travel_workspaces / f"repair-{fix_id}"
        store.materialize(snapshot_id, isolated)
        policy = ContainerSessionPolicy(
            enabled=True, container_name=f"krelcode-repair-{fix_id}",
            workspace_volume=f"krelcode-repair-{fix_id}",
            workspace_bind_source=str(isolated), workspace_mount="/workspace",
            image_reference=self.image_reference, image_digest=self.image_digest,
            metadata={"fix_id": fix_id, "task_id": str(plan.get("run_id") or "")},
        )
        manager = self.manager
        if manager is None:
            runtime_policy = self.runtime_policy or SandboxRuntimePolicy(
                SandboxResourceLimits(memory_mb=512, cpu_seconds=300, storage_mb=2048, process_limit=128),
                container_image=self.image_reference)
            manager = ContainerSessionManager(runtime_policy, timeout=self.timeout, event_sink=self.event_sink)
        ref: ContainerSessionRef = manager.start(
            policy, network_allowed=self.network_allowed,
            environment_id=f"repair:{fix_id}", session_id=f"repair-{fix_id}",
            labels={"krelcode.fix_id": fix_id})
        output: dict[str, Any] | None = None
        try:
            command = self.command(plan) if callable(self.command) else self.command
            argv = [str(item) for item in command]
            if not argv:
                raise ValueError("repair validation command 不能为空")
            result = manager.exec(ref, argv, timeout=self.timeout)
            raw_events = ""
            try:
                raw_events = manager.read_file(ref, self.events_path, timeout=self.timeout)
            except Exception as exc:
                if getattr(result, "exit_code", 1) == 0:
                    raise RuntimeError(f"读取候选事件失败: {type(exc).__name__}: {exc}") from exc
            candidate_events: list[dict[str, object]] = []
            for line in str(raw_events or "").splitlines():
                if not line.strip():
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, Mapping):
                    candidate_events.append({str(k): v for k, v in parsed.items()})
            if not candidate_events:
                raise RuntimeError(
                    f"container repair executor 未产生候选事件 (exit={getattr(result, 'exit_code', '?')})")
            output = {
                "candidate_events": candidate_events,
                "candidate_run_id": f"container-{fix_id}",
                "execution": {
                    "container_name": ref.container_name,
                    "container_id": ref.metadata.get("container_id", ""),
                    "image_reference": ref.image_reference,
                    "image_digest": ref.image_digest,
                    "exit_code": getattr(result, "exit_code", 0),
                    "stdout_preview": str(getattr(result, "stdout", "") or "")[:500],
                    "stderr_preview": str(getattr(result, "stderr", "") or "")[:500],
                    "workspace_snapshot_id": snapshot_id,
                    "isolated_workspace": str(isolated),
                    "artifact_events_path": self.events_path,
                },
            }
        finally:
            cleanup_error = ""
            try:
                manager.cleanup(ref, remove_volume=True)
            except Exception as exc:
                cleanup_error = f"{type(exc).__name__}: {exc}"
            if cleanup_error and isinstance(output, dict) and isinstance(output.get("execution"), dict):
                output["execution"]["cleanup_error"] = cleanup_error
        return output if output is not None else {"candidate_events": []}


__all__ = [
    "ContainerRepairExecutor",
    "ContainerSnapshotManager",
    "TaskWorkspaceVerification",
    "build_task_workspace_manifest",
    "prepare_task_workspace",
    "transfer_directories",
    "verify_task_workspace",
]
