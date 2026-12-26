"""Content-light Skill usage and effectiveness ledger."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Mapping, Optional

from .selection import SkillSelectionDecision


class SkillUsageAction(str, Enum):
    SELECTED = "selected"
    LOADED = "loaded"
    RESOURCE_READ = "resource_read"
    SCRIPT_RUN = "script_run"


class SkillUsageOutcome(str, Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class SkillUsageRecord:
    usage_id: str
    skill_name: str
    skill_version: str
    source: str
    manifest_hash: str
    action: SkillUsageAction | str
    outcome: SkillUsageOutcome | str
    created_at: float
    session_id: str = ""
    task_id: str = ""
    duration_ms: int = 0
    steps: int = 0
    tokens: int = 0
    human_edits: int = 0
    error_kind: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "usage_id", "skill_name", "skill_version", "source",
            "manifest_hash", "session_id", "task_id", "error_kind",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "action", SkillUsageAction(self.action))
        object.__setattr__(self, "outcome", SkillUsageOutcome(self.outcome))
        for name in ("duration_ms", "steps", "tokens", "human_edits"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name) or 0)))
        object.__setattr__(self, "metadata", dict(self.metadata))

    def as_dict(self) -> dict[str, object]:
        return {
            "usage_id": self.usage_id,
            "skill_name": self.skill_name,
            "skill_version": self.skill_version,
            "source": self.source,
            "manifest_hash": self.manifest_hash,
            "action": SkillUsageAction(self.action).value,
            "outcome": SkillUsageOutcome(self.outcome).value,
            "created_at": self.created_at,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "duration_ms": self.duration_ms,
            "steps": self.steps,
            "tokens": self.tokens,
            "human_edits": self.human_edits,
            "error_kind": self.error_kind,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SkillUsageRecord":
        metadata = raw.get("metadata")
        return cls(
            usage_id=str(raw.get("usage_id") or ""),
            skill_name=str(raw.get("skill_name") or ""),
            skill_version=str(raw.get("skill_version") or ""),
            source=str(raw.get("source") or ""),
            manifest_hash=str(raw.get("manifest_hash") or ""),
            action=str(raw.get("action") or "loaded"),
            outcome=str(raw.get("outcome") or "success"),
            created_at=float(str(raw.get("created_at") or 0.0)),
            session_id=str(raw.get("session_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            duration_ms=int(str(raw.get("duration_ms") or 0)),
            steps=int(str(raw.get("steps") or 0)),
            tokens=int(str(raw.get("tokens") or 0)),
            human_edits=int(str(raw.get("human_edits") or 0)),
            error_kind=str(raw.get("error_kind") or ""),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class SkillUsageSummary:
    skill_name: str
    skill_version: str
    uses: int
    successes: int
    failures: int
    blocked: int
    success_rate: float
    average_duration_ms: float
    human_edits: int

    def as_dict(self) -> dict[str, object]:
        return {
            "skill_name": self.skill_name,
            "skill_version": self.skill_version,
            "uses": self.uses,
            "successes": self.successes,
            "failures": self.failures,
            "blocked": self.blocked,
            "success_rate": self.success_rate,
            "average_duration_ms": self.average_duration_ms,
            "human_edits": self.human_edits,
        }


class SkillUsageStore:
    def __init__(
        self,
        workspace_root: Path,
        *,
        path: Optional[Path] = None,
        limit: int = 10_000,
    ) -> None:
        self.path = (
            Path(path) if path is not None
            else _layout(Path(workspace_root)).skill_usage
        )
        self.limit = max(1, int(limit))
        self._lock = threading.RLock()
        self._pending_since_sync = 0
        self._last_sync = time.monotonic()

    def record(
        self,
        decision: SkillSelectionDecision,
        *,
        action: SkillUsageAction | str,
        outcome: SkillUsageOutcome | str,
        session_id: str = "",
        task_id: str = "",
        duration_ms: int = 0,
        steps: int = 0,
        tokens: int = 0,
        human_edits: int = 0,
        error_kind: str = "",
        metadata: Optional[Mapping[str, object]] = None,
    ) -> SkillUsageRecord:
        record = SkillUsageRecord(
            usage_id=f"skill-use-{uuid.uuid4().hex[:16]}",
            skill_name=decision.skill_name,
            skill_version=decision.version,
            source=decision.source,
            manifest_hash=decision.manifest_hash,
            action=action,
            outcome=outcome,
            created_at=time.time(),
            session_id=session_id,
            task_id=task_id,
            duration_ms=duration_ms,
            steps=steps,
            tokens=tokens,
            human_edits=human_edits,
            error_kind=error_kind,
            metadata=dict(metadata or {}),
        )
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    record.as_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n")
                handle.flush()
            self._pending_since_sync += 1
            if (
                self._pending_since_sync >= 32
                or time.monotonic() - self._last_sync >= 1.0
            ):
                self._sync()
        return record

    @staticmethod
    def _tail_lines(path: Path, limit: int) -> list[str]:
        """Read only the tail of the JSONL ledger, bounded by bytes."""
        try:
            with path.open("rb") as handle:
                handle.seek(0, 2)
                position = handle.tell()
                chunks: list[bytes] = []
                newlines = 0
                total = 0
                while position > 0 and newlines <= limit and total < 4_000_000:
                    step = min(65_536, position)
                    position -= step
                    handle.seek(position)
                    chunk = handle.read(step)
                    chunks.append(chunk)
                    newlines += chunk.count(b"\n")
                    total += len(chunk)
        except OSError:
            return []
        data = b"".join(reversed(chunks))
        return data.decode("utf-8", errors="replace").splitlines()[-limit:]

    def flush(self) -> None:
        with self._lock:
            self._sync()

    def _sync(self) -> None:
        if self._pending_since_sync == 0 or not self.path.is_file():
            self._pending_since_sync = 0
            self._last_sync = time.monotonic()
            return
        with self.path.open("ab") as handle:
            os.fsync(handle.fileno())
        self._pending_since_sync = 0
        self._last_sync = time.monotonic()

    def list(self, skill_name: str = "") -> tuple[SkillUsageRecord, ...]:
        self.flush()
        if not self.path.is_file():
            return ()
        records: list[SkillUsageRecord] = []
        lines = self._tail_lines(self.path, self.limit)
        for line in lines:
            try:
                raw = json.loads(line)
                record = SkillUsageRecord.from_dict(raw)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if not skill_name or record.skill_name == skill_name:
                records.append(record)
        return tuple(records)

    def summary(
        self,
        skill_name: str,
        *,
        version: str = "",
    ) -> SkillUsageSummary:
        records = tuple(
            item for item in self.list(skill_name)
            if not version or item.skill_version == version
        )
        successes = sum(
            1 for item in records
            if item.outcome is SkillUsageOutcome.SUCCESS)
        failures = sum(
            1 for item in records
            if item.outcome is SkillUsageOutcome.FAILURE)
        blocked = sum(
            1 for item in records
            if item.outcome is SkillUsageOutcome.BLOCKED)
        completed = successes + failures
        duration = sum(item.duration_ms for item in records)
        return SkillUsageSummary(
            skill_name=skill_name,
            skill_version=version,
            uses=len(records),
            successes=successes,
            failures=failures,
            blocked=blocked,
            success_rate=(
                successes / completed if completed else 0.0),
            average_duration_ms=(
                duration / len(records) if records else 0.0),
            human_edits=sum(item.human_edits for item in records),
        )


__all__ = [
    "SkillUsageAction",
    "SkillUsageOutcome",
    "SkillUsageRecord",
    "SkillUsageStore",
    "SkillUsageSummary",
]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
