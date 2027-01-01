"""主会话生命周期：分支、恢复、重命名、归档与录制器切换。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Sequence, cast

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.core.events import AgentEvent, EventBus, RunCancelled, RunFinished, RunFailed, RunStarted, StepStarted, ToolCallCompleted
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.messages import Message
from krelcode.core.redact import SecretRedactor
from krelcode.decision.agent.context.context_checkpoint import ContextCheckpoint
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from .continuation import SessionContinuationAdapter
from .memory import MemoryStore, sync_memory_fragment
from .manager import (
    SessionInfo,
    append_session_metadata,
    archive_session,
    inspect_session,
    resolve_session_target,
)
from .entry_tree import load_entry_records
from .recorder import SessionRecorder, new_session_path


class SessionLifecycleError(RuntimeError):
    """会话操作无法完成。"""


class SessionConfirmationRequired(SessionLifecycleError):
    """删除会话需要明确确认。"""

    def __init__(self, target: str) -> None:
        super().__init__(f"删除会话需要确认: {target}")
        self.target = target


@dataclass(frozen=True)
class DeletedSession:
    source: Path
    archive_path: Path


class SessionLifecycle:
    """独占当前会话文件切换，保证 loop、recorder 与 runtime id 一致。"""

    def __init__(
        self,
        loop: AgentLoop,
        sessions_dir: Optional[Path],
        session_path: Path | str | None = None,
        *,
        runtime: Optional[AgentRuntime] = None,
        redactor: Optional[SecretRedactor] = None,
        continuation: Optional[SessionContinuationAdapter] = None,
    ) -> None:
        self.loop = loop
        self.sessions_dir = Path(sessions_dir) if sessions_dir else None
        self.session_path = Path(session_path) if session_path else None
        self.runtime = runtime
        self.redactor = redactor
        self.on_switch: Optional[Callable[[], None]] = None
        self.context_checkpoints = loop.services.context.checkpoint
        self.continuation = continuation or SessionContinuationAdapter(
            loop,
            context_checkpoints=self.context_checkpoints,
            memory_store=loop.services.session.memory,
            task_runtime=(
                runtime.task_runtime if runtime is not None else None),
        )
        memory_store = loop.services.session.memory
        if memory_store is not None and self.session_path is not None:
            memory_store.bind_session(self.session_path.stem)
            sync_memory_fragment(loop, cast(MemoryStore, memory_store))

    @property
    def metadata(self) -> dict[str, Any]:
        recorder = self.loop.services.session.recorder
        if recorder is not None and Path(recorder.path) == self.session_path:
            return dict(recorder.metadata)
        return {}

    def _new_metadata(
        self,
        path: Path,
        *,
        title: str,
        parent_id: str = "",
    ) -> dict[str, Any]:
        return {
            "session_id": path.stem,
            "title": title,
            "parent_id": parent_id,
            "provider": str(getattr(self.loop.services.core.llm, "name", "") or ""),
            "model": str(getattr(self.loop.services.core.llm, "model", "") or ""),
            "workspace": str(self.loop.tool_context.workspace_root),
            "created_at": time.time(),
        }

    def _flush_current(self) -> None:
        recorder = self.loop.services.session.recorder
        if recorder is not None and Path(recorder.path) == self.session_path:
            recorder.flush_history()

    def _activate(
        self,
        path: Path,
        *,
        title: str,
        parent_id: str,
        parent_entry_id: str = "",
        context_checkpoint: Optional[ContextCheckpoint] = None,
    ) -> None:
        if self.sessions_dir is None:
            raise SessionLifecycleError("会话目录未知，无法切换会话")
        old = self.loop.services.session.recorder
        if old is not None:
            old.detach()
        metadata = self._new_metadata(
            path, title=title, parent_id=parent_id)
        recorder = SessionRecorder(
            path,
            lambda: self.loop.history,
            redactor=self.redactor,
            metadata=metadata,
        )
        recorder.attach(self.loop.services.core.bus)
        if parent_entry_id:
            recorder.set_inherited_parent(
                parent_entry_id, len(self.loop.history))
        recorder.flush_history()
        self.loop.services.session.recorder = recorder
        self.session_path = path
        if self.runtime is not None:
            self.runtime.bind_session(path.stem)
        memory_store = self.loop.services.session.memory
        if memory_store is not None:
            memory_store.bind_session(path.stem)
            sync_memory_fragment(
                self.loop, cast(MemoryStore, memory_store))
        if self.on_switch is not None:
            self.on_switch()
        if context_checkpoint is not None:
            recorder.record_context_checkpoint(
                context_checkpoint.metadata_record())
            self.continuation.resume(RuntimeCheckpointRef(
                checkpoint_id=context_checkpoint.id,
                kind="context",
                session_id=path.stem,
                turn_id=context_checkpoint.turn_id,
            ))

    def fork(
        self,
        title: str = "",
        *,
        history: Optional[List[Message]] = None,
        context_checkpoint_id: str = "",
    ) -> Path:
        """建立独立会话；可指定历史边界，原会话与工作区保持不变。"""
        if self.sessions_dir is None:
            raise SessionLifecycleError("会话目录未知，无法 fork")
        title = title.strip() or f"Fork · {time.strftime('%Y-%m-%d %H:%M:%S')}"
        self._validate_title(title)
        self._flush_current()
        recorder_before = self.loop.services.session.recorder
        parent_entry_id = (
            recorder_before.current_entry_id
            if recorder_before is not None else "")
        parent_id = self.session_path.stem if self.session_path else ""
        source_session_id = parent_id
        if history is not None:
            self.loop.history = list(history)
        self.loop.rebuild_working_context()
        path = new_session_path(self.sessions_dir)
        memory_store = self.loop.services.session.memory
        if memory_store is not None and source_session_id:
            memory_store.copy_session(source_session_id, path.stem)
        copied_checkpoint = None
        if (
            self.context_checkpoints is not None
            and context_checkpoint_id
        ):
            copied_checkpoint = self.context_checkpoints.copy_reference(
                context_checkpoint_id,
                session_id=path.stem,
                parent_checkpoint_id=context_checkpoint_id,
            )
        self._activate(
            path,
            title=title,
            parent_id=parent_id,
            parent_entry_id=parent_entry_id,
            context_checkpoint=copied_checkpoint,
        )
        return path

    def resume(self, path: Path, log: Callable[[str], None] = print) -> bool:
        """恢复历史后建立新分支，避免覆盖被恢复的原始会话。"""
        path = Path(path)
        old_path = self.session_path
        if old_path is not None and path.resolve() == old_path.resolve():
            restored = self.continuation.resume_session(path, log=log) is not None
            if restored and self.on_switch is not None:
                self.on_switch()
            return restored
        info = inspect_session(path)
        parent_id = info.session_id if info is not None else path.stem
        title_source = (info.title or info.preview) if info is not None else ""
        title = f"Resumed · {title_source}" if title_source else "Resumed session"
        self._flush_current()
        if self.continuation.resume_session(path, log=log) is None:
            return False
        if self.sessions_dir is not None:
            new_path = new_session_path(self.sessions_dir)
            memory_store = self.loop.services.session.memory
            if memory_store is not None:
                memory_store.copy_session(path.stem, new_path.stem)
            copied_checkpoint = None
            if self.context_checkpoints is not None:
                source_checkpoint = self.context_checkpoints.latest_for_session(
                    path.stem)
                if source_checkpoint is not None:
                    copied_checkpoint = self.context_checkpoints.copy_reference(
                        source_checkpoint,
                        session_id=new_path.stem,
                        parent_checkpoint_id=source_checkpoint.id,
                    )
            source_entries = load_entry_records(path)
            self._activate(
                new_path,
                title=title[:80],
                parent_id=parent_id,
                parent_entry_id=(
                    str(source_entries[-1].get("entry_id") or "")
                    if source_entries else ""),
                context_checkpoint=copied_checkpoint,
            )
        return True

    def rename(self, title: str) -> Path:
        title = title.strip()
        self._validate_title(title)
        if self.session_path is None or not self.session_path.is_file():
            raise SessionLifecycleError("当前没有可重命名的会话")
        recorder = self.loop.services.session.recorder
        if recorder is not None and Path(recorder.path) == self.session_path:
            recorder.update_metadata(title=title)
        else:
            append_session_metadata(self.session_path, title=title)
        return self.session_path

    def delete(self, target: str, *, confirmed: bool = False) -> DeletedSession:
        if self.sessions_dir is None:
            raise SessionLifecycleError("会话目录未知，无法删除")
        path = resolve_session_target(target, self.sessions_dir)
        if path is None:
            raise SessionLifecycleError(f"找不到会话: {target}")
        path = path.resolve()
        root = self.sessions_dir.resolve()
        if path.parent != root:
            raise SessionLifecycleError("只能删除当前工作区会话目录中的会话")
        if self.session_path is not None and path == self.session_path.resolve():
            raise SessionLifecycleError("不能删除当前活动会话；先 /fork 或 /resume 切换")
        if not confirmed:
            raise SessionConfirmationRequired(target)
        return DeletedSession(path, archive_session(path, self.sessions_dir))

    @staticmethod
    def _validate_title(title: str) -> None:
        if not title or "\n" in title or "\r" in title:
            raise SessionLifecycleError("会话名称不能为空或包含换行")
        if len(title) > 80:
            raise SessionLifecycleError("会话名称最多 80 个字符")

# -- Workspace checkpoints: step-level file snapshots and conflict-safe restore -----------------
import hashlib
import os
import subprocess
import tempfile
import uuid

from krelcode.core.layout import WorkspaceLayout
from krelcode.core.events import RunFailed, StepStarted, ToolCallCompleted

_WS_EXCLUDED_DIRS = frozenset({
    ".git", ".krelcode", "node_modules", ".venv", "venv", "env",
    "__pycache__", ".mypy_cache", ".pytest_cache", "dist", "build",
    "target", ".next", "coverage", ".tox", ".ruff_cache", "vendor",
})
_WS_MAX_FILES = 3000
_WS_MAX_FILE_BYTES = 2 * 1024 * 1024


def _ws_hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ws_canonical_digest(files: Mapping[str, Mapping[str, Any]]) -> str:
    payload = json.dumps(
        {path: {key: item.get(key) for key in ("digest", "kind", "mode", "target")}
         for path, item in sorted(files.items())},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _ws_hash_bytes(payload.encode("utf-8"))


def _ws_safe_rel(value: str) -> bool:
    path = Path(value)
    return bool(value) and not path.is_absolute() and ".." not in path.parts


class WorkspaceSnapshotStore:
    """Content-addressed, step-level workspace snapshots with safe restore."""

    def __init__(self, workspace_root: Path) -> None:
        self.root = Path(workspace_root).resolve()
        self.layout = WorkspaceLayout.for_workspace(self.root)
        self.base = self.layout.workspace_checkpoints
        self.manifests = self.base / "manifests"
        self.blobs = self.base / "blobs"
        self.manifests.mkdir(parents=True, exist_ok=True)
        self.blobs.mkdir(parents=True, exist_ok=True)
        self._last_digest = ""
        self._last_snapshot_id = ""
        self._load_latest()

    def _load_latest(self) -> None:
        latest: Optional[dict[str, object]] = None
        for path in sorted(self.manifests.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, Mapping) and float(str(raw.get("created_at") or 0)) >= float(
                    float(str((latest or {}).get("created_at") or 0))):
                latest = dict(raw)
        if latest is not None:
            self._last_digest = str(latest.get("workspace_digest") or "")
            self._last_snapshot_id = str(latest.get("snapshot_id") or "")

    def _blob_path(self, digest: str) -> Path:
        return self.blobs / digest[:2] / digest

    def load_blob(self, digest: str) -> bytes:
        return self._blob_path(digest).read_bytes()

    def _scan(
        self,
        *,
        store_blobs: bool,
        max_files: int = _WS_MAX_FILES,
        max_file_bytes: int = _WS_MAX_FILE_BYTES,
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], str]:
        files: dict[str, dict[str, Any]] = {}
        skipped: list[dict[str, Any]] = []
        coverage = "full"
        for current, dirnames, filenames in os.walk(self.root, topdown=True, followlinks=False):
            dirnames[:] = sorted(
                name for name in dirnames
                if name not in _WS_EXCLUDED_DIRS
            )
            for name in sorted(filenames):
                full = Path(current) / name
                rel = full.relative_to(self.root).as_posix()
                if not _ws_safe_rel(rel):
                    continue
                if len(files) >= max_files:
                    coverage = "partial"
                    if len(skipped) < 50:
                        skipped.append({"path": rel, "reason": "file_limit"})
                    continue
                try:
                    stat = full.lstat()
                    mode = stat.st_mode & 0o777
                    if full.is_symlink():
                        target = os.readlink(full)
                        files[rel] = {
                            "digest": _ws_hash_bytes(("symlink:" + target).encode()),
                            "kind": "symlink", "target": target, "size": len(target),
                            "mode": mode,
                        }
                        continue
                    if not full.is_file():
                        continue
                    if stat.st_size > max_file_bytes:
                        coverage = "partial"
                        if len(skipped) < 50:
                            skipped.append({"path": rel, "reason": "size_limit",
                                            "size": stat.st_size})
                        continue
                    data = full.read_bytes()
                except OSError as exc:
                    coverage = "partial"
                    if len(skipped) < 50:
                        skipped.append({"path": rel, "reason": f"read_error:{type(exc).__name__}"})
                    continue
                digest = _ws_hash_bytes(data)
                if store_blobs:
                    blob = self._blob_path(digest)
                    if not blob.exists():
                        blob.parent.mkdir(parents=True, exist_ok=True)
                        tmp = blob.with_name(blob.name + f".tmp-{uuid.uuid4().hex[:8]}")
                        tmp.write_bytes(data)
                        try:
                            tmp.replace(blob)
                        except OSError:
                            tmp.unlink(missing_ok=True)
                files[rel] = {
                    "digest": digest, "kind": "file", "size": len(data),
                    "mode": 0o755 if mode & 0o111 else 0o644,
                }
        return files, skipped, coverage

    def snapshot(
        self,
        *,
        session_id: str = "",
        turn_id: str = "",
        step: int = 0,
        event: str = "",
        phase: str = "",
        tool_name: str = "",
        tool_call_id: str = "",
        created_at: Optional[float] = None,
        force: bool = False,
    ) -> dict[str, Any]:
        timestamp = float(created_at if created_at is not None else time.time())
        files, skipped, coverage = self._scan(store_blobs=True)
        digest = _ws_canonical_digest(files)
        if not force and digest == self._last_digest and self._last_snapshot_id:
            existing = self.load(self._last_snapshot_id)
            return {**existing, "reused": True}
        snapshot_id = f"ws-{time.time_ns()}-{uuid.uuid4().hex[:6]}"
        previous_id = self._last_snapshot_id if self._last_digest != digest else ""
        manifest: dict[str, object] = {
            "schema": "workspace-checkpoint-v1",
            "snapshot_id": snapshot_id,
            "created_at": timestamp,
            "session_id": session_id, "turn_id": turn_id, "step": step,
            "event": event, "phase": phase,
            "tool_name": tool_name, "tool_call_id": tool_call_id,
            "workspace_digest": digest,
            "parent_snapshot_id": previous_id,
            "files": files, "skipped": skipped, "coverage": coverage,
            "stats": {
                "file_count": len(files),
                "total_bytes": sum(int(item.get("size") or 0) for item in files.values()),
                "skipped_count": len(skipped),
            },
        }
        target = self.manifests / f"{snapshot_id}.json"
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        tmp.replace(target)
        self._last_digest, self._last_snapshot_id = digest, snapshot_id
        return manifest

    def load(self, snapshot_id: str) -> dict[str, Any]:
        safe = "".join(ch for ch in str(snapshot_id or "") if ch.isalnum() or ch in "-_.")
        path = self.manifests / f"{safe}.json"
        if not path.is_file():
            raise ValueError(f"找不到 workspace checkpoint: {snapshot_id}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("workspace checkpoint 格式错误")
        return dict(raw)

    def list_snapshots(self, *, session_id: str = "", limit: int = 200) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for path in sorted(self.manifests.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, Mapping) and (
                    not session_id or not raw.get("session_id")
                    or raw.get("session_id") == session_id):
                records.append(dict(raw))
        records.sort(key=lambda item: (float(item.get("created_at") or 0),
                                       str(item.get("snapshot_id") or "")))
        return records[-max(1, int(limit)):]

    def latest_before(
        self, session_id: str, timestamp: float,
    ) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        records = self.list_snapshots(session_id=session_id)
        eligible = [item for item in records
                    if not timestamp or float(item.get("created_at") or 0) <= timestamp]
        if not eligible:
            return None, None
        latest = eligible[-1]
        previous = eligible[-2] if len(eligible) >= 2 else None
        return latest, previous

    def timeline_info(self, session_id: str, timestamp: float) -> dict[str, Any]:
        latest, previous = self.latest_before(session_id, timestamp)
        if latest is None:
            return {}
        raw_files = latest.get("files")
        files: Mapping[str, Any] = raw_files if isinstance(raw_files, Mapping) else {}
        raw_prev = previous.get("files") if previous is not None else None
        prev_files: Mapping[str, Any] = raw_prev if isinstance(raw_prev, Mapping) else {}
        changed = [
            path for path in sorted(set(files) | set(prev_files))
            if (files.get(path) or {}).get("digest") != (prev_files.get(path) or {}).get("digest")
        ]
        return {
            "snapshot_id": latest.get("snapshot_id"),
            "created_at": latest.get("created_at"),
            "event": latest.get("event", ""), "phase": latest.get("phase", ""),
            "tool_name": latest.get("tool_name", ""),
            "workspace_digest": latest.get("workspace_digest"),
            "file_count": len(files),
            "changed_files": changed[:50],
            "changed_count": len(changed),
            "coverage": latest.get("coverage", "full"),
            "skipped_count": len(latest.get("skipped") or []),
            "restore_preview_available": True,
        }

    def preview_restore(
        self, snapshot_id: str, *, include_diff: bool = True,
        max_diff_files: int = 20,
    ) -> dict[str, Any]:
        import difflib
        manifest = self.load(snapshot_id)
        raw_snap = manifest.get("files")
        snap_files: Mapping[str, Any] = raw_snap if isinstance(raw_snap, Mapping) else {}
        current_files, current_skipped, current_coverage = self._scan(store_blobs=False)
        restore_missing: list[str] = []
        conflicts: list[str] = []
        unchanged = 0
        diffs: dict[str, dict[str, object]] = {}
        for rel, target in sorted(snap_files.items()):
            if not isinstance(target, Mapping):
                continue
            current = current_files.get(rel)
            if current is None:
                restore_missing.append(rel)
            elif (current.get("digest") == target.get("digest")
                  and current.get("kind") == target.get("kind")
                  and current.get("mode") == target.get("mode")):
                unchanged += 1
            else:
                conflicts.append(rel)
            if include_diff and len(diffs) < max_diff_files and (
                    rel in restore_missing or rel in conflicts):
                path = self.root / rel
                try:
                    current_bytes = path.read_bytes() if path.is_file() and not path.is_symlink() else b""
                    target_entry = target if isinstance(target, Mapping) else {}
                    snapshot_bytes = (
                        self.load_blob(str(target_entry.get("digest") or ""))
                        if target_entry.get("kind") == "file" else b"")
                    try:
                        current_text = current_bytes.decode("utf-8")
                        snapshot_text = snapshot_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        diffs[rel] = {"binary": True, "status": "conflict" if rel in conflicts else "missing"}
                    else:
                        diff = list(difflib.unified_diff(
                            current_text.splitlines(), snapshot_text.splitlines(),
                            fromfile=f"current/{rel}", tofile=f"snapshot/{rel}",
                            lineterm="", n=2))
                        diffs[rel] = {
                            "binary": False,
                            "status": "conflict" if rel in conflicts else "missing",
                            "preview": "\n".join(diff[:80]),
                            "truncated": len(diff) > 80,
                        }
                except OSError as exc:
                    diffs[rel] = {"error": f"{type(exc).__name__}: {exc}"}
        extras = sorted(set(current_files) - set(snap_files))
        return {
            "schema": "workspace-restore-preview-v1",
            "snapshot_id": snapshot_id,
            "workspace_digest": manifest.get("workspace_digest"),
            "current_digest": _ws_canonical_digest(current_files),
            "restore_files": restore_missing + conflicts,
            "missing_files": restore_missing,
            "conflicts": conflicts,
            "extras": extras,
            "unchanged_count": unchanged,
            "skipped": list(manifest.get("skipped") or []),
            "current_skipped": current_skipped,
            "coverage": manifest.get("coverage", "full"),
            "current_coverage": current_coverage,
            "diffs": diffs,
            "requires_confirmation": bool(conflicts or extras),
            "modes": ["abort", "keep_current", "apply", "merge"],
        }

    def _write_entry(self, rel: str, entry: Mapping[str, object]) -> None:
        if not _ws_safe_rel(rel):
            raise ValueError(f"非法路径: {rel}")
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or target.exists():
            if target.is_dir() and not target.is_symlink():
                raise ValueError(f"目标路径是目录: {rel}")
            target.unlink()
        if entry.get("kind") == "symlink":
            os.symlink(str(entry.get("target") or ""), target)
            return
        data = self.load_blob(str(entry.get("digest") or ""))
        tmp = target.with_name(target.name + f".wsrestore-{uuid.uuid4().hex[:6]}")
        tmp.write_bytes(data)
        mode = int(str(entry.get("mode") or 0o644))
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        tmp.replace(target)

    def _merge_text(
        self, rel: str, parent: Mapping[str, object], target: Mapping[str, object],
    ) -> Optional[bytes]:
        base_entry = parent.get(rel) if isinstance(parent, Mapping) else None
        if not isinstance(base_entry, Mapping) or base_entry.get("kind") != "file":
            return None
        if target.get("kind") != "file":
            return None
        git = shutil.which("git")
        if not git:
            return None
        try:
            base = self.load_blob(str(base_entry.get("digest") or ""))
            theirs = self.load_blob(str(target.get("digest") or ""))
            current_path = self.root / rel
            ours = current_path.read_bytes() if current_path.is_file() else b""
            base.decode("utf-8"); ours.decode("utf-8"); theirs.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        with tempfile.TemporaryDirectory(prefix="krel-ws-merge-") as tmp:
            files = []
            for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
                path = Path(tmp) / name
                path.write_bytes(data)
                files.append(str(path))
            result = subprocess.run(
                [git, "merge-file", "-p", *files],
                capture_output=True, text=True, errors="replace", check=False)
            if result.returncode != 0:
                return None
            return result.stdout.encode("utf-8")

    def restore(
        self,
        snapshot_id: str,
        *,
        mode: str = "abort",
        force: bool = False,
        delete_extra: bool = False,
        session_id: str = "",
    ) -> dict[str, Any]:
        manifest = self.load(snapshot_id)
        preview = self.preview_restore(snapshot_id, include_diff=False)
        conflicts = list(preview.get("conflicts") or [])
        missing = list(preview.get("missing_files") or [])
        extras = list(preview.get("extras") or [])
        if not conflicts and not missing and not extras:
            return {"schema": "workspace-restore-v1", "status": "noop",
                    "snapshot_id": snapshot_id, "restored": [], "deleted": [],
                    "skipped_conflicts": [], "safety_snapshot_id": "",
                    "preview": preview}
        if mode not in {"abort", "keep_current", "apply", "merge"}:
            raise ValueError(f"未知 restore mode: {mode}")
        if mode == "abort" and (conflicts or missing):
            return {"schema": "workspace-restore-v1", "status": "aborted",
                    "snapshot_id": snapshot_id, "restored": [], "deleted": [],
                    "skipped_conflicts": conflicts, "safety_snapshot_id": "",
                    "preview": preview}
        if mode in {"apply", "merge"} and conflicts and not force:
            return {"schema": "workspace-restore-v1",
                    "status": "conflict_requires_force",
                    "snapshot_id": snapshot_id, "restored": [], "deleted": [],
                    "skipped_conflicts": conflicts, "safety_snapshot_id": "",
                    "preview": preview}
        raw_snap = manifest.get("files")
        snap_files: Mapping[str, Any] = raw_snap if isinstance(raw_snap, Mapping) else {}
        parent_manifest: Mapping[str, Any] = {}
        parent_id = str(manifest.get("parent_snapshot_id") or "")
        if parent_id:
            try:
                parent_manifest = self.load(parent_id)
            except (ValueError, OSError):
                parent_manifest = {}
        raw_parent = parent_manifest.get("files")
        parent_files: Mapping[str, Any] = raw_parent if isinstance(raw_parent, Mapping) else {}
        safety = self.snapshot(
            session_id=session_id or str(manifest.get("session_id") or ""),
            event="pre_restore", phase="safety", created_at=time.time(), force=True)
        safety_id = str(safety.get("snapshot_id") or "")
        restored: list[str] = []
        merged: list[str] = []
        skipped_conflicts: list[str] = list(conflicts) if mode == "keep_current" else []
        errors: list[str] = []
        targets = missing if mode == "keep_current" else missing + conflicts
        for rel in targets:
            if rel in conflicts and mode == "keep_current":
                continue
            entry = snap_files.get(rel)
            if not isinstance(entry, Mapping):
                continue
            if rel in conflicts and mode == "merge":
                merged_data = self._merge_text(rel, parent_files, entry)
                if merged_data is None:
                    skipped_conflicts.append(rel)
                    continue
                target_path = self.root / rel
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(merged_data)
                merged.append(rel)
                continue
            try:
                self._write_entry(rel, entry)
                restored.append(rel)
            except (OSError, ValueError) as exc:
                errors.append(f"{rel}: {type(exc).__name__}: {exc}")
        deleted: list[str] = []
        if delete_extra and mode in {"apply", "merge"}:
            for rel in extras:
                if not _ws_safe_rel(rel):
                    continue
                path = self.root / rel
                try:
                    if path.is_file() or path.is_symlink():
                        path.unlink()
                        deleted.append(rel)
                except OSError:
                    errors.append(f"{rel}: delete_failed")
        return {
            "schema": "workspace-restore-v1",
            "status": "applied" if not errors else "partial",
            "snapshot_id": snapshot_id,
            "mode": mode,
            "restored": restored, "merged": merged, "deleted": deleted,
            "skipped_conflicts": skipped_conflicts, "errors": errors,
            "safety_snapshot_id": safety_id,
            "preview": preview,
        }

    def materialize(self, snapshot_id: str, target_dir: Path) -> dict[str, Any]:
        manifest = self.load(snapshot_id)
        target_root = Path(target_dir).resolve()
        target_root.mkdir(parents=True, exist_ok=True)
        raw_files = manifest.get("files")
        files: Mapping[str, Any] = raw_files if isinstance(raw_files, Mapping) else {}
        count = 0
        for rel, entry in sorted(files.items()):
            if not isinstance(entry, Mapping) or not _ws_safe_rel(rel):
                continue
            destination = target_root / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists() or destination.is_symlink():
                if destination.is_dir() and not destination.is_symlink():
                    raise ValueError(f"目标路径是目录: {rel}")
                destination.unlink()
            if entry.get("kind") == "symlink":
                os.symlink(str(entry.get("target") or ""), destination)
            else:
                destination.write_bytes(self.load_blob(str(entry.get("digest") or "")))
                try:
                    os.chmod(destination, int(entry.get("mode") or 0o644))
                except OSError:
                    pass
            count += 1
        return {
            "schema": "workspace-fork-v1",
            "snapshot_id": snapshot_id,
            "target": str(target_root),
            "file_count": count,
            "workspace_digest": manifest.get("workspace_digest"),
        }


