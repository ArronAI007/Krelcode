"""Evidence projection, topic lookup and dashboard snapshots."""

from __future__ import annotations

import json
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional, Sequence

from krelcode.core.layout import WorkspaceLayout
from krelcode.core.trace_ids import new_trace_seed
from krelcode.core.trace_spans import ExecutionTraceContext, current_execution_trace_context
from krelcode.decision.agent.prompt.fragments import GROUP_RUNTIME, LAYER_L7_EVIDENCE, STABILITY_TURN, PromptFragment, TRUST_UNTRUSTED
from krelcode.core.tokens import estimate_text_tokens
from krelcode.core.evidence import EvidenceRecord, EvidenceSource, evidence_metadata, evidence_record_from_memory, render_evidence_set
from krelcode.contracts.memory_governance import MemoryAccessGrant
from .memory_base import MemoryStoreBase
from .memory_models import (
    FRAGMENT_ID,
    INDEX_FRAGMENT_ID,
    INJECT_CHARS,
    INJECT_ENTRIES,
    MAX_INDEX_CHARS,
    MAX_INDEX_ENTRIES,
    MEMORY_SCOPE_ORDER,
    MemoryEntry,
    MemoryIndexSnapshot,
    MemoryScope,
    MemoryStoreSnapshot,
    MemoryTopic,
    coerce_memory_scope,
    coerce_memory_type,
    memory_asset_allowed,
    memory_lifecycle_score,
)
from .memory_lineage import (
    MemoryLineageEvent,
    MemoryLineageRecorder,
)
from .memory_temporal import memory_recall_allowed
from .memory_utils import _entry_topic_slug, memory_digest

if TYPE_CHECKING:
    from .memory_recall_eval import MemoryHealthReport


class MemoryStoreContextMixin(MemoryStoreBase):
    scrub_residuals_on_delete: bool = False

    def attach_memory_operation_recorder(
        self, recorder: MemoryLineageRecorder,
    ) -> None:
        self._memory_operation_recorder = recorder

    def memory_operation_recorder(self) -> MemoryLineageRecorder:
        recorder = getattr(self, "_memory_operation_recorder", None)
        if not isinstance(recorder, MemoryLineageRecorder):
            recorder = MemoryLineageRecorder(
                self.memory_dir / "lineage.jsonl",
                user_path=self.user_memory_dir / "lineage.jsonl")
            self._memory_operation_recorder = recorder
        return recorder

    def refresh_index_views(self) -> None:
        """Refresh only MEMORY.md files; topic bodies are updated incrementally."""
        project_snapshot, user_snapshot = self._view_snapshots()
        if self.memory_dir.resolve(strict=False) == self.user_memory_dir.resolve(
            strict=False
        ):
            combined = self.index_snapshot(max_entries=MAX_INDEX_ENTRIES)
            self._atomic_write_text(
                self.index_path, combined.text, root=self.workspace_root)
            return
        self._atomic_write_text(
            self.index_path,
            project_snapshot.text,
            root=self.workspace_root,
        )
        self._atomic_write_text(
            self.user_index_path,
            user_snapshot.text,
            root=self.user_memory_dir,
        )

    def refresh_topic_for_entry(self, entry: MemoryEntry) -> Optional[MemoryTopic]:
        """Atomically refresh the one topic group affected by an add/update."""
        scope = coerce_memory_scope(entry.scope)
        slug = _entry_topic_slug(entry)
        memory_type = coerce_memory_type(entry.memory_type)
        expected_filename = (
            f"{scope.value}-{memory_type.value}-{slug}.md")
        match = next((
            topic for topic in self.memory_topics(scopes=(scope,))
            if topic.filename == expected_filename
        ), None)
        if match is None:
            return None
        if scope is MemoryScope.USER:
            root = self.user_memory_dir
            topics_dir = self.user_topics_dir
        else:
            root = self.workspace_root
            topics_dir = self.topics_dir
        self._atomic_write_text(
            topics_dir / match.filename,
            self._render_topic_markdown(match),
            root=root,
        )
        return match

    def refresh_markdown_views(self) -> MemoryIndexSnapshot:
        """Regenerate project/session and user views from authoritative JSONL.

        User-scoped bodies are written only below the user memory directory so a
        project-local Markdown view can never copy cross-workspace private data
        into the repository.
        """
        project_snapshot, user_snapshot = self._view_snapshots()
        if self.memory_dir.resolve(strict=False) == self.user_memory_dir.resolve(
            strict=False
        ):
            combined = self.index_snapshot(max_entries=MAX_INDEX_ENTRIES)
            self._refresh_view_root(
                combined,
                root=self.workspace_root,
                index_path=self.index_path,
                topics_dir=self.topics_dir,
            )
            return combined
        self._refresh_view_root(
            project_snapshot,
            root=self.workspace_root,
            index_path=self.index_path,
            topics_dir=self.topics_dir,
        )
        self._refresh_view_root(
            user_snapshot,
            root=self.user_memory_dir,
            index_path=self.user_index_path,
            topics_dir=self.user_topics_dir,
        )
        merged_topics = (*project_snapshot.topics, *user_snapshot.topics)
        merged_entries = (*project_snapshot.entries, *user_snapshot.entries)
        return MemoryIndexSnapshot(
            text=project_snapshot.text,
            topics=merged_topics,
            entries=merged_entries,
            truncated=project_snapshot.truncated + user_snapshot.truncated,
        )

    def topic(self, selector: str) -> Optional[MemoryTopic]:
        """Resolve a topic filename, slug, title, or contained entry id."""
        target = str(selector or "").strip()
        if not target:
            return None
        normalized = target.lower()
        for item in self.memory_topics():
            aliases = {
                item.filename.lower(),
                item.filename[:-3].lower() if item.filename.endswith(".md") else "",
                item.relative_path.lower(),
                item.title.lower(),
                *[entry.id.lower() for entry in item.entries],
            }
            if normalized in aliases:
                return item
        return None

    def render_context(
        self,
        *,
        max_entries: int = INJECT_ENTRIES,
        max_chars: int = INJECT_CHARS,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
        principal_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
        memory_access: MemoryAccessGrant | None = None,
    ) -> str:
        content, _entries = self.context_view(
            max_entries=max_entries,
            max_chars=max_chars,
            scopes=scopes,
            principal_id=principal_id,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
            memory_access=memory_access,
        )
        return content

    def context_view(
        self,
        *,
        max_entries: int = INJECT_ENTRIES,
        max_chars: int = INJECT_CHARS,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
        principal_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
        memory_access: MemoryAccessGrant | None = None,
    ) -> tuple[str, tuple[MemoryEntry, ...]]:
        """Render the injected memory block and its exact entry selection."""
        included = self._select_context_entries(
            max_entries=max_entries,
            max_chars=max_chars,
            scopes=scopes,
            principal_id=principal_id,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
            memory_access=memory_access,
        )
        content = self._render_context_entries(included, max_chars=max_chars)
        selected = tuple(
            entry for scope in MEMORY_SCOPE_ORDER
            for entry in included.get(scope, ())
        )
        return content, selected

    def context_selection(
        self,
        *,
        max_entries: int = INJECT_ENTRIES,
        max_chars: int = INJECT_CHARS,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
        principal_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
        memory_access: MemoryAccessGrant | None = None,
    ) -> tuple[MemoryEntry, ...]:
        """Return the exact entries selected by ``render_context``.

        Context sources use this content-free selection only for IDs, scopes and
        token attribution; the rendered bodies remain in the provider request.
        """
        _content, selected = self.context_view(
            max_entries=max_entries,
            max_chars=max_chars,
            scopes=scopes,
            principal_id=principal_id,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
            memory_access=memory_access,
        )
        return selected

    def index_view(
        self,
        *,
        max_entries: int = MAX_INDEX_ENTRIES,
        max_chars: int = MAX_INDEX_CHARS,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
        principal_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
        memory_access: MemoryAccessGrant | None = None,
    ) -> tuple[str, tuple[MemoryEntry, ...], tuple[MemoryTopic, ...]]:
        """Render the always-on index as one bounded Memory Evidence block."""
        selected_scopes = self._coerce_scopes(scopes)
        revalidate = getattr(self, "_revalidate_search_entries", None)
        if callable(revalidate):
            revalidate(self.list(limit=0, scopes=selected_scopes))
        snapshot = self.index_snapshot(
            scopes=scopes,
            max_entries=max_entries,
            max_chars=max_chars,
            principal_id=principal_id,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
            memory_access=memory_access,
            include_expired=False,
        )
        if not snapshot.entries:
            return "", (), ()
        record = EvidenceRecord(
            id=INDEX_FRAGMENT_ID,
            source=EvidenceSource.MEMORY,
            content=snapshot.text,
            scope="mixed",
            kind="index",
            trust=TRUST_UNTRUSTED,
            confidence=0.5,
            requires_validation=True,
            origin="scoped_memory_index",
            metadata={
                "topic_count": len(snapshot.topics),
                "entry_count": len(snapshot.entries),
                "truncated": snapshot.truncated,
            },
        )
        content = render_evidence_set((record,), origin="scoped_memory_index")
        return content, snapshot.entries, snapshot.topics

    def _select_context_entries(
        self,
        *,
        max_entries: int,
        max_chars: int,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
        principal_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
        memory_access: MemoryAccessGrant | None = None,
    ) -> dict[MemoryScope, list[MemoryEntry]]:
        if max_entries <= 0 or max_chars <= 0:
            return {}
        selected_scopes = self._coerce_scopes(scopes)
        revalidate = getattr(self, "_revalidate_search_entries", None)
        by_scope: dict[MemoryScope, list[MemoryEntry]] = {}
        for scope in selected_scopes:
            loaded = self.list(limit=0, scopes=(scope,))
            if callable(revalidate):
                loaded = revalidate(loaded)
            by_scope[scope] = [
                item for item in loaded
                if memory_recall_allowed(
                    item,
                    include_expired=False,
                    ttl_seconds=getattr(self, "ttl_seconds", None),
                )
                and memory_asset_allowed(
                    item,
                    principal_id=principal_id,
                    project_id=project_id,
                    session_id=session_id,
                    task_id=task_id,
                )
                and (
                    memory_access is None
                    or memory_access.allows(
                        memory_id=item.id,
                        scope=item.scope_value,
                        memory_type=item.memory_type_value,
                        sensitivity=item.sensitivity_value,
                        metadata=item.metadata,
                    )
                )
            ]
        included: dict[MemoryScope, list[MemoryEntry]] = defaultdict(list)
        slots = max_entries
        # Allocate scarce prompt budget from most-specific to least-specific.
        for scope in reversed(MEMORY_SCOPE_ORDER):
            if scope not in selected_scopes or slots <= 0:
                continue
            ordered = [
                item for _index, item in sorted(
                    enumerate(by_scope[scope]),
                    key=lambda pair: (
                        pair[1].pinned,
                        memory_lifecycle_score(pair[1]),
                        pair[1].updated_at,
                        pair[0],
                    ),
                    reverse=True,
                )
            ]
            for entry in ordered:
                if slots <= 0:
                    break
                included[scope].append(entry)
                rendered = self._render_context_entries(
                    included, max_chars=max_chars)
                if not rendered:
                    included[scope].pop()
                    continue
                slots -= 1
        return included

    @staticmethod
    def _render_context_entries(
        included: Mapping[MemoryScope, list[MemoryEntry]],
        *,
        max_chars: int,
    ) -> str:
        if not included:
            return ""
        records = MemoryStoreContextMixin._evidence_records(included)
        rendered = render_evidence_set(records, origin="scoped_memory")
        return rendered if len(rendered) <= max_chars else ""

    @staticmethod
    def _evidence_records(
        included: Mapping[MemoryScope, list[MemoryEntry]],
    ) -> tuple[EvidenceRecord, ...]:
        return tuple(
            evidence_record_from_memory(entry)
            for scope in MEMORY_SCOPE_ORDER
            for entry in included.get(scope, ())
        )

    def fragment(self) -> Optional[PromptFragment]:
        content, selected, topics = self.index_view()
        if not content:
            return None
        scope_counts = {
            scope.value: sum(1 for entry in selected if entry.scope == scope)
            for scope in MEMORY_SCOPE_ORDER
        }
        records = tuple(evidence_record_from_memory(entry) for entry in selected)
        metadata = evidence_metadata(records, origin="scoped_memory_index", extra={
            "entries": len(selected),
            "scopes": scope_counts,
            "entry_ids": [entry.id for entry in selected],
            "topics": [topic.relative_path for topic in topics],
            "index_only": True,
            "tokens": estimate_text_tokens(content),
        })
        return PromptFragment(
            id=FRAGMENT_ID,
            source="memory",
            title="MEMORY.md index",
            content=content,
            group=GROUP_RUNTIME,
            priority=80,
            cacheable=False,
            compactable=True,
            toggleable=True,
            metadata=metadata,
            scope="mixed",
            layer=LAYER_L7_EVIDENCE,
            stability=STABILITY_TURN,
            trust=TRUST_UNTRUSTED,
        )

    def memory_health_report(self, *, now: float | None = None) -> "MemoryHealthReport":
        from .memory_recall_eval import build_memory_health_report
        return build_memory_health_report(
            self.list(limit=0),
            retrieval_samples=tuple(getattr(
                self, "_retrieval_quality_samples", ())),
            now=now,
            ttl_seconds=float(getattr(self, "ttl_seconds", 0.0)),
            ttl_downweight_factor=float(getattr(
                self, "ttl_downweight_factor", 0.25)),
        )

    def memory_health_metrics(self, *, now: float | None = None) -> dict[str, object]:
        return self.memory_health_report(now=now).to_dict()

    def token_count(self) -> int:
        content, _entries, _topics = self.index_view()
        return estimate_text_tokens(content) if content else 0

    def dashboard_snapshot(self, *, limit: int = 8) -> MemoryStoreSnapshot:
        """Read all scopes once for TUI/diagnostic snapshots.

        ``refresh_panels`` and other high-frequency callers must use this
        snapshot instead of repeatedly invoking ``list`` / ``token_count``.
        """
        entries = self.list(limit=0)
        content, _selected, _topics = self.index_view()
        visible = entries[-limit:] if limit > 0 else entries
        return MemoryStoreSnapshot(
            entries=tuple(visible),
            total_entries=len(entries),
            tokens=estimate_text_tokens(content) if content else 0,
        )

def memory_operation_recorder(store: object) -> MemoryLineageRecorder | None:
    getter = getattr(store, "memory_operation_recorder", None)
    if callable(getter):
        recorder = getter()
        if isinstance(recorder, MemoryLineageRecorder):
            return recorder
    return None


def record_read(
    store: object,
    *,
    read_kind: str,
    entry_ids: Sequence[str] = (),
    entries: Sequence[object] = (),
    query: str = "",
    tokens: int = 0,
    status: str = "ok",
    source: str = "memory",
    principal_id: str = "",
    context: ExecutionTraceContext | None = None,
    metadata: Mapping[str, object] | None = None,
    scope: str = "",
) -> MemoryLineageEvent | None:
    recorder = memory_operation_recorder(store)
    if recorder is None:
        return None
    ids = tuple(entry_ids) or tuple(
        str(getattr(item, "id", "") or "") for item in entries)
    return recorder.record_read(
        read_kind=read_kind,
        entry_ids=ids,
        query=query,
        tokens=tokens,
        status=status,
        source=source,
        principal_id=principal_id,
        context=context,
        metadata=metadata,
        scope=scope,
    )


def record_entry_write(
    store: object,
    entry: object,
    *,
    action: str = "added",
    source: str = "",
    candidate_id: str = "",
    reason: str = "",
    context: ExecutionTraceContext | None = None,
) -> MemoryLineageEvent | None:
    recorder = memory_operation_recorder(store)
    if recorder is None:
        return None
    return recorder.record_entry_write(
        entry,
        action=action,
        source=source,
        candidate_id=candidate_id,
        reason=reason,
        context=context,
    )


def record_entry_delete(
    store: object,
    entry: object,
    *,
    action: str = "deleted",
    reason: str = "",
    context: ExecutionTraceContext | None = None,
) -> MemoryLineageEvent | None:
    recorder = memory_operation_recorder(store)
    if recorder is None:
        return None
    return recorder.record_entry_delete(
        entry,
        action=action,
        reason=reason,
        context=context,
    )
def record_memory_failure(
    store: object,
    *,
    operation: str,
    action: str = "failed",
    error: object = "",
    error_type: str = "",
    memory_id: str = "",
    candidate_id: str = "",
    scope: str = "",
    kind: str = "",
    source: str = "memory",
    reason: str = "",
    retryable: bool = False,
    context: ExecutionTraceContext | None = None,
    metadata: Mapping[str, object] | None = None,
) -> MemoryLineageEvent | None:
    """Record denied/failed/blocked memory operations in the dedicated ledger."""
    recorder = memory_operation_recorder(store)
    if recorder is None:
        return None
    ctx = context or current_execution_trace_context()
    error_text = " ".join(str(error or "").split())[:512]
    return recorder.store.append(MemoryLineageEvent(
        event_id=f"memlin-{uuid.uuid4().hex[:16]}",
        at=datetime.now(timezone.utc).isoformat(),
        action=action,
        operation=operation,
        subject_id=memory_id or f"{operation}-{uuid.uuid4().hex[:12]}",
        memory_id=memory_id,
        candidate_id=candidate_id,
        scope=scope,
        kind=kind,
        source=source or ctx.source or "memory",
        trace_id=ctx.trace_id or new_trace_seed(16),
        span_id=ctx.span_id,
        parent_span_id=ctx.parent_span_id,
        turn_id=ctx.turn_id,
        step=ctx.step,
        session_id=ctx.session_id,
        run_id=ctx.run_id,
        task_id=ctx.task_id,
        agent_id=ctx.agent_id,
        metadata={
            "status": action,
            "reason": reason,
            "error_type": error_type or type(error).__name__,
            "error": error_text,
            "retryable": bool(retryable),
            **dict(metadata or {}),
        },
    ))

def _health_record(value: object) -> dict[str, object]:
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    getter = getattr(value, "to_dict", None)
    if not callable(getter):
        return {}
    try:
        raw = getter()
    except Exception:
        return {}
    if not isinstance(raw, Mapping):
        return {}
    return {str(key): item for key, item in raw.items()}


def persist_memory_health_state(
    store: object,
    report: object,
    *,
    integrity: object | None = None,
) -> dict[str, object]:
    """Persist the latest content-light memory health audit snapshot (0600)."""
    workspace_root = getattr(store, "workspace_root", None)
    if workspace_root is None:
        return {}
    payload = _health_record(report)
    if integrity is not None:
        payload = {**payload, "integrity": _health_record(integrity)}
    payload["persisted_at"] = time.time()
    path = WorkspaceLayout.for_workspace(
        Path(workspace_root)).memory_health_state
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                encoding="utf-8",
            )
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


def run_memory_health_audit(
    store: object,
    *,
    now: float | None = None,
) -> tuple[object | None, object | None]:
    """Full freshness/retrieval/consistency audit plus integrity repair."""
    report_getter = getattr(store, "memory_health_report", None)
    report = (
        report_getter(now=now) if callable(report_getter) else None)
    integrity_getter = getattr(store, "scan_integrity", None)
    integrity = (
        integrity_getter() if callable(integrity_getter) else None)
    if integrity is not None and not bool(
        getattr(integrity, "ok", True)
    ):
        quarantine = getattr(store, "quarantine_corrupt_files", None)
        if callable(quarantine):
            integrity = quarantine()
    persist_memory_health_state(store, report, integrity=integrity)
    return report, integrity

def memory_health_audit_reason(report: object) -> str:
    fresh = getattr(report, "freshness", None)
    quality = getattr(report, "retrieval_quality", None)
    consistency = getattr(report, "consistency", None)
    return (
        "expired="
        f"{int(getattr(fresh, 'expired_count', 0) or 0)} "
        "retrieval_samples="
        f"{int(getattr(quality, 'sample_count', 0) or 0)} "
        "conflicts="
        f"{int(getattr(consistency, 'conflict_pair_count', 0) or 0)}"
    )

