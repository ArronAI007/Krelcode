"""Atomic, redacted persistence for full-context checkpoints."""

from __future__ import annotations

import copy
import json
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

from krelcode.agent.context.context_checkpoint_models import (
    CONTEXT_CHECKPOINT_DIRNAME,
    CONTEXT_CHECKPOINT_VERSION,
    SUPPORTED_CONTEXT_CHECKPOINT_VERSIONS,
    ContextCheckpoint,
    FileHash,
    MemoryReference,
    WorkspaceFingerprint,
    collect_tracked_files,
    hash_tracked_files,
)
from krelcode.agent.context.context_plan import ContextPlanSnapshot
from krelcode.core.layout import COMPACT_CHECKPOINTS_SUBDIR, WORKSPACE_DIRNAME
from krelcode.agent.value_utils import nonnegative_int
from krelcode.core.codec import history_from_dicts
from krelcode.core.messages import Message
from krelcode.core.redact import SecretRedactor
from krelcode.core.durable_files import atomic_write_text
from types import SimpleNamespace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from krelcode.agent.context.compact_summary import CompactSummary


LEGACY_COMPACT_CHECKPOINT_DIRNAME = (
    Path(WORKSPACE_DIRNAME) / COMPACT_CHECKPOINTS_SUBDIR)
_SUPPORTED_COMPACT_PAYLOAD_VERSIONS = frozenset({1, 2})


class ContextCheckpointStore:
    """Atomic, redacted, workspace-local store for context + compact checkpoints.

    compact checkpoint 是 ``kind="compact"`` 的 ContextCheckpoint：压缩前权威
    history 存在 ``history``，摘要存在 ``compact_summary``，压缩元数据
    （trigger/before/after/boundary/source_savings/rehydration/quality）存在
    ``compact_meta``。旧 ``.krelcode/compact-checkpoints/`` 只读兼容：新写入
    一律进 ``.krelcode/context-checkpoints/``。
    """

    def __init__(
        self,
        workspace_root: Path,
        *,
        redactor: Optional[SecretRedactor] = None,
        directory: Optional[Path] = None,
    ) -> None:
        self.root = Path(workspace_root).resolve()
        self.dir = Path(directory) if directory is not None else (
            self.root / CONTEXT_CHECKPOINT_DIRNAME)
        self.legacy_compact_dir = self.root / LEGACY_COMPACT_CHECKPOINT_DIRNAME
        self.redactor = redactor

    def record(
        self,
        *,
        history: Sequence[Message],
        session_id: str = "",
        turn_id: str = "",
        phase: str = "end",
        working_context: Optional[Mapping[str, object]] = None,
        file_hashes: Sequence[FileHash] = (),
        workspace: Optional[WorkspaceFingerprint] = None,
        compact_checkpoint_id: str = "",
        compact_summary: Optional[Mapping[str, object]] = None,
        memory_query: str = "",
        memory_refs: Sequence[MemoryReference] = (),
        context_plan: Optional[ContextPlanSnapshot] = None,
        plan: Optional[Mapping[str, object]] = None,
        copied_from: str = "",
        parent_checkpoint_id: str = "",
        kind: str = "context",
        compact_meta: Optional[Mapping[str, object]] = None,
        created_at: Optional[float] = None,
    ) -> Optional[ContextCheckpoint]:
        timestamp = float(created_at if created_at is not None else time.time())
        checkpoint_id = self._next_id(timestamp)
        checkpoint = ContextCheckpoint(
            id=checkpoint_id,
            created_at=timestamp,
            session_id=str(session_id or ""),
            turn_id=str(turn_id or ""),
            phase=str(phase or "end"),
            history=tuple(copy.deepcopy(list(history))),
            working_context=dict(working_context or {}),
            file_hashes=tuple(file_hashes),
            workspace=workspace or WorkspaceFingerprint(captured_at=timestamp),
            compact_checkpoint_id=str(compact_checkpoint_id or ""),
            compact_summary=dict(compact_summary or {}),
            memory_query=str(memory_query or ""),
            memory_refs=tuple(memory_refs),
            context_plan=context_plan or ContextPlanSnapshot(),
            plan=dict(plan or {}),
            copied_from=str(copied_from or ""),
            parent_checkpoint_id=str(parent_checkpoint_id or ""),
            kind=str(kind or "context"),
            compact_meta=dict(compact_meta or {}),
        )
        return self._write(checkpoint)

    def record_compact(
        self,
        *,
        pre_compact_history: Sequence[Message],
        summary: "CompactSummary",
        trigger: str,
        before_tokens: int,
        after_tokens: int,
        session_id: str = "",
        turn_id: str = "",
        boundary: Optional[Mapping[str, object]] = None,
        source_savings: Optional[Mapping[str, int]] = None,
        working_context: Optional[Mapping[str, object]] = None,
        rehydration: Optional[Mapping[str, object]] = None,
        quality: Optional[Mapping[str, object]] = None,
        file_hashes: Optional[Sequence[FileHash]] = None,
        created_at: Optional[float] = None,
    ) -> Optional[ContextCheckpoint]:
        """Persist a pre-compact checkpoint as ``kind="compact"``."""
        timestamp = float(created_at if created_at is not None else time.time())
        working_record = dict(working_context or {})
        if file_hashes is None:
            entries = working_record.get("entries")
            working_view = SimpleNamespace(entries=tuple(
                SimpleNamespace(metadata=dict(item.get("metadata") or {}))
                for item in entries
                if isinstance(item, dict)
            )) if isinstance(entries, list) else None
            tracked = collect_tracked_files(
                self.root, pre_compact_history, working_view)
            captured_hashes = hash_tracked_files(tracked, self.root)
        else:
            captured_hashes = tuple(file_hashes)
        checkpoint = ContextCheckpoint(
            id=self._next_id(timestamp),
            created_at=timestamp,
            session_id=str(session_id or ""),
            turn_id=str(turn_id or ""),
            phase="compact",
            history=tuple(copy.deepcopy(list(pre_compact_history))),
            working_context=working_record,
            file_hashes=captured_hashes,
            workspace=WorkspaceFingerprint(captured_at=timestamp),
            compact_summary=dict(summary.as_dict()),
            kind="compact",
            compact_meta={
                "trigger": str(trigger or "manual"),
                "before_tokens": max(0, int(before_tokens)),
                "after_tokens": max(0, int(after_tokens)),
                "boundary": dict(boundary or {}),
                "source_savings": {
                    str(key): int(value)
                    for key, value in (source_savings or {}).items()
                },
                "rehydration": dict(rehydration or {}),
                "quality": dict(quality or {}),
            },
        )
        return self._write(checkpoint)

    def latest_compact_before(
        self,
        *,
        session_id: str,
        created_at: float,
    ) -> Optional[ContextCheckpoint]:
        """Latest compact checkpoint for a session at or before a turn start."""
        candidates = [
            item for item in self._load_all()
            if item.kind == "compact"
            and not (
                session_id and item.session_id
                and item.session_id != session_id)
            and item.created_at <= float(created_at)
        ]
        return max(candidates, key=lambda item: item.created_at) if candidates else None

    def find_matching_compact_before(
        self,
        history: Sequence[Message],
        *,
        session_id: str,
        created_at: float,
    ) -> Optional[ContextCheckpoint]:
        """Find the pre-compact snapshot represented by the supplied history."""
        for checkpoint in sorted(
            self._load_all(), key=lambda item: item.created_at, reverse=True
        ):
            if checkpoint.kind != "compact":
                continue
            if (
                session_id and checkpoint.session_id
                and checkpoint.session_id != session_id
            ):
                continue
            if checkpoint.created_at > float(created_at):
                continue
            if checkpoint.matches_compact_history(history):
                return checkpoint
        return None

    def copy_reference(
        self,
        source: ContextCheckpoint | str,
        *,
        session_id: str,
        parent_checkpoint_id: str = "",
    ) -> Optional[ContextCheckpoint]:
        checkpoint = source if isinstance(source, ContextCheckpoint) else self.load(str(source))
        if checkpoint is None:
            return None
        timestamp = time.time()
        copied = replace(
            checkpoint,
            id=self._next_id(timestamp),
            created_at=timestamp,
            session_id=str(session_id or ""),
            copied_from=checkpoint.id,
            parent_checkpoint_id=(
                str(parent_checkpoint_id or "")
                or checkpoint.parent_checkpoint_id
                or checkpoint.id
            ),
        )
        return self._write(copied)

    def load(self, checkpoint_id: str) -> Optional[ContextCheckpoint]:
        safe = "".join(
            char for char in str(checkpoint_id)
            if char.isalnum() or char in {"-", "_"}
        )
        if not safe:
            return None
        loaded = self._load_file(self.dir / f"{safe}.json")
        if loaded is not None:
            return loaded
        return self._load_file(self.legacy_compact_dir / f"{safe}.json")

    def latest_for_session(
        self,
        session_id: str,
        *,
        kind: str = "context",
    ) -> Optional[ContextCheckpoint]:
        candidates = [
            item for item in self._load_all()
            if item.kind == kind
            and (not session_id or item.session_id == session_id)
        ]
        return max(candidates, key=lambda item: item.created_at) if candidates else None

    def latest_for_turn(
        self,
        session_id: str,
        turn_id: str,
        *,
        kind: str = "context",
    ) -> Optional[ContextCheckpoint]:
        candidates = [
            item for item in self._load_all()
            if item.kind == kind
            and item.session_id == session_id and item.turn_id == turn_id
        ]
        return max(candidates, key=lambda item: item.created_at) if candidates else None

    def latest_before(
        self,
        session_id: str,
        created_at: float,
        *,
        kind: str = "context",
    ) -> Optional[ContextCheckpoint]:
        candidates = [
            item for item in self._load_all()
            if item.kind == kind
            and (not session_id or item.session_id == session_id)
            and item.created_at <= float(created_at)
        ]
        return max(candidates, key=lambda item: item.created_at) if candidates else None

    def list(
        self,
        *,
        limit: int = 50,
        kind: Optional[str] = None,
    ) -> list[dict[str, object]]:
        records = sorted(
            (item for item in self._load_all()
             if kind is None or item.kind == kind),
            key=lambda item: item.created_at, reverse=True)
        return [item.metadata_record() for item in records[:max(1, int(limit))]]

    def _write(self, checkpoint: ContextCheckpoint) -> Optional[ContextCheckpoint]:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            target = self.dir / f"{checkpoint.id}.json"
            line = json.dumps(
                checkpoint.as_payload(), ensure_ascii=False,
                sort_keys=True, default=str)
            if self.redactor is not None:
                line = self.redactor.redact(line)
            atomic_write_text(target, line + "\n")
        except (OSError, TypeError, ValueError):
            return None
        return checkpoint

    def _next_id(self, timestamp: float) -> str:
        maximum = 0
        for directory in (self.dir, self.legacy_compact_dir):
            if not directory.is_dir():
                continue
            for path in directory.glob("*.json"):
                prefix = path.stem.split("-", 1)[0]
                if prefix.isdigit():
                    maximum = max(maximum, int(prefix))
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(timestamp))
        return f"{maximum + 1:06d}-{stamp}-{uuid.uuid4().hex[:6]}"

    def _load_all(self) -> Iterable[ContextCheckpoint]:
        merged: dict[str, ContextCheckpoint] = {}
        for directory in (self.legacy_compact_dir, self.dir):
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.json")):
                checkpoint = self._load_file(path)
                if checkpoint is not None:
                    merged[checkpoint.id] = checkpoint
        return [merged[key] for key in sorted(merged)]

    def _load_file(self, path: Path) -> Optional[ContextCheckpoint]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        if raw.get("type") == "compact_checkpoint":
            return _from_legacy_compact_payload(raw, fallback_id=path.stem)
        if raw.get("type") != "context_checkpoint":
            return None
        if raw.get("version") not in SUPPORTED_CONTEXT_CHECKPOINT_VERSIONS:
            return None
        try:
            return ContextCheckpoint.from_payload(raw, fallback_id=path.stem)
        except (TypeError, ValueError, KeyError, AttributeError):
            return None




def _from_legacy_compact_payload(
    raw: Mapping[str, object],
    *,
    fallback_id: str,
) -> Optional[ContextCheckpoint]:
    """Convert a v1/v2 ``compact_checkpoint`` JSON file (read-only migration)."""
    if raw.get("version") not in _SUPPORTED_COMPACT_PAYLOAD_VERSIONS:
        return None
    raw_summary = raw.get("summary_full")
    if not isinstance(raw_summary, Mapping):
        return None
    raw_messages = raw.get("history")
    if not isinstance(raw_messages, list):
        return None

    def _mapping(key: str) -> dict[str, object]:
        value = raw.get(key)
        return dict(value) if isinstance(value, Mapping) else {}

    raw_savings = raw.get("source_savings")
    savings = {
        str(key): int(value)
        for key, value in raw_savings.items()
    } if isinstance(raw_savings, Mapping) else {}
    hashes: list[FileHash] = []
    raw_hashes = raw.get("file_hashes")
    if isinstance(raw_hashes, list):
        for item in raw_hashes:
            if not isinstance(item, Mapping):
                continue
            try:
                hashes.append(FileHash.from_dict(item))
            except (TypeError, ValueError):
                continue
    raw_created = raw.get("created_at", 0.0)
    created_at = float(raw_created) if isinstance(
        raw_created, (int, float, str)) else 0.0
    meta: dict[str, object] = {
        "trigger": str(raw.get("trigger", "manual") or "manual"),
        "before_tokens": nonnegative_int(raw.get("before_tokens", 0)),
        "after_tokens": nonnegative_int(raw.get("after_tokens", 0)),
        "boundary": _mapping("boundary"),
        "source_savings": savings,
        "rehydration": _mapping("rehydration"),
        "quality": _mapping("quality"),
    }
    try:
        history = tuple(history_from_dicts(raw_messages))
        return ContextCheckpoint(
            id=str(raw.get("id", fallback_id) or fallback_id),
            created_at=created_at,
            session_id=str(raw.get("session_id", "") or ""),
            turn_id=str(raw.get("turn_id", "") or ""),
            phase="compact",
            history=history,
            working_context=_mapping("working_context"),
            file_hashes=tuple(hashes),
            compact_summary=dict(raw_summary),
            kind="compact",
            compact_meta=meta,
        )
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


__all__ = [
    "ContextCheckpointStore",
    "LEGACY_COMPACT_CHECKPOINT_DIRNAME",
]
