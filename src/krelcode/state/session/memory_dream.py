"""Idle-time memory governance proposals (AutoDream)."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import asyncio
import hashlib
import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional, Sequence, cast

from krelcode.core.events import EventBus, RunFinished, RunStarted
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import (
    MemoryCandidateObserved,
    MemoryGovernanceChanged,
)
from krelcode.contracts.derived_view import (
    DerivedJobStatus,
    DerivedViewJob,
    DerivedViewKind,
)
from krelcode.contracts.state_objects import DeletionMode
from .memory import MemoryStore
from .memory_context import memory_health_audit_reason, record_entry_delete, record_entry_write, run_memory_health_audit
from .memory_models import (
    MemoryEntry,
    MemoryKind,
    MemoryOrigin,
    MemoryScope,
    MemoryStabilityLayer,
)
from .memory_utils import memory_digest, memory_texts_conflict
from .memory_lifecycle import (
    MemoryLifecyclePolicy,
    MemoryLifecycleReaper,
    MemoryLifecycleReapResult,
)
from .memory_tombstones import MemoryTombstoneBlocked
from krelcode.core.file_lock import InterProcessFileLock
from krelcode.state.storage.derived_view_runtime import LocalDerivedViewRuntimeStore

DREAM_VIEW_ID = "memory:auto-dream"


class DreamKind(str, Enum):
    MERGE_DUPLICATES = "merge_duplicates"
    RESOLVE_CONFLICT = "resolve_conflict"
    CONSOLIDATE_TOPIC = "consolidate_topic"
    REVALIDATE_PATH = "revalidate_path"


class DreamStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True)
class MemoryDreamProposal:
    id: str
    kind: DreamKind | str
    title: str
    rationale: str
    memory_ids: tuple[str, ...]
    proposed_text: str = ""
    topic: str = ""
    confidence: float = 0.5
    status: DreamStatus | str = DreamStatus.PENDING
    created_at: str = field(default_factory=_now)
    updated_at: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", DreamKind(self.kind))
        object.__setattr__(self, "status", DreamStatus(self.status))
        object.__setattr__(self, "memory_ids", tuple(dict.fromkeys(
            str(item) for item in self.memory_ids if str(item).strip())))
        object.__setattr__(
            self, "confidence", round(
                max(0.0, min(float(self.confidence), 1.0)), 2))
        object.__setattr__(
            self, "updated_at", str(self.updated_at or self.created_at))

    @property
    def fingerprint(self) -> str:
        payload = json.dumps({
            "kind": DreamKind(self.kind).value,
            "memory_ids": self.memory_ids,
            "topic": self.topic,
            "proposed_text": self.proposed_text,
        }, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def promotion_candidate(self) -> dict[str, object]:
        return {
            "candidate_id": self.id,
            "origin": MemoryOrigin.AGENT_INFERRED.value,
            "stability_layer": MemoryStabilityLayer.PROJECT_POLICY.value,
            "target_scope": MemoryScope.PROJECT.value,
            "requires_human_approval": True,
            "may_modify_persona": False,
            "may_modify_user_profile": False,
            "memory_ids": list(self.memory_ids),
            "proposed_text": self.proposed_text,
        }

    def as_record(self) -> dict[str, object]:
        return {
            "id": self.id,
            "kind": DreamKind(self.kind).value,
            "title": self.title,
            "rationale": self.rationale,
            "memory_ids": list(self.memory_ids),
            "proposed_text": self.proposed_text,
            "topic": self.topic,
            "confidence": self.confidence,
            "status": DreamStatus(self.status).value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_record(cls, raw: dict[str, object]) -> "MemoryDreamProposal":
        raw_memory_ids = raw.get("memory_ids")
        return cls(
            id=str(raw.get("id") or ""),
            kind=str(raw.get("kind") or DreamKind.RESOLVE_CONFLICT.value),
            title=str(raw.get("title") or ""),
            rationale=str(raw.get("rationale") or ""),
            memory_ids=tuple(
                str(item) for item in cast(list[object], raw_memory_ids)
                if str(item).strip()
            ) if isinstance(raw_memory_ids, list) else (),
            proposed_text=str(raw.get("proposed_text") or ""),
            topic=str(raw.get("topic") or ""),
            confidence=float(str(raw.get("confidence") or 0.5)),
            status=str(raw.get("status") or DreamStatus.PENDING.value),
            created_at=str(raw.get("created_at") or _now()),
            updated_at=str(raw.get("updated_at") or ""),
        )


class MemoryDreamPlanner:
    """Generate deterministic governance proposals from reviewed memory."""

    def plan(self, entries: Sequence[MemoryEntry]) -> tuple[MemoryDreamProposal, ...]:
        proposals: list[MemoryDreamProposal] = []
        by_digest: dict[str, list[MemoryEntry]] = {}
        by_topic: dict[str, list[MemoryEntry]] = {}
        for entry in entries:
            by_digest.setdefault(memory_digest(entry.text), []).append(entry)
            if entry.topic:
                by_topic.setdefault(entry.topic, []).append(entry)

        for duplicates in by_digest.values():
            if len(duplicates) < 2:
                continue
            proposals.append(MemoryDreamProposal(
                id=f"dream-{uuid.uuid4().hex[:12]}",
                kind=DreamKind.MERGE_DUPLICATES,
                title=f"合并 {len(duplicates)} 条重复记忆",
                rationale="规范化文本摘要完全一致",
                memory_ids=tuple(item.id for item in duplicates),
                proposed_text=duplicates[0].text,
                topic=duplicates[0].topic,
                confidence=0.95,
            ))

        for index, first in enumerate(entries):
            for second in entries[index + 1:]:
                if not memory_texts_conflict(first.text, second.text):
                    continue
                proposals.append(MemoryDreamProposal(
                    id=f"dream-{uuid.uuid4().hex[:12]}",
                    kind=DreamKind.RESOLVE_CONFLICT,
                    title="检查潜在冲突记忆",
                    rationale="两条记忆包含相互竞争或否定的事实",
                    memory_ids=(first.id, second.id),
                    topic=first.topic or second.topic,
                    confidence=0.75,
                ))

        for topic, members in by_topic.items():
            if len(members) < 3:
                continue
            proposals.append(MemoryDreamProposal(
                id=f"dream-{uuid.uuid4().hex[:12]}",
                kind=DreamKind.CONSOLIDATE_TOPIC,
                title=f"整理主题 {topic}",
                rationale=f"该主题已有 {len(members)} 条记忆，可合并为更清晰的 Topic",
                memory_ids=tuple(item.id for item in members),
                topic=topic,
                confidence=0.65,
            ))

        for entry in entries:
            missing = [
                path for path in _absolute_paths(entry.text)
                if not Path(path).exists()
            ]
            if not missing:
                continue
            proposals.append(MemoryDreamProposal(
                id=f"dream-{uuid.uuid4().hex[:12]}",
                kind=DreamKind.REVALIDATE_PATH,
                title="记忆中的路径可能已失效",
                rationale="路径当前不存在: " + ", ".join(missing[:3]),
                memory_ids=(entry.id,),
                proposed_text=entry.text,
                topic=entry.topic,
                confidence=0.8,
            ))
        return tuple(proposals)


class MemoryDreamStore:
    """Crash-safe proposal queue with revision guards."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.path = _layout(self.workspace_root).memory_dream
        self.revision_path = self.path.with_suffix(".jsonl.revision")
        self._lock = threading.RLock()

    def revision(self) -> int:
        try:
            return max(0, int(self.revision_path.read_text(
                encoding="utf-8").strip()))
        except (OSError, ValueError):
            return 0

    def _set_revision(self, revision: int) -> None:
        self.revision_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.revision_path.with_name(
            f".{self.revision_path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temp.write_text(f"{max(0, revision)}\n", encoding="utf-8")
            temp.replace(self.revision_path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def _load(self) -> list[MemoryDreamProposal]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        latest: dict[str, MemoryDreamProposal] = {}
        for line in lines:
            try:
                raw = json.loads(line)
                if isinstance(raw, dict):
                    proposal = MemoryDreamProposal.from_record(raw)
                else:
                    continue
            except (TypeError, ValueError):
                continue
            latest[proposal.id] = proposal
        return list(latest.values())

    def _write(self, proposals: Iterable[MemoryDreamProposal]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        try:
            temp.write_text(
                "".join(
                    json.dumps(item.as_record(), ensure_ascii=False, sort_keys=True)
                    + "\n"
                    for item in proposals
                ),
                encoding="utf-8",
            )
            temp.replace(self.path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def list(
        self,
        *,
        status: Optional[DreamStatus | str] = None,
        limit: int = 100,
    ) -> tuple[MemoryDreamProposal, ...]:
        selected = DreamStatus(status) if status is not None else None
        proposals = self._load()
        if selected is not None:
            proposals = [item for item in proposals if item.status is selected]
        proposals.sort(key=lambda item: item.updated_at, reverse=True)
        return tuple(proposals[:limit] if limit > 0 else proposals)

    def merge(
        self,
        proposals: Iterable[MemoryDreamProposal],
    ) -> tuple[MemoryDreamProposal, ...]:
        with self._lock, InterProcessFileLock(self.path.with_suffix(".jsonl.lock")):
            current = self._load()
            fingerprints = {item.fingerprint for item in current}
            added: list[MemoryDreamProposal] = []
            for proposal in proposals:
                if proposal.fingerprint in fingerprints:
                    continue
                fingerprints.add(proposal.fingerprint)
                current.append(proposal)
                added.append(proposal)
            if added:
                self._write(current)
                self._set_revision(self.revision() + 1)
            return tuple(added)

    def set_status(
        self,
        proposal_id: str,
        status: DreamStatus | str,
    ) -> Optional[MemoryDreamProposal]:
        normalized = DreamStatus(status)
        with self._lock, InterProcessFileLock(self.path.with_suffix(".jsonl.lock")):
            current = self._load()
            target = next(
                (item for item in current if item.id == proposal_id), None)
            if target is None:
                return None
            updated = replace(
                target, status=normalized, updated_at=_now())
            self._write([
                updated if item.id == proposal_id else item for item in current])
            self._set_revision(self.revision() + 1)
            return updated


class MemoryDreamCoordinator:
    """Run AutoDream and apply only explicitly accepted safe proposals."""

    def __init__(
        self,
        store: MemoryStore,
        dream_store: MemoryDreamStore,
        *,
        outbox: LocalDerivedViewRuntimeStore | None = None,
    ) -> None:
        self.store = store
        self.dream_store = dream_store
        self.planner = MemoryDreamPlanner()
        self.last_failed_jobs: tuple[DerivedViewJob, ...] = ()
        metadata_index = getattr(store, "metadata_index", None)
        derived_runtime = getattr(metadata_index, "runtime_store", None)
        if outbox is not None:
            self.outbox: LocalDerivedViewRuntimeStore | None = outbox
        elif isinstance(derived_runtime, LocalDerivedViewRuntimeStore):
            self.outbox = derived_runtime
        else:
            self.outbox = None

    def run(self) -> tuple[MemoryDreamProposal, ...]:
        entries = self.store.list(
            limit=0, scopes=(MemoryScope.PROJECT,))
        return self.dream_store.merge(self.planner.plan(entries))

    def memory_watermark(self) -> str:
        """Content-independent digest of reviewed project memory state."""
        entries = self.store.list(
            limit=0, scopes=(MemoryScope.PROJECT,), include_inactive=True)
        payload = [
            [entry.id, entry.revision, entry.updated_at, memory_digest(entry.text)]
            for entry in sorted(entries, key=lambda item: item.id)
        ]
        return hashlib.sha256(json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")).hexdigest()

    def enqueue_auto_dream(
        self,
        *,
        available_at: float = 0.0,
    ) -> DerivedViewJob | None:
        """Persist one idempotent AutoDream job into the derived-view outbox."""
        if self.outbox is None:
            return None
        watermark = self.memory_watermark()
        return self.outbox.enqueue(
            view_id=DREAM_VIEW_ID,
            kind=DerivedViewKind.CUSTOM,
            source_watermark=f"memory:{watermark}",
            idempotency_key=f"memory-dream:{watermark}",
            payload={"job": "auto_dream_plan", "watermark": watermark},
            available_at=available_at,
        )

    def process_pending(
        self,
        *,
        limit: int = 1,
        retry_delay_ms: int = 1_000,
        max_attempts: int = 5,
    ) -> tuple[MemoryDreamProposal, ...]:
        """Claim and execute queued AutoDream jobs (lease/retry/dead-letter)."""
        if self.outbox is None:
            return self.run()
        pending = self.outbox.jobs(
            view_id=DREAM_VIEW_ID,
            statuses=(DerivedJobStatus.PENDING,),
            limit=max(1, int(limit)),
        )
        created: list[MemoryDreamProposal] = []
        failed: list[DerivedViewJob] = []
        for job in pending:
            claimed = self.outbox.claim(limit=1, job_id=job.job_id)
            if not claimed:
                continue
            try:
                entries = self.store.list(
                    limit=0, scopes=(MemoryScope.PROJECT,))
                merged = self.dream_store.merge(self.planner.plan(entries))
                self.outbox.complete(job.job_id)
                created.extend(merged)
            except Exception as exc:
                failed.append(self.outbox.fail(
                    job.job_id,
                    f"{type(exc).__name__}: {exc}",
                    retry_delay_ms=retry_delay_ms,
                    max_attempts=max_attempts,
                ))
        self.last_failed_jobs = tuple(failed)
        return tuple(created)

    def queue_metrics(self) -> dict[str, object]:
        if self.outbox is None:
            return {}
        return self.outbox.metrics(view_id=DREAM_VIEW_ID).to_dict()

    def accept(
        self,
        proposal_id: str,
        *,
        hard_delete: bool = False,
        confirm_hard_delete: bool = False,
    ) -> Optional[MemoryDreamProposal]:
        proposal = next(
            (item for item in self.dream_store.list(limit=0)
             if item.id == proposal_id), None)
        if proposal is None or proposal.status is not DreamStatus.PENDING:
            return proposal
        if hard_delete and not confirm_hard_delete:
            raise ValueError(
                "Dream Merge 的 Hard Delete 需要明确确认")
        if proposal.kind is DreamKind.MERGE_DUPLICATES:
            entries = [
                entry for entry in self.store.list(
                    limit=0,
                    scopes=(MemoryScope.PROJECT,),
                    include_inactive=True,
                )
                if entry.id in proposal.memory_ids
            ]
            registry = getattr(self.store, "tombstone_registry", None)
            for memory_id in proposal.memory_ids:
                if registry is not None and registry.contains_id(memory_id):
                    raise MemoryTombstoneBlocked(
                        memory_id,
                        scope=MemoryScope.PROJECT.value,
                    )
            if entries:
                representative = entries[0]
                merged = self.store.add(
                    proposal.proposed_text or representative.text,
                    scope=MemoryScope.PROJECT,
                    kind=MemoryKind.KNOWLEDGE,
                    memory_type=representative.memory_type,
                    origin=MemoryOrigin.AGENT_INFERRED,
                    stability_layer=MemoryStabilityLayer.PROJECT_POLICY,
                    topic=representative.topic,
                    why=representative.why,
                    how_to_apply=representative.how_to_apply,
                    tags=("auto-dream", "merged"),
                    source="auto-dream",
                    pinned=any(item.pinned for item in entries),
                    deduplicate=False,
                    source_event_id=representative.source_event_id,
                    supersedes=tuple(
                        entry.id for entry in entries),
                    metadata={
                        "derived_from": [
                            entry.id for entry in entries
                        ],
                        "dream_proposal_id": proposal.id,
                        "merge_mode": "supersede",
                    },
                )
                record_entry_write(
                    self.store, merged, action="accepted",
                    source="auto-dream", reason=proposal.title)
                for entry in entries:
                    if entry.id == merged.id:
                        continue
                    self.store.apply_lifecycle(
                        entry.id,
                        mode=DeletionMode.SUPERSEDE,
                        reason=f"superseded by dream merge {proposal.id}",
                    )
                    record_entry_write(
                        self.store, entry, action="superseded",
                        source="auto-dream", reason=proposal.title)
                    if hard_delete:
                        self.store.forget(
                            entry.id,
                            scope=entry.scope,
                            mode="hard_delete",
                            reason=f"approved dream merge {proposal.id}",
                        )
                        record_entry_delete(
                            self.store, entry, action="deleted",
                            reason=proposal.title)
        return self.dream_store.set_status(proposal_id, DreamStatus.ACCEPTED)

    def reject(self, proposal_id: str) -> Optional[MemoryDreamProposal]:
        return self.dream_store.set_status(proposal_id, DreamStatus.REJECTED)


class MemoryDreamScheduler:
    """Run AutoDream only after an idle delay following a completed turn."""

    def __init__(
        self,
        coordinator: MemoryDreamCoordinator,
        *,
        bus: EventBus,
        idle_seconds: float = 30.0,
        run_dream: bool = True,
        reap_enabled: bool = False,
        reap_policy: MemoryLifecyclePolicy | None = None,
        health_enabled: bool = True,
        health_interval_seconds: float = 60.0,
        health_observer: Optional[object] = None,
    ) -> None:
        self.coordinator = coordinator
        self.bus = bus
        self.idle_seconds = max(1.0, float(idle_seconds))
        self.run_dream = bool(run_dream)
        self.reap_enabled = bool(reap_enabled)
        self.reap_policy = reap_policy or MemoryLifecyclePolicy()
        self.last_reap_result: object | None = None
        self.health_enabled = bool(health_enabled)
        self.health_interval_seconds = max(0.05, float(health_interval_seconds))
        self.health_observer = health_observer
        self.last_health_report: object | None = None
        self.last_integrity_report: object | None = None
        self.last_health_error = ""
        self._task: Optional[asyncio.Task[object]] = None
        self._startup_task: Optional[asyncio.Task[object]] = None
        self._health_task: Optional[asyncio.Task[object]] = None
        self._unsubscribe = bus.subscribe(self.on_event)
        self._closed = False

    def start_startup_drain(self, *, limit: int = 4) -> None:
        """Drain pending outbox jobs left by a previous process on startup."""
        if self._closed:
            return
        task = self._startup_task
        if task is not None and not task.done():
            return
        self._startup_task = asyncio.create_task(
            self._drain_startup(limit),
            name="krelcode-auto-dream-startup",
        )
        if self.health_enabled and self._health_task is None:
            self._health_task = asyncio.create_task(self._health_loop(), name="krelcode-memory-health-audit")

    async def _drain_startup(self, limit: int) -> None:
        try:
            await self._reap_lifecycle()
            await self.run_health_audit()
            if not self.run_dream:
                return
            created = await asyncio.to_thread(
                self.coordinator.process_pending, limit=limit)
            await self._emit_outcomes(created)
        except asyncio.CancelledError:
            raise

    async def _reap_lifecycle(self) -> None:
        if not self.reap_enabled:
            return
        reaper = MemoryLifecycleReaper(
            self.coordinator.store, policy=self.reap_policy)
        result = await asyncio.to_thread(
            reaper.reap, allow_hard_delete=False)
        self.last_reap_result = result
        persist_reaper_state(self.coordinator.store, result)

    async def run_health_audit(self) -> object | None:
        """Run/persist continuous memory health + periodic integrity audit."""
        try:
            report, integrity = await asyncio.to_thread(
                run_memory_health_audit, self.coordinator.store)
            self.last_health_report = report; self.last_integrity_report = integrity; self.last_health_error = ""
            observer = self.health_observer
            if callable(observer):
                try: observer(report)
                except Exception: pass
            if report is not None:
                await self.bus.emit(MemoryGovernanceChanged(
                    memory_id="memory:health", action="health_audit", scope="all",
                    kind="memory_health", source="memory_health",
                    reason=memory_health_audit_reason(report)))
            return report
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_health_error = f"{type(exc).__name__}: {exc}"
            await self.bus.emit(MemoryGovernanceChanged(
                memory_id="memory:health", action="health_audit_failed", scope="all",
                kind="memory_health", source="memory_health", reason=type(exc).__name__))
            return None

    async def _health_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self.health_interval_seconds)
                await self.run_health_audit()
        except asyncio.CancelledError:
            raise

    async def _emit_outcomes(
        self,
        created: Iterable[MemoryDreamProposal],
    ) -> None:
        for proposal in created:
            await self.bus.emit(MemoryCandidateObserved(
                candidate_id=proposal.id,
                status=DreamStatus(proposal.status).value,
                trigger=DreamKind(proposal.kind).value,
                confidence=proposal.confidence,
                conflict_count=0,
                digest=proposal.fingerprint,
            ))
        for job in self.coordinator.last_failed_jobs:
            status = DerivedJobStatus(job.status)
            await self.bus.emit(MemoryGovernanceChanged(
                memory_id=job.job_id,
                action=(
                    "dream_job_dead"
                    if status is DerivedJobStatus.DEAD
                    else "dream_job_retry"
                ),
                scope=MemoryScope.PROJECT.value,
                kind="dream_job",
                previous_revision=max(0, job.attempts - 1),
                revision=job.attempts,
                affected_ids=(job.job_id,),
                reason=job.last_error[:240],
            ))

    async def on_event(self, event: AgentEvent) -> None:
        if isinstance(event, RunStarted):
            task = self._task
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._task = None
            return
        if not isinstance(event, RunFinished) or self._closed:
            return
        task = self._task
        if task is not None and not task.done():
            return
        self._task = asyncio.create_task(
            self._run_after_idle(),
            name="krelcode-auto-dream",
        )

    async def _run_after_idle(self) -> None:
        try:
            await asyncio.sleep(self.idle_seconds)
            await self._reap_lifecycle()
            await self.run_health_audit()
            if not self.run_dream:
                return
            if self.coordinator.outbox is not None:
                await asyncio.to_thread(self.coordinator.enqueue_auto_dream)
                created = await asyncio.to_thread(
                    self.coordinator.process_pending, limit=4)
            else:
                created = await asyncio.to_thread(self.coordinator.run)
            await self._emit_outcomes(created)
        except asyncio.CancelledError:
            raise

    async def close(self) -> None:
        self._closed = True
        self._unsubscribe()
        for task in (self._task, self._startup_task, self._health_task):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self._task = None
        self._startup_task = None
        self._health_task = None


def persist_reaper_state(
    store: object,
    result: MemoryLifecycleReapResult,
) -> dict[str, object]:
    """Persist last lifecycle reaper summary for Memory Ops/API visibility."""
    workspace_root = getattr(store, "workspace_root", None)
    if workspace_root is None:
        return {}
    path = _layout(Path(workspace_root)).memory_lifecycle_state
    payload: dict[str, object] = {
        "schema_version": 1,
        "completed_at": time.time(),
        "processed": int(result.processed),
        "decayed": list(result.decayed),
        "archived": list(result.archived),
        "read_blocked": list(result.read_blocked),
        "quarantined": list(result.quarantined),
        "deleted": list(result.deleted),
        "legal_hold": list(result.legal_hold),
        "kept": list(result.kept),
        "errors": list(result.errors),
        "dry_run": bool(result.dry_run),
        "counts": {
            "decayed": len(result.decayed),
            "archived": len(result.archived),
            "read_blocked": len(result.read_blocked),
            "quarantined": len(result.quarantined),
            "deleted": len(result.deleted),
            "legal_hold": len(result.legal_hold),
            "kept": len(result.kept),
            "errors": len(result.errors),
        },
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                encoding="utf-8")
            temp.replace(path)
            try:
                path.chmod(0o600)
            except OSError:
                pass
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
    except OSError:
        return payload
    return payload


def _absolute_paths(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        re.findall(r"(?<!\w)/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+", text)
    ))


__all__ = [
    "DREAM_VIEW_ID",
    "DreamKind",
    "DreamStatus",
    "MemoryDreamCoordinator",
    "MemoryDreamPlanner",
    "MemoryDreamProposal",
    "MemoryDreamScheduler",
    "MemoryDreamStore",
    "persist_reaper_state",
]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
